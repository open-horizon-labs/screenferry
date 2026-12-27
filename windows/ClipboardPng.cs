using System;
using System.Buffers.Binary;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;

namespace Screenferry;

internal static partial class Program
{
    // Distinct from the text, window, and accessibility modes. Old brokers fail closed.
    private const byte ClipboardPngReadMode = 0xf7, ClipboardPngMode = 0xf8;
    private const string PngFormat = "PNG";
    private const int PngApprovalMs = 25000;

    private static async Task<int> RelayClipboardPng(string name, SecurityIdentifier user, bool read)
    {
        using var pipe = new NamedPipeClientStream(".", name, PipeDirection.InOut, PipeOptions.Asynchronous,
            TokenImpersonationLevel.Identification);
        Connect(pipe, user);
        using var input = Console.OpenStandardInput();
        using var output = Console.OpenStandardOutput();
        using var deadline = new CancellationTokenSource(45000);
        var token = deadline.Token;
        var header = new byte[sizeof(int)];
        var status = header.AsMemory(0, 1);
        status.Span[0] = read ? ClipboardPngReadMode : ClipboardPngMode;
        await pipe.WriteAsync(status, token);
        if (!read)
        {
            await input.ReadExactlyAsync(header, token);
            int length = BinaryPrimitives.ReadInt32LittleEndian(header);
            if (!ClipboardPolicy.PngSize(length)) return 2;
            await pipe.WriteAsync(header, token);
            await pipe.ReadExactlyAsync(status, token);
            output.WriteByte(header[0]);
            output.Flush();
            if (header[0] != ClipboardPolicy.Ready) return 1;
            var png = new byte[length];
            await input.ReadExactlyAsync(png, token);
            if (input.ReadByte() != -1) return 2;
            await pipe.WriteAsync(png, token);
            await pipe.ReadExactlyAsync(status, token);
            output.WriteByte(header[0]);
            return header[0] == ClipboardPolicy.Ready ? 0 : 1;
        }
        await pipe.ReadExactlyAsync(status, token);
        output.WriteByte(header[0]);
        if (header[0] != ClipboardPolicy.Ready) return 1;
        await pipe.ReadExactlyAsync(header, token);
        int size = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (!ClipboardPolicy.PngSize(size)) return 1;
        var data = new byte[size];
        await pipe.ReadExactlyAsync(data, token);
        output.Write(header);
        output.Write(data);
        return 0;
    }

    private static T OnClipboardThread<T>(Func<T> action, T busy, int timeout)
    {
        if (!ClipboardWriter.Wait(0)) return busy;
        T result = busy;
        var thread = new Thread(() =>
        {
            try { result = action(); }
            finally { ClipboardWriter.Release(); }
        }) { IsBackground = true };
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        // If OLE is blocked, no other clipboard operation is queued behind it.
        return thread.Join(timeout) ? result : busy;
    }

    private static async Task ReceiveClipboardPng(Stream connection)
    {
        using var deadline = new CancellationTokenSource(40000);
        var token = deadline.Token;
        var header = new byte[sizeof(int)];
        await connection.ReadExactlyAsync(header, token);
        int size = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (!ClipboardPolicy.PngSize(size))
        {
            connection.WriteByte(ClipboardPolicy.TooLarge);
            return;
        }
        var consent = OnClipboardThread(() => ClipboardPolicy.Consent(Desktop.RequireInteractive,
            GetClipboardSequenceNumber, () => ConfirmPng(size)), (ClipboardPolicy.Busy, 0u), PngApprovalMs + 1000);
        connection.WriteByte(consent.Item1);
        if (consent.Item1 != ClipboardPolicy.Ready) return;
        var png = new byte[size];
        await connection.ReadExactlyAsync(png, token);
        if (ClipboardPolicy.PngLength(png) != png.Length)
        {
            connection.WriteByte(ClipboardPolicy.TooLarge);
            return;
        }
        token.ThrowIfCancellationRequested();
        byte result = OnClipboardThread(() =>
        {
            using var bytes = new MemoryStream(png, writable: false);
            var item = new DataObject(PngFormat, bytes, false);
            return ClipboardPolicy.Write(Desktop.RequireInteractive, GetClipboardSequenceNumber,
                () => System.Windows.Clipboard.SetDataObject(item, copy: true),
                () => IsClipboardFormatAvailable(RegisterClipboardFormat(PngFormat)), consent.Item2)
                ? ClipboardPolicy.Ready : ClipboardPolicy.Busy;
        }, ClipboardPolicy.Busy, 2000);
        connection.WriteByte(result);
    }

    private static bool ConfirmPng(int size)
    {
        var prompt = new Window
        {
            Title = "Clipferry", Width = 370, SizeToContent = SizeToContent.Height,
            ResizeMode = ResizeMode.NoResize, WindowStartupLocation = WindowStartupLocation.CenterScreen, Topmost = true,
        };
        var content = new StackPanel { Margin = new Thickness(20) };
        content.Children.Add(new TextBlock
        {
            Text = $"Replace this clipboard with one PNG image ({size:N0} bytes) from an authenticated Clipferry sender?",
            TextWrapping = TextWrapping.Wrap,
        });
        var buttons = new StackPanel
        {
            Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right,
            Margin = new Thickness(0, 16, 0, 0),
        };
        var decline = new Button { Content = "_Decline", IsCancel = true, IsDefault = true, MinWidth = 85 };
        var accept = new Button { Content = "_Copy here", MinWidth = 85, Margin = new Thickness(8, 0, 0, 0) };
        accept.Click += (_, _) => prompt.DialogResult = true;
        buttons.Children.Add(decline);
        buttons.Children.Add(accept);
        content.Children.Add(buttons);
        prompt.Content = content;
        prompt.Loaded += (_, _) => decline.Focus();
        var timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(PngApprovalMs) };
        timer.Tick += (_, _) => prompt.Close();
        timer.Start();
        try { return prompt.ShowDialog() == true; }
        finally { timer.Stop(); }
    }

    private static async Task SendClipboardPng(Stream connection)
    {
        var (status, png) = OnClipboardThread(() => ClipboardPolicy.ReadPng(Desktop.RequireInteractive,
            GetClipboardSequenceNumber, ReadNativePng), (ClipboardPolicy.Busy, (byte[]?)null), 2000);
        connection.WriteByte(status);
        if (png is null) return;
        using var deadline = new CancellationTokenSource(10000);
        var header = new byte[sizeof(int)];
        BinaryPrimitives.WriteInt32LittleEndian(header, png.Length);
        await connection.WriteAsync(header, deadline.Token);
        await connection.WriteAsync(png, deadline.Token);
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern uint RegisterClipboardFormat(string format);
    [DllImport("user32.dll")] private static extern nint GetClipboardData(uint format);
    [DllImport("kernel32.dll")] private static extern nuint GlobalSize(nint memory);
    [DllImport("kernel32.dll")] private static extern nint GlobalLock(nint memory);
    [DllImport("kernel32.dll")] private static extern bool GlobalUnlock(nint memory);

    private static unsafe (byte, byte[]?) ReadNativePng()
    {
        uint format = RegisterClipboardFormat(PngFormat);
        if (format == 0 || !OpenClipboard(IntPtr.Zero)) return (ClipboardPolicy.Busy, null);
        try
        {
            if (!IsClipboardFormatAvailable(format)) return (ClipboardPolicy.Empty, null);
            nint handle = GetClipboardData(format);
            if (handle == 0) return (ClipboardPolicy.Busy, null);
            nuint size = GlobalSize(handle);
            if (size == 0 || size > ClipboardPolicy.MaxPngBytes) return (ClipboardPolicy.TooLarge, null);
            nint pointer = GlobalLock(handle);
            if (pointer == 0) return (ClipboardPolicy.Busy, null);
            try
            {
                var data = new ReadOnlySpan<byte>((void*)pointer, (int)size);
                int length = ClipboardPolicy.PngLength(data);
                // GlobalSize may include zero padding added by the allocator.
                if (length == 0 || data[length..].ContainsAnyExcept((byte)0)) return (ClipboardPolicy.TooLarge, null);
                return (ClipboardPolicy.Ready, data[..length].ToArray());
            }
            finally { GlobalUnlock(handle); }
        }
        finally { CloseClipboard(); }
    }
}
