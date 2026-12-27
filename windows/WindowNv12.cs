using System;
using System.Buffers.Binary;
using System.IO;
using System.IO.Compression;
using System.Numerics;
using System.Runtime.InteropServices;

namespace Screenferry;

// A raw 1920x1200 frame is 3.5 MB over guest SSH. Encode an independent
// Brotli block of XOR changes; reset the predictor whenever geometry changes.
// The two buffers trade places so we never copy a full frame into history.
internal sealed class WindowDelta
{
    private byte[] current = [], previous = [], packet = [];
    private int width, height;

    public unsafe ReadOnlyMemory<byte> Frame(WindowNv12 mode, byte* source, int pitch)
    {
        const int header = 12;
        int bytes = mode.Bytes;
        if (current.Length < bytes)
        {
            current = GC.AllocateUninitializedArray<byte>(bytes);
            previous = GC.AllocateUninitializedArray<byte>(bytes);
            packet = GC.AllocateUninitializedArray<byte>(header + BrotliEncoder.GetMaxCompressedLength(bytes));
        }
        fixed (byte* dest = current) mode.Convert(source, pitch, dest, fullRange: true);
        ReadOnlySpan<byte> data = current.AsSpan(0, bytes);
        if (width == mode.Width && height == mode.Height)
        {
            var delta = previous.AsSpan(0, bytes);
            var dst = MemoryMarshal.Cast<byte, Vector<byte>>(delta);
            var src = MemoryMarshal.Cast<byte, Vector<byte>>(data);
            for (int i = 0; i < dst.Length; i++) dst[i] ^= src[i];
            for (int i = dst.Length * Vector<byte>.Count; i < bytes; i++) delta[i] ^= data[i];
            data = delta;
        }
        if (!BrotliEncoder.TryCompress(data, packet.AsSpan(header), out int size, quality: 1, window: 20))
            throw new InvalidDataException();
        (previous, current) = (current, previous);
        width = mode.Width;
        height = mode.Height;
        "SFNB"u8.CopyTo(packet);
        BinaryPrimitives.WriteUInt16BigEndian(packet.AsSpan(4), (ushort)width);
        BinaryPrimitives.WriteUInt16BigEndian(packet.AsSpan(6), (ushort)height);
        BinaryPrimitives.WriteInt32BigEndian(packet.AsSpan(8), size);
        return packet.AsMemory(0, header + size);
    }
}

// Top-down BGRA from a validated WGC surface. Both paths use BT.601 and a
// 2x2 chroma box filter; only the inbox H.264 MFT needs limited range.
internal readonly unsafe struct WindowNv12
{
    private const int MaxWidth = 4096, MaxHeight = 2304;
    private readonly int sourceWidth, sourceHeight;
    private readonly bool resample;
    public int Width { get; }
    public int Height { get; }
    public int Bytes => Width * Height * 3 / 2;

    public WindowNv12(int width, int height, int minimum = 2)
    {
        sourceWidth = width;
        sourceHeight = height;
        double scale = Math.Min(1, Math.Min((double)MaxWidth / width, (double)MaxHeight / height));
        Width = Math.Max(minimum, (int)(width * scale) & ~1);
        Height = Math.Max(minimum, (int)(height * scale) & ~1);
        // Trim trailing odd pixels without blurring text. A window smaller
        // than the MFT minimum must be scaled, never read past its texture.
        resample = scale < 1 || Width > width || Height > height;
    }

    public void Convert(byte* source, int pitch, byte* yPlane, bool fullRange)
    {
        byte* uv = yPlane + Width * Height;
        int dx = resample ? (sourceWidth << 16) / Width : 0;
        int dy = resample ? (sourceHeight << 16) / Height : 0;
        for (int y = 0, fy = 0; y < Height; y += 2, fy += 2 * dy)
        {
            byte* row = resample ? source : source + (nint)y * pitch;
            byte* next = row + pitch;
            for (int x = 0, fx = 0; x < Width; x += 2, fx += 2 * dx)
            {
                int r = 0, g = 0, b = 0;
                if (!resample)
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

    private byte SampleBilinear(byte* source, int pitch, int fx, int fy, bool fullRange, ref int r, ref int g, ref int b)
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
