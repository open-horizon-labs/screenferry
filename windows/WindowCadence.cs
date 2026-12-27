using System;

namespace Screenferry;

// All timestamps use Stopwatch elapsed TimeSpan ticks, not raw counter ticks.
internal struct WindowCadence
{
    private const long Period = TimeSpan.TicksPerSecond / 30;
    private long lastUpdate;

    public long Remaining(long start, long finish, bool frame)
    {
        // Both encoders budget for 30 fps. A missing or unchanged SFNB
        // picture doesn't spend that budget: retry promptly while active,
        // then back off to one poll per 60 Hz refresh when idle.
        long interval = Period;
        if (frame) lastUpdate = start;
        else interval = start - lastUpdate < 3 * Period ? Period / 4 : Period / 2;

        // Include conversion and write time, but never accrue missed ticks.
        return Math.Max(0, interval - (finish - start));
    }
}
