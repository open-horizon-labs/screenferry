using System;
using System.Buffers.Binary;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

namespace Screenferry;

internal static class ClipboardPolicy
{
    // Distinct from every request mode and the write acknowledgement (0/1).
    internal const byte Ready = (byte)'r', Locked = (byte)'l', Busy = (byte)'b', Empty = (byte)'e', TooLarge = (byte)'t';
    internal const byte Declined = (byte)'d';
    internal const int MaxPngBytes = 32 << 20;
    private static readonly UTF8Encoding Utf8 = new(false, true);
    private static readonly uint[] CrcTable = CreateCrcTable();

    internal static bool PngSize(int length) => length is > 0 and <= MaxPngBytes;

    private static uint[] CreateCrcTable()
    {
        var table = new uint[256];
        for (uint i = 0; i < table.Length; i++)
        {
            uint crc = i;
            for (int bit = 0; bit < 8; bit++)
                crc = (crc >> 1) ^ ((crc & 1) == 0 ? 0u : 0xedb88320u);
            table[i] = crc;
        }
        return table;
    }

    // Return the length through IEND. The caller decides whether native allocator padding is allowed.
    internal static int PngLength(ReadOnlySpan<byte> data)
    {
        if (!PngSize(data.Length) || data.Length < 8 ||
            BinaryPrimitives.ReadUInt64BigEndian(data) != 0x89504e470d0a1a0aUL)
            return 0;
        bool image = false;
        for (int offset = 8; offset <= data.Length - 12;)
        {
            uint size = BinaryPrimitives.ReadUInt32BigEndian(data[offset..]);
            if (size > data.Length - offset - 12) return 0;
            int end = offset + 8 + (int)size;
            var chunk = data[(offset + 4)..end];
            uint crc = uint.MaxValue;
            foreach (byte value in chunk)
                crc = CrcTable[(crc ^ value) & 0xff] ^ (crc >> 8);
            if (~crc != BinaryPrimitives.ReadUInt32BigEndian(data[end..])) return 0;
            var type = chunk[..4];
            if (offset == 8)
            {
                if (!type.SequenceEqual("IHDR"u8) || size != 13 ||
                    BinaryPrimitives.ReadInt32BigEndian(chunk[4..]) <= 0 ||
                    BinaryPrimitives.ReadInt32BigEndian(chunk[8..]) <= 0)
                    return 0;
            }
            else if (type.SequenceEqual("IHDR"u8)) return 0;
            else if (type.SequenceEqual("IDAT"u8) && size != 0) image = true;
            else if (type.SequenceEqual("IEND"u8)) return size == 0 && image ? end + 4 : 0;
            offset = end + 4;
        }
        return 0;
    }

    internal static (byte, uint) Consent(Action requireInteractive, Func<uint> sequence, Func<bool> approve)
    {
        try
        {
            requireInteractive();
            uint before = sequence();
            if (!approve()) return (Declined, 0);
            requireInteractive();
            return before == sequence() ? (Ready, before) : (Busy, 0);
        }
        catch (UnauthorizedAccessException) { return (Locked, 0); }
    }

    internal static (byte, byte[]?) ReadPng(Action requireInteractive, Func<uint> sequence, Func<(byte, byte[]?)> read)
    {
        try
        {
            requireInteractive();
            uint before = sequence();
            var result = read();
            requireInteractive();
            return before == sequence() ? result : (Busy, null);
        }
        catch (UnauthorizedAccessException) { return (Locked, null); }
    }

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

    internal static bool Write(Action requireInteractive, Func<uint> sequence, Action set, Func<bool> hasFormat,
        uint? consentSequence = null)
    {
        try
        {
            requireInteractive();
            uint before = sequence();
            if (consentSequence.HasValue && consentSequence.Value != before) return false;
            set();
            requireInteractive();
            // An existing clipboard item must not turn a no-op into success.
            uint after = sequence();
            return after != 0 && after != before && hasFormat() && sequence() == after;
        }
        catch (UnauthorizedAccessException) { return false; }
        catch (ExternalException) { return false; } // OLE clipboard unavailable.
    }
}
