using System;
using System.Buffers.Binary;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Threading;
using Microsoft.Win32.SafeHandles;

namespace Screenferry;

internal static class WindowStream
{
    public const byte Nv12Mode = 0xf9, ListMode = 0xfc, StreamMode = 0xfd;

    public static bool Valid(string id, string mask) => id.Length == 32 &&
        !id.AsSpan().ContainsAnyExcept("0123456789abcdef") && mask is [>= '0' and <= '3'];

    public static void Relay(NamedPipeClientStream pipe, string[] args)
    {
        bool list = args.Length == 1;
        byte mode = list ? ListMode : args[0] == "--window-nv12" ? Nv12Mode : StreamMode;
        pipe.WriteByte(mode);
        if (pipe.ReadByte() != mode) throw new IOException();
        using var output = Console.OpenStandardOutput();
        if (list)
        {
            if (pipe.ReadByte() != '[') throw new IOException();
            output.WriteByte((byte)'[');
            pipe.CopyTo(output);
            return;
        }
        pipe.Write(Encoding.ASCII.GetBytes(args[1] + args[2]));
        // Both ends use overlapped handles; a static window with no outstanding
        // video must not prevent a key, button release or EOF reaching the broker.
        using var end = new CancellationTokenSource();
        new Thread(() =>
        {
            try
            {
                using var input = Console.OpenStandardInput();
                var packet = new byte[7];
                while (input.ReadAtLeast(packet, packet.Length, false) == packet.Length) pipe.Write(packet);
            }
            catch (IOException) { }
            catch (ObjectDisposedException) { }
            finally
            {
                try { end.Cancel(); } catch (ObjectDisposedException) { }
                pipe.Dispose();
            }
        }) { IsBackground = true }.Start();
        try
        {
            var bytes = new byte[65536];
            int n = pipe.ReadAtLeastAsync(bytes, 12, cancellationToken: end.Token)
                .AsTask().GetAwaiter().GetResult();
            output.Write(bytes, 0, n);
            while ((n = pipe.ReadAsync(bytes, end.Token).AsTask().GetAwaiter().GetResult()) > 0)
                output.Write(bytes, 0, n);
        }
        catch (OperationCanceledException) when (end.IsCancellationRequested) { }
        catch (ObjectDisposedException) when (end.IsCancellationRequested) { }
    }

    public static void Serve(NamedPipeServerStream pipe, SecurityIdentifier user, byte mode)
    {
        try
        {
            Desktop.RequireInteractive();
            pipe.WriteByte(mode);
            if (mode == ListMode)
            {
                WindowTarget.List(pipe, user);
                return;
            }
            Span<byte> request = stackalloc byte[33];
            pipe.ReadExactly(request);
            string id = Encoding.ASCII.GetString(request[..32]), mask = Encoding.ASCII.GetString(request[32..]);
            if (!Valid(id, mask)) return;
            using var target = WindowTarget.Acquire(id);
            using var capture = new WindowCapture(target);
            target.Validate();
            using var input = new WindowInput(target, mask[0] - '0');
            Pump(pipe, target, input, capture, mode == Nv12Mode);
        }
        catch (Exception e) when (e is IOException or InvalidDataException or UnauthorizedAccessException or ArgumentException
            or InvalidOperationException or ExternalException or System.ComponentModel.Win32Exception or OperationCanceledException
            or NotSupportedException or DllNotFoundException or EntryPointNotFoundException or InvalidCastException or TimeoutException)
        {
            // A protected, closed or unavailable window ends just this connection.
            Console.Error.WriteLine($"Window forwarding stopped ({e.HResult:x8}).");
        }
    }

    private static void Pump(NamedPipeServerStream pipe, WindowTarget target, WindowInput input, WindowCapture capture, bool raw)
    {
        using var timeout = new CancellationTokenSource();
        byte[] packet = Array.Empty<byte>();
        bool first = true;
        void WriteH264(ReadOnlySpan<byte> data)
        {
            int prefix = first ? 12 : 0;
            int length = prefix + 12 + data.Length;
            if (packet.Length < length) packet = GC.AllocateUninitializedArray<byte>(Math.Max(length, 65536));
            if (first)
            {
                BinaryPrimitives.WriteUInt16BigEndian(packet, (ushort)capture.Width);
                BinaryPrimitives.WriteUInt16BigEndian(packet.AsSpan(2), (ushort)capture.Height);
                BinaryPrimitives.WriteSingleBigEndian(packet.AsSpan(4), 1);
                BinaryPrimitives.WriteSingleBigEndian(packet.AsSpan(8), 1);
            }
            BinaryPrimitives.WriteInt32BigEndian(packet.AsSpan(prefix), data.Length);
            BinaryPrimitives.WriteInt64BigEndian(packet.AsSpan(prefix + 4), Stopwatch.GetElapsedTime(0).Ticks / 10);
            data.CopyTo(packet.AsSpan(prefix + 12));
            Send(packet.AsMemory(0, length));
        }

        void Send(ReadOnlyMemory<byte> frame)
        {
            target.Validate();
            timeout.CancelAfter(4000);
            pipe.WriteAsync(frame, timeout.Token).AsTask().GetAwaiter().GetResult();
            timeout.CancelAfter(Timeout.Infinite);
            if (first) target.Presented();
            first = false;
        }

        Action<ReadOnlySpan<byte>>? write = raw ? null : WriteH264;
        Span<byte> record = stackalloc byte[7];
        long deadline = Environment.TickCount64 + 12000, next = 0, check = 0;
        while (PeekNamedPipe(pipe.SafePipeHandle, 0, 0, 0, out uint available, 0))
        {
            for (int i = 0; i < 32 && available >= 7; i++, available -= 7)
            {
                pipe.ReadExactly(record);
                if (!first) input.Consume(record);
            }
            long now = Environment.TickCount64;
            if (first && now >= deadline) throw new TimeoutException();
            if (now >= check)
            {
                target.Validate();
                check = now + 100;
            }
            if (now >= next)
            {
                next = now + 33;
                if (write != null) capture.Encode(write);
                else
                {
                    var frame = capture.ReadNv12();
                    if (!frame.IsEmpty) Send(frame);
                }
            }
            if (available < 7 && (!raw || Environment.TickCount64 < next)) Thread.Sleep(5);
        }
    }

    [DllImport("kernel32.dll")] private static extern bool PeekNamedPipe(SafePipeHandle pipe, nint buffer,
        int size, nint read, out uint available, nint left);
}
