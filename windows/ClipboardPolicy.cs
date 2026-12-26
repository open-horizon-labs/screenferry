using System;
using System.IO;
using System.Runtime.InteropServices;

namespace Screenferry;

internal static class ClipboardPolicy
{
    // Distinct from every request mode and the write acknowledgement (0/1).
    private const byte Ready = (byte)'r', Locked = (byte)'l', Busy = (byte)'b';

    internal static byte Check(Action requireInteractive, Func<bool> open, Func<bool> close)
    {
        try
        {
            requireInteractive();
            // No clipboard owner, formats, data or sequence numbers needed here.
            if (!open() || !close()) return Busy;
            requireInteractive();
            return Ready;
        }
        catch (UnauthorizedAccessException) { return Locked; }
    }

    internal static int Report(byte status, Stream output)
    {
        switch (status)
        {
            case Ready: output.Write("READY\n"u8); return 0;
            case Locked: output.Write("LOCKED\n"u8); return 1;
            case Busy: output.Write("BUSY\n"u8); return 1;
            default: throw new IOException("Unknown clipboard response");
        }
    }

    internal static bool Write(Action requireInteractive, Func<uint> sequence, Action set, Func<bool> hasUnicode)
    {
        try
        {
            requireInteractive();
            uint before = sequence();
            set();
            requireInteractive();
            // A previously copied Unicode string must not turn a no-op into success.
            uint after = sequence();
            return after != 0 && after != before && hasUnicode() && sequence() == after;
        }
        catch (UnauthorizedAccessException) { return false; }
        catch (ExternalException) { return false; } // OLE clipboard unavailable.
    }
}
