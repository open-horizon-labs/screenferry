using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

namespace Screenferry;

internal static class ClipboardPolicy
{
    // Distinct from every request mode and the write acknowledgement (0/1).
    internal const byte Ready = (byte)'r', Locked = (byte)'l', Busy = (byte)'b', Empty = (byte)'e', TooLarge = (byte)'t';
    private static readonly UTF8Encoding Utf8 = new(false, true);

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

    // Ready is the only status that carries text. Nothing is returned unless the
    // desktop stayed interactive and the clipboard unchanged around the read.
    internal static byte Read(Action requireInteractive, Func<uint> sequence, Func<bool> hasUnicode,
        Func<string?> getText, int maxBytes, out byte[]? utf8)
    {
        utf8 = null;
        try
        {
            requireInteractive();
            uint before = sequence();
            if (!hasUnicode())
            {
                requireInteractive();
                return Empty;
            }
            var text = getText();
            requireInteractive();
            if (sequence() != before) return Busy;
            if (string.IsNullOrEmpty(text)) return Empty;
            // Every UTF-16 unit needs at least one byte, so skip encoding obvious overflows.
            if (text.Length > maxBytes || text.Contains('\0') || Utf8.GetByteCount(text) > maxBytes)
                return TooLarge;
            utf8 = Utf8.GetBytes(text);
            return Ready;
        }
        catch (UnauthorizedAccessException) { return Locked; }
        catch (ExternalException) { return Busy; } // OLE clipboard unavailable.
        catch (EncoderFallbackException) { return TooLarge; } // Unpaired surrogate: not transferable.
    }

    internal static int Refuse(byte status, Stream error)
    {
        error.Write(status switch
        {
            Locked => "LOCKED\n"u8,
            Busy => "BUSY\n"u8,
            Empty => "EMPTY\n"u8,
            TooLarge => "TOO_LARGE\n"u8,
            _ => throw new IOException("Unknown clipboard response"),
        });
        return 1;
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
