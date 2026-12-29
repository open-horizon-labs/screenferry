using System;
using System.Diagnostics;
using System.IO;
using System.Threading;
using System.Threading.Channels;
using System.Threading.Tasks;

namespace Screenferry;

// One local BGRA attachment. Only timestamps, packet ordinals and sizes
// cross the queue; neither the input seat nor capture waits for disk I/O.
internal sealed class WindowTiming : IDisposable
{
    private readonly record struct Sample(long Start, long End, int Sequence = 0, int Bytes = 0, long Wgc = 0, long Poll = 0);
    private readonly Channel<Sample> samples = Channel.CreateBounded<Sample>(256);
    private readonly long deadline;
    private volatile bool stopped;
    private int count;
    // Only the video pump accesses these fields.
    private int sequence;
    private long poll, wgc;

    private WindowTiming(long deadline) => this.deadline = deadline;

    private static long Now => Stopwatch.GetElapsedTime(0).Ticks / 10;

    private static bool Armed(FileInfo arm)
    {
        arm.Refresh();
        return arm.Exists && (arm.Attributes & (FileAttributes.Directory | FileAttributes.ReparsePoint | FileAttributes.Device)) == 0;
    }

    public static WindowTiming? Open()
    {
        try
        {
            string root = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (!Path.IsPathFullyQualified(root) || root.StartsWith(@"\\", StringComparison.Ordinal)) return null;
            var directory = new DirectoryInfo(Path.Combine(root, "Screenferry", "timing"));
            if (!directory.Exists || ((directory.Attributes | directory.Parent!.Attributes) & FileAttributes.ReparsePoint) != 0)
                return null;
            var arm = new FileInfo(Path.Combine(directory.FullName, "arm"));
            if (!Armed(arm)) return null;
            var stamp = arm.LastWriteTimeUtc;
            long now = Now;
            TimeSpan age = DateTime.UtcNow - stamp;
            var lifetime = TimeSpan.FromSeconds(300);
            if (age < TimeSpan.Zero || age >= lifetime) return null;
            // Use wall time only to admit the stream. Rearming never extends it.
            var timing = new WindowTiming(now + (lifetime - age).Ticks / 10);
            string path = Path.Combine(directory.FullName, $"guest-{Guid.NewGuid():N}.log");
            _ = timing.Drain(path, arm, stamp);
            return timing;
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException or System.Security.SecurityException
            or ArgumentException or NotSupportedException) { return null; }
    }

    public long Stamp()
    {
        if (stopped) return 0;
        long now = Now;
        return now < deadline ? now : 0;
    }

    public void Selected(long polled, long captured) => (poll, wgc) = (polled, captured);
    public void Key(long arrival, long injected) => Record(new(arrival, injected));
    public void Sent(int bytes, long packed, long validated) => Record(new(packed, validated, ++sequence, bytes, wgc, poll));

    private void Record(Sample sample)
    {
        // Truncate rather than lose a packet in the middle of a join.
        if (Interlocked.Increment(ref count) > 32768 || !samples.Writer.TryWrite(sample)) Dispose();
    }

    private async Task Drain(string path, FileInfo arm, DateTime stamp)
    {
        try
        {
            using var file = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.Read | FileShare.Delete);
            using var output = new StreamWriter(file) { AutoFlush = true };
            // Wake even on a static window so disarming closes the handle.
            using var heartbeat = new Timer(_ => samples.Writer.TryWrite(default), null, 1000, 1000);
            long nextCheck = 0;
            await foreach (var sample in samples.Reader.ReadAllAsync().ConfigureAwait(false))
            {
                long now = Now;
                if (now >= deadline) break;
                if (now >= nextCheck)
                {
                    if (!Armed(arm) || arm.LastWriteTimeUtc != stamp) break;
                    nextCheck = now + 1_000_000;
                }
                if (sample.Start == 0) continue; // heartbeat
                if (sample.Sequence == 0)
                    output.WriteLine($"K {sample.Start} {sample.End}");
                else
                    output.WriteLine($"F {sample.Sequence} {sample.Bytes} {sample.Wgc} {sample.Poll} {sample.Start} {sample.End}");
            }
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException or System.Security.SecurityException
            or ArgumentException or NotSupportedException) { }
        finally { Dispose(); }
    }

    public void Dispose()
    {
        stopped = true;
        samples.Writer.TryComplete();
    }
}
