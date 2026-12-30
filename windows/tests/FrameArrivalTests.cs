using System;
using System.Diagnostics;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Threading;
using Screenferry;
using static Screenferry.VideoCom;

internal static unsafe class FrameArrivalTests
{
    // Exercise the real COM delegate without requiring WinRT or a desktop.
    // The pool holds one reference until the matching registration is removed.
    private struct Pool
    {
        public void** Methods;
        public nint Handler;
    }

    private const long Token = 0x123456789abcdef;

    [UnmanagedCallersOnly(CallConvs = new[] { typeof(CallConvStdcall) })]
    private static int Add(Pool* pool, nint handler, long* token)
    {
        ((delegate* unmanaged[Stdcall]<nint, uint>)Method(handler, 1))(handler);
        pool->Handler = handler;
        *token = Token;
        return 0;
    }

    [UnmanagedCallersOnly(CallConvs = new[] { typeof(CallConvStdcall) })]
    private static int Remove(Pool* pool, long token)
    {
        if (token != Token) return unchecked((int)0x80070057);
        Release(ref pool->Handler);
        return 0;
    }

    private static void Invoke(nint handler) =>
        VideoCom.Check(((delegate* unmanaged[Stdcall]<nint, nint, nint, int>)Method(handler, 3))(handler, 0, 0));

    public static void Run(Action<bool, string> check)
    {
        void** methods = stackalloc void*[10];
        methods[8] = (delegate* unmanaged[Stdcall]<Pool*, nint, long*, int>)&Add;
        methods[9] = (delegate* unmanaged[Stdcall]<Pool*, long, int>)&Remove;
        Pool primary = new() { Methods = methods }, popup = new() { Methods = methods };
        using var wake = new AutoResetEvent(false);
        using var main = new FrameArrival((nint)(&primary), wake);
        using var toolbar = new FrameArrival((nint)(&popup), wake);
        using var end = new CancellationTokenSource();
        var keys = new KeyboardCadence();
        check(keys.AfterPause(0), "First key didn't wake the compositor");
        check(!keys.AfterPause(110) && !keys.AfterPause(220) && !keys.AfterPause(419),
            "Sustained typing rearmed the compositor during a burst");
        check(keys.AfterPause(619) && !keys.AfterPause(619), "Pause didn't wake exactly once");

        using var cadence = new WindowCadence(wake, end.Token);
        check(cadence.Wait(0) && main.Take() == 0 && toolbar.Take() == 0,
            "Idle maintenance was skipped or tried to dequeue a frame");
        Invoke(primary.Handler);
        Invoke(popup.Handler);
        Invoke(primary.Handler);
        check(cadence.Wait(0) && !wake.WaitOne(0) && main.Take() > 1 && toolbar.Take() == 1 && main.Take() == 0,
            "Coalescing lost a pool's arrival or allowed unsafe single-frame damage hints");

        nint inFlight = Query(primary.Handler, typeof(IFrameArrived).GUID);
        try
        {
            main.Dispose();
            check(primary.Handler == 0, "FrameArrived registration outlived its pool");
            using var resized = new FrameArrival((nint)(&primary), wake);
            Invoke(inFlight);
            check(!wake.WaitOne(0) && main.Take() == 0 && resized.Take() == 0,
                "A callback racing unsubscribe woke the replacement pool");
            Invoke(primary.Handler);
            check(wake.WaitOne(0) && resized.Take() == 1, "Resize lost the first fresh frame");
        }
        finally { Release(ref inFlight); }

        const long ms = TimeSpan.TicksPerMillisecond, start = 1000 * ms;
        check(cadence.Remaining(start) == 0, "Initial capture incurred a frame delay");
        cadence.Sent(start);
        long nextStart = start + 144 * ms;
        check(cadence.Remaining(nextStart) == 0, "A blocked write added a second delay");
        cadence.Sent(nextStart);
        long wait = cadence.Remaining(nextStart + 12 * ms);
        check(wait > 21 * ms && wait < 22 * ms,
            "Catch-up burst or conversion time added to the frame interval");
        long missed = nextStart + 12 * ms + wait;
        check(cadence.Remaining(missed) == 0 && cadence.Remaining(missed + start) == 0,
            "A duplicate or idle interval delayed the next redraw");

        end.Cancel();
        Invoke(popup.Handler);
        long now = Stopwatch.GetElapsedTime(0).Ticks;
        check(!cadence.Wait(now + 100 * ms) && wake.WaitOne(0), "An arrival took precedence over EOF");
        cadence.Sent(now);
        check(!cadence.Wait(now + 100 * ms), "Frame pacing ignored cancellation");
    }
}
