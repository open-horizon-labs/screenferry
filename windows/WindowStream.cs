using System;
using System.Buffers.Binary;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Win32.SafeHandles;

namespace Screenferry;

internal static class WindowStream
{
    public const byte CodecsMode = 0xf5, BgraMode = 0xf6, Nv12Mode = 0xf9, ListMode = 0xfc, StreamMode = 0xfd;

    public const byte FitMode = 0xf1, AppsMode = 0xf3, LaunchMode = 0xf4;

    public static bool ValidId(string id) => id.Length == 32 && !id.AsSpan().ContainsAnyExcept("0123456789abcdef");
    public static bool Valid(string[] args) =>
        args is ["--window" or "--window-nv12" or "--window-bgra", var id, var mask, ..]
        && ValidId(id) && mask is [>= '0' and <= '3']
        && (args.Length == 3 || (args.Length == 4 && args[3] == "--restore" && mask != "0"));

    public static void Relay(NamedPipeClientStream pipe, string[] args)
    {
        if (args[0] == "--window-codecs")
        {
            pipe.WriteByte(CodecsMode);
            if (pipe.ReadByte() != BgraMode) throw new IOException();
            Console.WriteLine("BGRA");
            return;
        }
        byte mode = args[0] switch
        {
            "--window-fit" => FitMode,
            "--list-apps" => AppsMode,
            "--launch-app" => LaunchMode,
            "--list-windows" => ListMode,
            "--window-nv12" => Nv12Mode,
            "--window-bgra" => BgraMode,
            "--window" => StreamMode,
            _ => throw new ArgumentException()
        };
        pipe.WriteByte(mode);
        if (pipe.ReadByte() != mode) throw new IOException();
        using var output = Console.OpenStandardOutput();
        if (mode == FitMode)
        {
            // Only advertise support after the running broker acknowledged it.
            output.Write("FIT\n"u8);
            return;
        }
        if (mode is ListMode or AppsMode or LaunchMode)
        {
            if (mode == LaunchMode) pipe.Write(Encoding.ASCII.GetBytes(args[1]));
            if (pipe.ReadByte() != '[') throw new IOException();
            output.WriteByte((byte)'[');
            pipe.CopyTo(output);
            return;
        }
        Span<byte> request = stackalloc byte[33];
        Encoding.ASCII.GetBytes(args[1], request);
        request[32] = (byte)(args[2][0] | (args.Length == 4 ? WindowPolicy.RestoreFlag : 0));
        pipe.Write(request);
        // Both ends use overlapped handles; a static window with no outstanding
        // video must not prevent a key, button release or EOF reaching the broker.
        using var end = new CancellationTokenSource();
        new Thread(() =>
        {
            try
            {
                using var input = Console.OpenStandardInput();
                var packet = new byte[WindowInputBatch.RecordSize];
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
            if (mode is AppsMode or LaunchMode)
            {
                string? selection = null;
                if (mode == LaunchMode)
                {
                    Span<byte> key = stackalloc byte[32];
                    pipe.ReadExactly(key);
                    selection = Encoding.ASCII.GetString(key);
                    if (!ValidId(selection)) throw new InvalidDataException();
                }
                AppLaunch.Serve(pipe, user, selection);
                return;
            }
            Span<byte> request = stackalloc byte[33];
            pipe.ReadExactly(request);
            string id = Encoding.ASCII.GetString(request[..32]);
            if (!ValidId(id) || !WindowPolicy.DecodeMask(request[32], out int mask, out bool restore)) return;
            using var target = WindowTarget.Acquire(id, restore);
            using var input = new WindowInput(target, mask);
            using var capture = new WindowCapture(target);
            target.Validate();
            Pump(pipe, target, input, capture, mode);
        }
        catch (Exception e) when (e is IOException or InvalidDataException or UnauthorizedAccessException or ArgumentException
            or InvalidOperationException or ExternalException or System.ComponentModel.Win32Exception or OperationCanceledException
            or NotSupportedException or DllNotFoundException or EntryPointNotFoundException or InvalidCastException or TimeoutException)
        {
            // A protected, closed or unavailable window ends just this connection.
            Console.Error.WriteLine($"Window forwarding stopped ({e.HResult:x8}).");
        }
    }

    private static void Pump(NamedPipeServerStream pipe, WindowTarget target, WindowInput input, WindowCapture capture, byte mode)
    {
        using var timer = new FrameTimer();
        using var end = new CancellationTokenSource();
        input.Cancellation = end.Token;
        using var timing = mode == BgraMode ? WindowTiming.Open() : null;
        input.Timing = timing;
        byte[] packet = Array.Empty<byte>();
        bool first = true;
        long nextCheck = 0;

        void ValidateFrame(long now)
        {
            target.ValidateFrame();
            // A blocked write must not extend the interval between checks.
            nextCheck = now + TimeSpan.TicksPerSecond / 10;
        }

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

        void Send(ReadOnlyMemory<byte> frame, long packed = 0)
        {
            ValidateFrame(Stopwatch.GetElapsedTime(0).Ticks);
            end.CancelAfter(4000);
            long validated = packed != 0 ? timing!.Stamp() : 0;
            pipe.WriteAsync(frame, end.Token).AsTask().GetAwaiter().GetResult();
            end.CancelAfter(Timeout.Infinite);
            if (first)
            {
                target.Presented();
                Volatile.Write(ref first, false);
            }
            if (validated != 0) timing!.Sent(frame.Length - 12, packed, validated);
        }

        Action<ReadOnlySpan<byte>>? write = mode == StreamMode ? WriteH264 : null;
        // One overlapped reader owns all held input, including cleanup on EOF.
        // Neither a slow WARP map nor a backed-up video write delays releases.
        var reader = Task.Run(async () =>
        {
            var batch = new WindowInputBatch(input.Consume);
            try
            {
                int count;
                while ((count = await pipe.ReadAsync(batch.Free, end.Token)) > 0)
                    batch.Advance(count, !Volatile.Read(ref first), end.Token);
            }
            catch (OperationCanceledException) when (end.IsCancellationRequested) { }
            finally { end.Cancel(); }
        });
        try
        {
            var cadence = new WindowCadence();
            long deadline = Stopwatch.GetElapsedTime(0).Ticks + 12 * TimeSpan.TicksPerSecond;
            while (!end.IsCancellationRequested)
            {
                long now = Stopwatch.GetElapsedTime(0).Ticks;
                if (first && now >= deadline) throw new TimeoutException();
                bool frame = true;
                if (write != null) capture.Encode(write);
                else
                {
                    var data = capture.ReadDelta(mode == BgraMode, timing);
                    frame = !data.IsEmpty;
                    if (frame) Send(data, timing?.Stamp() ?? 0);
                }
                // H.264 can emit zero or several packets. Only Send counts as
                // a check, not a capture attempt or a cadence slot.
                long finish = Stopwatch.GetElapsedTime(0).Ticks;
                if (finish >= nextCheck)
                {
                    ValidateFrame(finish);
                    finish = Stopwatch.GetElapsedTime(0).Ticks;
                }
                long remaining = Math.Min(cadence.Remaining(now, finish, frame), nextCheck - finish);
                if (remaining > 0) timer.Sleep(remaining);
            }
        }
        finally
        {
            end.Cancel();
            reader.GetAwaiter().GetResult();
        }
    }

    // WGC requires a newer Windows build than high-resolution waitable timers.
    // A per-stream one-shot avoids changing the system timer resolution.
    private sealed class FrameTimer : WaitHandle
    {
        public FrameTimer()
        {
            const uint highResolution = 2, synchronizeAndModify = 0x100002;
            SafeWaitHandle = CreateWaitableTimerExW(0, 0, highResolution, synchronizeAndModify);
            if (SafeWaitHandle.IsInvalid) throw new System.ComponentModel.Win32Exception();
        }

        public void Sleep(long ticks)
        {
            long relative = -ticks; // relative due time, in 100 ns units
            if (!SetWaitableTimer(SafeWaitHandle, ref relative, 0, 0, 0, false))
                throw new System.ComponentModel.Win32Exception();
            WaitOne();
        }

        [DllImport("kernel32.dll", SetLastError = true, ExactSpelling = true)]
        private static extern SafeWaitHandle CreateWaitableTimerExW(nint attributes, nint name, uint flags, uint access);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool SetWaitableTimer(SafeWaitHandle timer, ref long dueTime, int period,
            nint callback, nint argument, bool resume);
    }
}
