using System;
using System.Buffers.Binary;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Numerics;
using System.Runtime.InteropServices;

namespace Screenferry;

// A raw 1920x1200 frame is 3.5 MB over guest SSH. Encode an independent
// Brotli block of XOR changes; reset the predictor whenever geometry changes.
// Keep the last sent picture and an all-zero XOR scratch buffer. An
// edit to one line of text need only touch its own pairs of scanlines.
internal sealed class WindowDelta
{
    private byte[] bgra = [], previous = [], delta = [], packet = [];
    private Rectangle[] clips = [];
    private int width, height;

    private unsafe (int Top, int Bottom) ChangedRows(WindowNv12 mode, byte* source, int pitch, bool reset)
    {
        // Bilinear sampling crosses source rows. Even when the output size
        // stays the same, never reuse direct-row history across that boundary.
        if (mode.Resample)
        {
            bgra = [];
            return (0, mode.Height);
        }

        int stride = mode.Width * 4, bytes = stride * mode.Height;
        int top = 0, bottom = mode.Height;
        ReadOnlySpan<byte> Row(int y) => new(source + (nint)y * pitch, stride);
        bool Same(int y) => Row(y).SequenceEqual(bgra.AsSpan(y * stride, stride));

        if (bgra.Length < bytes) bgra = GC.AllocateUninitializedArray<byte>(bytes);
        else if (!reset)
        {
            while (top < bottom && Same(top)) top++;
            if (top == bottom) return (0, 0);
            while (bottom > top + 1 && Same(bottom - 1)) bottom--;
            // Chroma covers both rows, including an unchanged neighbour.
            top &= ~1;
            bottom = (bottom + 1) & ~1;
        }
        for (int y = top; y < bottom; y++) Row(y).CopyTo(bgra.AsSpan(y * stride, stride));
        return (top, bottom);
    }

    private static void XorAndRemember(Span<byte> history, Span<byte> update)
    {
        var old = MemoryMarshal.Cast<byte, Vector<byte>>(history);
        var next = MemoryMarshal.Cast<byte, Vector<byte>>(update);
        for (int i = 0; i < next.Length; i++)
        {
            var value = next[i];
            next[i] = old[i] ^ value;
            old[i] = value;
        }
        for (int i = next.Length * Vector<byte>.Count; i < update.Length; i++)
        {
            byte value = update[i];
            update[i] ^= history[i];
            history[i] = value;
        }
    }

    private const int Header = 12;

    private Span<byte> Prepare(int bytes, bool reset)
    {
        if (previous.Length < bytes)
        {
            previous = GC.AllocateUninitializedArray<byte>(bytes);
            delta = new byte[bytes];
            packet = GC.AllocateUninitializedArray<byte>(Header + BrotliEncoder.GetMaxCompressedLength(bytes));
        }
        return (reset ? previous : delta).AsSpan(0, bytes);
    }

    public unsafe ReadOnlyMemory<byte> BgraFrame(WindowNv12 mode, byte* source, int pitch)
    {
        bool reset = width != mode.Width || height != mode.Height;
        int stride = mode.Width * 4;
        var data = Prepare(stride * mode.Height, reset);
        int top = mode.Height, bottom = 0;
        for (int y = 0; y < mode.Height; y++)
        {
            var row = data.Slice(y * stride, stride);
            var history = previous.AsSpan(y * stride, stride);
            if (mode.Resample)
            {
                mode.ScaleBgraRow(source, pitch, y, row);
                if (!reset)
                {
                    XorAndRemember(history, row);
                    if (!row.ContainsAnyExcept((byte)0)) continue;
                }
            }
            else
            {
                var pixels = new ReadOnlySpan<byte>(source + (nint)y * pitch, stride);
                if (!reset && pixels.SequenceEqual(history)) continue;
                pixels.CopyTo(row);
                if (!reset) XorAndRemember(history, row);
            }
            top = Math.Min(top, y);
            bottom = y + 1;
        }
        if (bottom == 0) return default;
        var packet = Pack("SFBG"u8, mode, data);
        if (!reset) data.Slice(top * stride, (bottom - top) * stride).Clear();
        return packet;
    }

    // Scan each covered pixel at most once, even for overlapping WGC hints.
    // Sort by left edge so each row needs just a high-water mark.
    private ReadOnlySpan<Rectangle> ClipDamage(ReadOnlySpan<Rectangle> damage, out int top, out int bottom)
    {
        if (clips.Length < Math.Max(1, damage.Length)) clips = new Rectangle[Math.Max(1, damage.Length)];
        if (damage.IsEmpty)
        {
            top = 0;
            bottom = height;
            clips[0] = new Rectangle(0, 0, width, height);
            return clips.AsSpan(0, 1);
        }

        top = height;
        bottom = 0;
        int count = 0;
        foreach (var r in damage)
        {
            int x = Math.Max(0, r.X), y = Math.Max(0, r.Y);
            long right = Math.Min(width, (long)r.X + r.Width), end = Math.Min(height, (long)r.Y + r.Height);
            if (right <= x || end <= y) continue;
            clips[count++] = Rectangle.FromLTRB(x, y, (int)right, (int)end);
            top = Math.Min(top, y);
            bottom = Math.Max(bottom, (int)end);
        }
        var result = clips.AsSpan(0, count);
        if (count > 1) result.Sort(static (a, b) => a.X.CompareTo(b.X));
        return result;
    }

    // Return the byte offset of the first run that won't fit. The predictor
    // is still untouched: earlier runs can become either patches or XOR.
    private static int CollectRuns(ReadOnlySpan<byte> pixels, ReadOnlySpan<byte> history, int left, int y,
        Span<Rectangle> patches, Span<ushort> byColumn, ref int count, ref int remaining)
    {
        var current = MemoryMarshal.Cast<byte, uint>(pixels);
        var old = MemoryMarshal.Cast<byte, uint>(history);
        int i = 0;
        while (i < current.Length)
        {
            i += current[i..].CommonPrefixLength(old[i..]);
            if (i == current.Length) break;
            int start = i, x = left + i;
            do i++; while (i < current.Length && current[i] != old[i]);
            int length = i - start;

            // A one-based index per column joins identical runs on adjacent
            // rows without searching all previous patches for each run.
            int index = byColumn[x] - 1;
            bool extend = index >= 0 && patches[index].Bottom == y && patches[index].Width == length;
            int cost = length * 4 + (extend ? 0 : 8);
            if (cost > remaining || (!extend && count == patches.Length)) return start * 4;
            remaining -= cost;
            if (extend) patches[index].Height++;
            else
            {
                patches[count++] = new Rectangle(x, y, length, 1);
                byColumn[x] = (ushort)count;
            }
            i++; // the pixel that ended this run already matched
        }
        return pixels.Length;
    }

    private void RecordXor(int offset, ReadOnlySpan<byte> pixels)
    {
        var row = delta.AsSpan(offset, pixels.Length);
        pixels.CopyTo(row);
        XorAndRemember(previous.AsSpan(offset, pixels.Length), row);
    }

    // Negotiated native BGRA only. As with BgraFrame, the returned packet
    // borrows encoder storage until the next frame.
    public unsafe ReadOnlyMemory<byte> RegionFrame(WindowNv12 mode, byte* source, int pitch, ReadOnlySpan<Rectangle> damage)
    {
        if (mode.Resample || width != mode.Width || height != mode.Height)
            return BgraFrame(mode, source, pitch);

        var hints = ClipDamage(damage, out int top, out int bottom);
        if (hints.IsEmpty) return default;
        Span<Rectangle> patches = stackalloc Rectangle[256];
        Span<ushort> byColumn = stackalloc ushort[width];
        byColumn.Clear();
        int stride = width * 4, count = 0;
        // Stop looking for runs on dense redraws. Bound both the patch
        // payload (including headers) and time spent finding individual runs.
        int budget = Math.Min(1 << 20, Math.Max(12, stride * height / 2)), remaining = budget;
        bool full = false;
        for (int y = top; y < bottom; y++)
        {
            int covered = 0;
            foreach (var hint in hints)
            {
                if (y < hint.Top || y >= hint.Bottom || hint.Right <= covered) continue;
                int x = Math.Max(covered, hint.Left);
                covered = hint.Right;
                int offset = y * stride + x * 4;
                var pixels = new ReadOnlySpan<byte>(source + (nint)y * pitch + x * 4, (covered - x) * 4);
                int done = full ? 0 : CollectRuns(pixels, previous.AsSpan(offset, pixels.Length), x, y,
                    patches, byColumn, ref count, ref remaining);
                if (done == pixels.Length) continue;
                // Overflow: XOR the rest of the union directly. Recorded runs
                // below are disjoint from it; no restart or second comparison.
                full = true;
                RecordXor(offset + done, pixels[done..]);
            }
        }
        if (!full && count == 0) return default;

        var data = delta.AsSpan(0, full ? stride * height : budget - remaining);
        int pos = 0;
        foreach (var r in patches[..count])
        {
            if (!full)
            {
                BinaryPrimitives.WriteUInt16BigEndian(data[pos..], (ushort)r.X);
                BinaryPrimitives.WriteUInt16BigEndian(data[(pos + 2)..], (ushort)r.Y);
                BinaryPrimitives.WriteUInt16BigEndian(data[(pos + 4)..], (ushort)r.Width);
                BinaryPrimitives.WriteUInt16BigEndian(data[(pos + 6)..], (ushort)r.Height);
                pos += 8;
            }
            for (int y = r.Top; y < r.Bottom; y++)
            {
                int offset = y * stride + r.X * 4;
                var pixels = new ReadOnlySpan<byte>(source + (nint)y * pitch + r.X * 4, r.Width * 4);
                if (full) RecordXor(offset, pixels);
                else
                {
                    pixels.CopyTo(data[pos..]);
                    data.Slice(pos, pixels.Length).CopyTo(previous.AsSpan(offset));
                    pos += pixels.Length;
                }
            }
        }
        var result = Pack(full ? "SFBG"u8 : "SFBR"u8, mode, data);
        data.Clear(); // the next legacy XOR needs zeroes outside changed rows
        return result;
    }

    public unsafe ReadOnlyMemory<byte> Frame(WindowNv12 mode, byte* source, int pitch)
    {
        bool reset = width != mode.Width || height != mode.Height;
        var (top, bottom) = ChangedRows(mode, source, pitch, reset);
        if (top == bottom) return default;
        var data = Prepare(mode.Bytes, reset);
        // Convert directly from the tight rows we just saved rather than
        // reading the mapped GPU surface twice.
        fixed (byte* cached = bgra)
        fixed (byte* dest = data)
            mode.ConvertRows(mode.Resample ? source : cached, mode.Resample ? pitch : mode.Width * 4,
                dest, true, top, bottom);
        int offset = top * mode.Width, length = (bottom - top) * mode.Width;
        int chroma = mode.Width * mode.Height + offset / 2;
        var y = data.Slice(offset, length);
        var uv = data.Slice(chroma, length / 2);
        if (!reset)
        {
            XorAndRemember(previous.AsSpan(offset, length), y);
            XorAndRemember(previous.AsSpan(chroma, length / 2), uv);
            // Alpha-only changes and differences lost to rounding are idle.
            if (!y.ContainsAnyExcept((byte)0) && !uv.ContainsAnyExcept((byte)0)) return default;
        }
        var result = Pack("SFNB"u8, mode, data);
        if (!reset)
        {
            y.Clear();
            uv.Clear();
        }
        return result;
    }

    private ReadOnlyMemory<byte> Pack(ReadOnlySpan<byte> magic, WindowNv12 mode, ReadOnlySpan<byte> data)
    {
        if (!BrotliEncoder.TryCompress(data, packet.AsSpan(Header), out int size, quality: 1, window: 20)
            || size > data.Length + 65536)
            throw new InvalidDataException();
        width = mode.Width;
        height = mode.Height;
        magic.CopyTo(packet);
        BinaryPrimitives.WriteUInt16BigEndian(packet.AsSpan(4), (ushort)width);
        BinaryPrimitives.WriteUInt16BigEndian(packet.AsSpan(6), (ushort)height);
        BinaryPrimitives.WriteInt32BigEndian(packet.AsSpan(8), size);
        return packet.AsMemory(0, Header + size);
    }
}

// Top-down BGRA from a validated WGC surface. Both paths use BT.601 and a
// 2x2 chroma box filter; only the inbox H.264 MFT needs limited range.
internal readonly unsafe struct WindowNv12
{
    // App frames on the wire. The pixel budget is below the product of the
    // axes: wide or tall pictures may use an axis, but never both at once.
    internal const int MaxWidth = 5120, MaxHeight = 2304, MaxPixels = 4096 * 2304;
    // The inbox H.264 MFT keeps the narrower width; only raw streams go wider.
    internal const int H264MaxWidth = 4096;
    private readonly int sourceWidth, sourceHeight;
    public bool Resample { get; }
    public int Width { get; }
    public int Height { get; }
    public int Bytes => Width * Height * 3 / 2;

    // AVC allocates whole macroblocks, so the budget covers the 16-aligned
    // picture. Callers round the scaled axes down to even.
    internal static double LimitScale(int width, int height, int maxWidth = MaxWidth)
    {
        double scale = Math.Min(Math.Min(1, Math.Sqrt(MaxPixels / ((double)width * height))),
            Math.Min((double)maxWidth / width, (double)MaxHeight / height));
        while (true)
        {
            int w = (int)(width * scale) & ~1, h = (int)(height * scale) & ~1;
            if ((long)((w + 15) & ~15) * ((h + 15) & ~15) <= MaxPixels) return scale;
            // Drop below one macroblock boundary, on whichever axis shrinks least.
            scale = Math.Max(((w - 1) & ~15) / (double)width, ((h - 1) & ~15) / (double)height);
        }
    }

    public WindowNv12(int width, int height, int minimum = 2, int maxWidth = MaxWidth)
    {
        sourceWidth = width;
        sourceHeight = height;
        double scale = LimitScale(width, height, maxWidth);
        Width = Math.Max(minimum, (int)(width * scale) & ~1);
        Height = Math.Max(minimum, (int)(height * scale) & ~1);
        // Trim trailing odd pixels without blurring text. A window smaller
        // than the MFT minimum must be scaled, never read past its texture.
        Resample = scale < 1 || Width > width || Height > height;
    }

    public void Convert(byte* source, int pitch, byte* yPlane, bool fullRange) =>
        ConvertRows(source, pitch, yPlane, fullRange, 0, Height);

    public void ConvertRows(byte* source, int pitch, byte* yPlane, bool fullRange, int top, int bottom)
    {
        byte* uv = yPlane + Width * Height + top * Width / 2;
        yPlane += top * Width;
        int dx = Resample ? (sourceWidth << 16) / Width : 0;
        int dy = Resample ? (sourceHeight << 16) / Height : 0;
        for (int y = top, fy = top * dy; y < bottom; y += 2, fy += 2 * dy)
        {
            byte* row = Resample ? source : source + (nint)y * pitch;
            byte* next = row + pitch;
            for (int x = 0, fx = 0; x < Width; x += 2, fx += 2 * dx)
            {
                int r = 0, g = 0, b = 0;
                if (!Resample)
                {
                    int o = x * 4;
                    yPlane[x] = Pixel(row + o, fullRange, ref r, ref g, ref b);
                    yPlane[x + 1] = Pixel(row + o + 4, fullRange, ref r, ref g, ref b);
                    yPlane[Width + x] = Pixel(next + o, fullRange, ref r, ref g, ref b);
                    yPlane[Width + x + 1] = Pixel(next + o + 4, fullRange, ref r, ref g, ref b);
                }
                else
                {
                    yPlane[x] = SampleBilinear(source, pitch, fx, fy, fullRange, ref r, ref g, ref b);
                    yPlane[x + 1] = SampleBilinear(source, pitch, fx + dx, fy, fullRange, ref r, ref g, ref b);
                    yPlane[Width + x] = SampleBilinear(source, pitch, fx, fy + dy, fullRange, ref r, ref g, ref b);
                    yPlane[Width + x + 1] = SampleBilinear(source, pitch, fx + dx, fy + dy, fullRange, ref r, ref g, ref b);
                }
                if (fullRange)
                {
                    *uv++ = (byte)Math.Min(255, 128 + ((-11059 * r - 21709 * g + 32768 * b + 131072) >> 18));
                    *uv++ = (byte)Math.Min(255, 128 + ((32768 * r - 27439 * g - 5329 * b + 131072) >> 18));
                }
                else
                {
                    *uv++ = (byte)(128 + ((-38 * r - 74 * g + 112 * b + 512) >> 10));
                    *uv++ = (byte)(128 + ((112 * r - 94 * g - 18 * b + 512) >> 10));
                }
            }
            yPlane += 2 * Width;
        }
    }

    public void ScaleBgraRow(byte* source, int pitch, int y, Span<byte> row)
    {
        int dx = (sourceWidth << 16) / Width, fy = y * ((sourceHeight << 16) / Height);
        for (int x = 0; x < Width; x++)
        {
            var (red, green, blue) = SampleRgb(source, pitch, x * dx, fy);
            row[x * 4] = (byte)blue;
            row[x * 4 + 1] = (byte)green;
            row[x * 4 + 2] = (byte)red;
            row[x * 4 + 3] = 255;
        }
    }

    private (int Red, int Green, int Blue) SampleRgb(byte* source, int pitch, int fx, int fy)
    {
        int x0 = Math.Min(fx >> 16, sourceWidth - 1), y0 = Math.Min(fy >> 16, sourceHeight - 1);
        int x1 = Math.Min(x0 + 1, sourceWidth - 1), y1 = Math.Min(y0 + 1, sourceHeight - 1);
        int wx = (fx >> 8) & 255, wy = (fy >> 8) & 255;
        int iw00 = (256 - wx) * (256 - wy), iw10 = wx * (256 - wy), iw01 = (256 - wx) * wy, iw11 = wx * wy;
        byte* p00 = source + (nint)y0 * pitch + x0 * 4, p10 = source + (nint)y0 * pitch + x1 * 4;
        byte* p01 = source + (nint)y1 * pitch + x0 * 4, p11 = source + (nint)y1 * pitch + x1 * 4;
        int bl = (p00[0] * iw00 + p10[0] * iw10 + p01[0] * iw01 + p11[0] * iw11 + 32768) >> 16;
        int gr = (p00[1] * iw00 + p10[1] * iw10 + p01[1] * iw01 + p11[1] * iw11 + 32768) >> 16;
        int rd = (p00[2] * iw00 + p10[2] * iw10 + p01[2] * iw01 + p11[2] * iw11 + 32768) >> 16;
        return (rd, gr, bl);
    }

    private byte SampleBilinear(byte* source, int pitch, int fx, int fy, bool fullRange, ref int r, ref int g, ref int b)
    {
        var (rd, gr, bl) = SampleRgb(source, pitch, fx, fy);
        r += rd; g += gr; b += bl;
        return Luma(rd, gr, bl, fullRange);
    }

    private static byte Pixel(byte* p, bool fullRange, ref int r, ref int g, ref int b)
    {
        r += p[2]; g += p[1]; b += p[0];
        return Luma(p[2], p[1], p[0], fullRange);
    }

    private static byte Luma(int r, int g, int b, bool fullRange) => fullRange
        ? (byte)((19595 * r + 38470 * g + 7471 * b + 32768) >> 16)
        : (byte)(16 + ((66 * r + 129 * g + 25 * b + 128) >> 8));
}
