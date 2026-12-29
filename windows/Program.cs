using System;
using System.Buffers.Binary;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Win32.SafeHandles;

namespace Screenferry;

internal static partial class Program
{
    private static readonly UTF8Encoding Utf8 = new(false, true);
    private const string Unavailable = "{\"error\":\"Windows desktop broker unavailable\"}";
    private const int MaxClipboardBytes = 1 << 20;
    // Mode bytes aren't valid UTF-8. Old brokers must reject the handshake
    // before receiving any clipboard or window input data.
    private const byte MediaDemandMode = 0xf2;
    private const byte ClipboardReadMode = 0xfa, ClipboardCheckMode = 0xfb, AccessibilityMode = 0xfe, ClipboardMode = 0xff;
    private const int ClipboardTimeout = 3000;
    private static readonly SemaphoreSlim ClipboardWriter = new(1, 1);

    [MTAThread]
    private static int Main(string[] args)
    {
        bool windows = args is ["--list-windows" or "--window-codecs" or "--window-region-codecs" or "--window-fit" or "--list-apps"] ||
            args is ["--launch-app", var launchId] && WindowStream.ValidId(launchId) ||
            WindowStream.Valid(args);
        bool desktopFit = DesktopFit.TryCommand(args, out byte operation, out var target);
        if (!windows && !desktopFit && args is not ([] or ["--broker"] or ["--clipboard"] or ["--clipboard-check"] or
                ["--clipboard-read"] or ["--clipboard-png"] or ["--clipboard-png-read"] or ["--media-demand"]))
        {
            Console.Error.WriteLine("Usage: screenferry-accessibility [--broker | --media-demand | --clipboard | --clipboard-check | --clipboard-read | --clipboard-png | --clipboard-png-read | --list-apps | --launch-app ID | --list-windows | --window-codecs | --window-region-codecs | --window-fit | --fit-desktop WIDTH HEIGHT | --maximize-workspace WIDTH HEIGHT | --window ID MASK [--restore] | --window-nv12 ID MASK [--restore] | --window-bgra ID MASK [--restore] | --window-regions ID MASK [--restore]]");
            return 2;
        }
        try
        {
            using var identity = WindowsIdentity.GetCurrent();
            var user = identity.User ?? throw new UnauthorizedAccessException();
            var name = "Screenferry.Accessibility." + user.Value;
            if (args.Length == 0)
                Relay(name, user);
            else if (args is ["--clipboard"] or ["--clipboard-check"])
                return SendClipboard(name, user, args[0] == "--clipboard-check").GetAwaiter().GetResult();
            else if (args is ["--clipboard-read"])
                return ReadClipboard(name, user).GetAwaiter().GetResult();
            else if (args is ["--clipboard-png"] or ["--clipboard-png-read"])
                return RelayClipboardPng(name, user, args[0] == "--clipboard-png-read").GetAwaiter().GetResult();
            else if (windows || desktopFit || args is ["--media-demand"])
            {
                using var pipe = new NamedPipeClientStream(".", name, PipeDirection.InOut, PipeOptions.Asynchronous,
                    TokenImpersonationLevel.Identification);
                Connect(pipe, user);
                if (desktopFit) return DesktopFit.Relay(pipe, operation, target);
                if (windows) WindowStream.Relay(pipe, args);
                else RelayMediaDemand(pipe);
            }
            else
                Serve(name, user);
            return 0;
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException or TimeoutException
                                  or System.ComponentModel.Win32Exception or DecoderFallbackException
                                  or OperationCanceledException)
        {
            if (args.Length == 0)
                Console.WriteLine(Unavailable);
            else
                Console.Error.WriteLine("Cannot open the desktop broker. Use one non-elevated, unlocked desktop session per user.");
            return 1;
        }
    }

    // An SSH logon does not have the signed-in user's desktop. Never attempt UIA here.
    private static NamedPipeClientStream Client(string name) =>
        new(".", name, PipeDirection.InOut, PipeOptions.None, TokenImpersonationLevel.Identification);

    private static void Connect(NamedPipeClientStream pipe, SecurityIdentifier user)
    {
        pipe.Connect(2000);
        // A different user could have created the same pipe name before the broker started.
        // Check the kernel object's owner before disclosing even the first request.
        if (!user.Equals(pipe.GetAccessControl().GetOwner(typeof(SecurityIdentifier))))
            throw new UnauthorizedAccessException();
    }

    private static async Task<int> SendClipboard(string name, SecurityIdentifier user, bool check)
    {
        Memory<byte> text = default;
        if (!check)
        {
            using var input = Console.OpenStandardInput();
            var bytes = new byte[MaxClipboardBytes + 1];
            int length = input.ReadAtLeast(bytes, bytes.Length, throwOnEndOfStream: false);
            text = bytes.AsMemory(0, length);
            if (length is 0 or > MaxClipboardBytes || text.Span.Contains((byte)0) || !System.Text.Unicode.Utf8.IsValid(text.Span))
            {
                Console.Error.WriteLine("Expected 1 to 1048576 bytes of UTF-8 text without NUL.");
                return 2;
            }
        }
        using var pipe = new NamedPipeClientStream(".", name, PipeDirection.InOut, PipeOptions.Asynchronous,
            TokenImpersonationLevel.Identification);
        Connect(pipe, user);
        using var deadline = new CancellationTokenSource(ClipboardTimeout);
        var token = deadline.Token;
        byte[] header = new byte[sizeof(int)];
        header[0] = check ? ClipboardCheckMode : ClipboardMode;
        var status = header.AsMemory(0, 1);
        await pipe.WriteAsync(status, token);
        await pipe.ReadExactlyAsync(status, token);
        if (check)
            return ClipboardPolicy.Report(header[0], Console.OpenStandardOutput());
        if (header[0] != ClipboardMode)
            throw new IOException();
        BinaryPrimitives.WriteInt32LittleEndian(header, text.Length);
        await pipe.WriteAsync(header, token);
        await pipe.WriteAsync(text, token);
        await pipe.ReadExactlyAsync(status, token);
        if (header[0] != 1)
        {
            Console.Error.WriteLine("Cannot set clipboard. Unlock the Windows desktop and check clipboard availability.");
            return 1;
        }
        Console.OpenStandardOutput().Write("OK\n"u8);
        return 0;
    }

    private static async Task<int> ReadClipboard(string name, SecurityIdentifier user)
    {
        using var pipe = new NamedPipeClientStream(".", name, PipeDirection.InOut, PipeOptions.Asynchronous,
            TokenImpersonationLevel.Identification);
        Connect(pipe, user);
        using var deadline = new CancellationTokenSource(ClipboardTimeout);
        var token = deadline.Token;
        var header = new byte[sizeof(int)];
        header[0] = ClipboardReadMode;
        var status = header.AsMemory(0, 1);
        await pipe.WriteAsync(status, token);
        await pipe.ReadExactlyAsync(status, token);
        if (header[0] != ClipboardPolicy.Ready)
            return ClipboardPolicy.Refuse(header[0], Console.OpenStandardError());
        await pipe.ReadExactlyAsync(header, token);
        int length = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (length is <= 0 or > MaxClipboardBytes)
            throw new IOException();
        var text = new byte[length];
        await pipe.ReadExactlyAsync(text, token);
        if (text.AsSpan().Contains((byte)0) || !System.Text.Unicode.Utf8.IsValid(text))
            throw new IOException();
        using var output = Console.OpenStandardOutput();
        output.Write(text);
        return 0;
    }

    private static void Relay(string name, SecurityIdentifier user)
    {
        using var pipe = Client(name);
        Connect(pipe, user);
        pipe.WriteByte(AccessibilityMode);
        using var input = new StreamReader(Console.OpenStandardInput(), Utf8, false);
        using var output = new StreamWriter(Console.OpenStandardOutput(), Utf8) { AutoFlush = true };
        // The relay owns the duplex pipe. Disposing the reader first must not
        // close the writer's handle before its final flush at SSH EOF.
        using var requests = new StreamWriter(pipe, Utf8, leaveOpen: true) { AutoFlush = true };
        using var replies = new StreamReader(pipe, Utf8, false, leaveOpen: true);
        while (RequestLine.Read(input) is { } line)
        {
            requests.WriteLine(line);
            output.WriteLine(replies.ReadLine() ?? throw new EndOfStreamException());
        }
    }

    private static void RelayMediaDemand(NamedPipeClientStream pipe)
    {
        using var end = new CancellationTokenSource();
        // SSH keeps stdin open for exactly the lifetime of this share. There
        // are no commands on this channel, and no input is sent to Windows.
        new Thread(() =>
        {
            try
            {
                using var input = Console.OpenStandardInput();
                input.CopyTo(Stream.Null, 256);
            }
            catch (IOException) { }
            finally
            {
                try { end.Cancel(); } catch (ObjectDisposedException) { }
            }
        }) { IsBackground = true }.Start();

        using var output = Console.OpenStandardOutput();
        var status = new byte[1];
        pipe.WriteByte(MediaDemandMode);
        try
        {
            pipe.ReadExactlyAsync(status, end.Token).AsTask().GetAwaiter().GetResult();
            if (status[0] != MediaDemandMode) throw new IOException();
            while (pipe.ReadAsync(status, end.Token).AsTask().GetAwaiter().GetResult() != 0)
            {
                if ((char)status[0] is not ('?' or >= '0' and <= '7' or >= 'A' and <= 'H' or >= 'a' and <= 'h'))
                    throw new IOException();
                output.WriteByte(status[0]);
            }
        }
        catch (OperationCanceledException) when (end.IsCancellationRequested) { }
    }

    private static bool OwnsAudioSession(int pid, SecurityIdentifier user)
    {
        try
        {
            using var process = System.Diagnostics.Process.GetProcessById(pid);
            using var owner = Desktop.PinOwner(pid, process.StartTime.ToFileTimeUtc(), user);
            return true;
        }
        catch (Exception e) when (e is ArgumentException or InvalidOperationException or
            UnauthorizedAccessException or System.ComponentModel.Win32Exception)
        {
            return false;
        }
    }

    private static void Serve(string name, SecurityIdentifier user)
    {
        Desktop.RequireInteractive();
        var security = new PipeSecurity();
        security.SetOwner(user);
        security.SetAccessRuleProtection(true, false);
        security.AddAccessRule(new PipeAccessRule(user, PipeAccessRights.FullControl, AccessControlType.Allow));
        var descriptor = security.GetSecurityDescriptorBinaryForm();
        using var capacity = new SemaphoreSlim(8);
        var listener = OpenPipe(name, descriptor, true);
        Console.Error.WriteLine("Screenferry accessibility broker running. Press Ctrl+C to stop.");
        while (true)
        {
            capacity.Wait();
            var connection = listener;
            connection.WaitForConnection();
            // Reserve the name before a client thread can close the last instance.
            listener = OpenPipe(name, descriptor, false);
            new Thread(() =>
            {
                try { Handle(connection, user); }
                catch (IOException) { } // SSH disconnected.
                catch (DecoderFallbackException) { }
                catch (OperationCanceledException) { } // Clipboard client stalled.
                finally { connection.Dispose(); capacity.Release(); }
            }) { IsBackground = true }.Start();
        }
    }

    private static void Handle(NamedPipeServerStream connection, SecurityIdentifier user)
    {
        int mode = connection.ReadByte();
        switch (mode)
        {
            case DesktopFit.Mode:
                DesktopFit.Serve(connection, Desktop.RequireInteractive);
                return;
            case MediaDemandMode:
                try
                {
                    Desktop.RequireInteractive();
                    connection.WriteByte(MediaDemandMode);
                    MediaDemand.Serve(connection, Desktop.Unlocked, pid => OwnsAudioSession(pid, user));
                }
                catch (UnauthorizedAccessException) { } // No interactive user.
                return;
            case WindowStream.FitMode:
                connection.WriteByte(WindowStream.FitMode);
                return;
            case WindowStream.CodecsMode:
                connection.WriteByte(WindowStream.BgraMode);
                return;
            case WindowStream.RegionCodecsMode:
                connection.WriteByte(WindowStream.RegionsMode);
                return;
            case WindowStream.RegionsMode:
            case WindowStream.AppsMode:
            case WindowStream.LaunchMode:
            case WindowStream.BgraMode:
            case WindowStream.ListMode:
            case WindowStream.StreamMode:
            case WindowStream.Nv12Mode:
                WindowStream.Serve(connection, user, (byte)mode);
                return;
            case ClipboardCheckMode:
                connection.WriteByte(ClipboardPolicy.Check(Desktop.RequireInteractive,
                    () => ClipboardWriter.CurrentCount != 0 && OpenClipboard(IntPtr.Zero), CloseClipboard));
                return;
            case ClipboardMode:
                ReceiveClipboard(connection).GetAwaiter().GetResult();
                return;
            case ClipboardReadMode:
                SendClipboardText(connection).GetAwaiter().GetResult();
                return;
            case ClipboardPngMode:
                ReceiveClipboardPng(connection).GetAwaiter().GetResult();
                return;
            case ClipboardPngReadMode:
                SendClipboardPng(connection).GetAwaiter().GetResult();
                return;
            case AccessibilityMode:
                break;
            default:
                return;
        }
        using var input = new StreamReader(connection, Utf8, false, leaveOpen: true);
        using var output = new StreamWriter(connection, Utf8, leaveOpen: true) { AutoFlush = true };
        var session = new Session(user);
        while (RequestLine.Read(input) is { } request)
            output.WriteLine(session.Reply(request));
    }

    [DllImport("user32.dll")] private static extern bool OpenClipboard(IntPtr owner);
    [DllImport("user32.dll")] private static extern bool CloseClipboard();
    [DllImport("user32.dll")] private static extern uint GetClipboardSequenceNumber();
    [DllImport("user32.dll")] private static extern bool IsClipboardFormatAvailable(uint format);

    private static async Task ReceiveClipboard(Stream connection)
    {
        using var deadline = new CancellationTokenSource(ClipboardTimeout);
        connection.WriteByte(ClipboardMode);
        var header = new byte[sizeof(int)];
        await connection.ReadExactlyAsync(header, deadline.Token);
        int length = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (length is <= 0 or > MaxClipboardBytes)
            return;
        var bytes = new byte[length];
        await connection.ReadExactlyAsync(bytes, deadline.Token);
        var text = Utf8.GetString(bytes);
        if (text.Contains('\0') || !ClipboardWriter.Wait(0))
            return;

        // WPF requires STA for OLE clipboard access; keep UI Automation workers MTA.
        bool written = false;
        var thread = new Thread(() =>
        {
            try
            {
                var data = new System.Windows.DataObject(System.Windows.DataFormats.UnicodeText, text, false);
                const uint unicodeText = 13;
                written = ClipboardPolicy.Write(Desktop.RequireInteractive, GetClipboardSequenceNumber,
                    () => System.Windows.Clipboard.SetDataObject(data, copy: true),
                    () => IsClipboardFormatAvailable(unicodeText));
            }
            finally { ClipboardWriter.Release(); }
        }) { IsBackground = true };
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        // A blocked OLE call cannot be safely aborted. Don't queue more writes behind it.
        connection.WriteByte(thread.Join(2000) && written ? (byte)1 : (byte)0);
    }

    private static async Task SendClipboardText(Stream connection)
    {
        if (!ClipboardWriter.Wait(0))
        {
            connection.WriteByte(ClipboardPolicy.Busy);
            return;
        }
        byte status = ClipboardPolicy.Busy;
        byte[]? utf8 = null;
        var thread = new Thread(() =>
        {
            try
            {
                const uint unicodeText = 13;
                status = ClipboardPolicy.Read(Desktop.RequireInteractive, GetClipboardSequenceNumber,
                    () => IsClipboardFormatAvailable(unicodeText),
                    () => System.Windows.Clipboard.GetText(System.Windows.TextDataFormat.UnicodeText),
                    MaxClipboardBytes, out utf8);
            }
            finally { ClipboardWriter.Release(); }
        }) { IsBackground = true };
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        // A blocked OLE call keeps the clipboard slot; its late result is never sent.
        if (!thread.Join(2000))
        {
            connection.WriteByte(ClipboardPolicy.Busy);
            return;
        }
        connection.WriteByte(status);
        if (utf8 is null)
            return;
        using var deadline = new CancellationTokenSource(ClipboardTimeout);
        var header = new byte[sizeof(int)];
        BinaryPrimitives.WriteInt32LittleEndian(header, utf8.Length);
        await connection.WriteAsync(header, deadline.Token);
        await connection.WriteAsync(utf8, deadline.Token);
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct SecurityAttributes
    {
        public int Size;
        public IntPtr Descriptor;
        public int InheritHandle;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafePipeHandle CreateNamedPipe(string name, uint openMode, uint mode,
        uint maxInstances, uint outputSize, uint inputSize, uint timeout, ref SecurityAttributes security);

    private static NamedPipeServerStream OpenPipe(string name, byte[] descriptor, bool first)
    {
        // PipeOptions.CurrentUserOnly alone does not reject incoming SMB pipe connections.
        const uint duplex = 3, firstInstance = 0x80000, rejectRemoteClients = 8, overlapped = 0x40000000;
        var pin = GCHandle.Alloc(descriptor, GCHandleType.Pinned);
        try
        {
            var security = new SecurityAttributes
            {
                Size = Marshal.SizeOf<SecurityAttributes>(), Descriptor = pin.AddrOfPinnedObject()
            };
            var handle = CreateNamedPipe(@"\\.\pipe\" + name, duplex | overlapped | (first ? firstInstance : 0),
                rejectRemoteClients, 255, 65536, 65536, 0, ref security);
            if (handle.IsInvalid)
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            return new NamedPipeServerStream(PipeDirection.InOut, true, false, handle);
        }
        finally { pin.Free(); }
    }
}
