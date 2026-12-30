using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Threading;
using Microsoft.Win32.SafeHandles;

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
internal sealed class WindowCadence : IDisposable
{
    private const uint CreateWaitableTimerHighResolution = 0x00000002;
    private const uint TimerAllAccess = 0x001F0003;

    private readonly WaitHandle[] events;
    private readonly WaitHandle[]? pacing;
    private readonly ManualResetEvent? timer;
    private long next;

    public WindowCadence(AutoResetEvent arrived, CancellationToken stop)
    {
        events = [stop.WaitHandle, arrived];
        if (!OperatingSystem.IsWindows()) return;
        SafeWaitHandle handle = CreateWaitableTimerExW(0, null, CreateWaitableTimerHighResolution, TimerAllAccess);
        if (handle.IsInvalid)
        {
            handle.Dispose();
            return;
        }
        timer = new ManualResetEvent(false) { SafeWaitHandle = handle };
        pacing = [stop.WaitHandle, timer];
    }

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
            if (!WaitPacing(remaining)) return false;
            now = Stopwatch.GetElapsedTime(0).Ticks;
        }
        // EOF takes priority even when both handles are signaled.
        return WaitHandle.WaitAny(events, Milliseconds(checkBy - now)) != 0;
    }

    private bool WaitPacing(long remaining)
    {
        if (timer != null && pacing != null)
        {
            // Negative FILETIME due time is relative in 100 ns ticks (same unit as TimeSpan ticks).
            long due = -remaining;
            if (SetWaitableTimer(timer.SafeWaitHandle, ref due, 0, 0, 0, false))
                return WaitHandle.WaitAny(pacing) != 0;
        }
        return !events[0].WaitOne(Milliseconds(remaining));
    }

    public void Dispose() => timer?.Dispose();

    private static int Milliseconds(long ticks) => ticks <= 0 ? 0 :
        (int)((ticks + TimeSpan.TicksPerMillisecond - 1) / TimeSpan.TicksPerMillisecond);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern SafeWaitHandle CreateWaitableTimerExW(
        nint securityAttributes, string? timerName, uint flags, uint desiredAccess);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool SetWaitableTimer(
        SafeWaitHandle handle, ref long dueTime, int period, nint completionRoutine, nint arg,
        [MarshalAs(UnmanagedType.Bool)] bool resume);
}
