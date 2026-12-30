using System;
using System.Diagnostics;
using System.Threading;

namespace Screenferry;

// Called under the input seat lock for each authorized key down, including
// repeats. A steady burst should not keep requesting compositor ticks.
internal struct KeyboardCadence
{
    private long? lastKey;

    public bool AfterPause(long nowMilliseconds)
    {
        bool paused = !lastKey.HasValue || nowMilliseconds - lastKey.Value >= 200;
        lastKey = nowMilliseconds;
        return paused;
    }
}

// All timestamps use Stopwatch elapsed TimeSpan ticks, not raw counter ticks.
internal sealed class WindowCadence(AutoResetEvent arrived, CancellationToken stop)
{
    private readonly WaitHandle[] events = [stop.WaitHandle, arrived];
    private long next;

    // Charge only a delivered frame. Conversion and pipe writes count toward
    // its budget; a duplicate or a resize must not delay the next redraw.
    public void Sent(long start) => next = start + TimeSpan.TicksPerSecond / 30;
    public long Remaining(long now) => Math.Max(0, next - now);

    public bool Wait(long checkBy)
    {
        long now = Stopwatch.GetElapsedTime(0).Ticks;
        long remaining = Remaining(now);
        if (remaining > 0)
        {
            // Send always validates the target, so its 100 ms maintenance
            // deadline is later than this 33 ms budget. Let arrivals coalesce.
            if (events[0].WaitOne(Milliseconds(remaining))) return false;
            now = Stopwatch.GetElapsedTime(0).Ticks;
        }
        // EOF takes priority even when both handles are signaled.
        return WaitHandle.WaitAny(events, Milliseconds(checkBy - now)) != 0;
    }

    private static int Milliseconds(long ticks) => ticks <= 0 ? 0 :
        (int)((ticks + TimeSpan.TicksPerMillisecond - 1) / TimeSpan.TicksPerMillisecond);
}
