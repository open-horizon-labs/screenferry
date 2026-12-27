using System;
using System.Buffers.Binary;
using System.IO.Compression;
using Screenferry;

internal static class WindowNv12Tests
{
    public static unsafe void Run(Action<bool, string> check)
    {
        // A 5x3 BGRA texture with one padding pixel per row. Neither the odd
        // edges nor the padding may be copied into the 4x2 result.
        uint* pixels = stackalloc uint[12];
        new Span<uint>(pixels, 12).Fill(0xff00ff00);
        pixels[0] = pixels[7] = 0xffffffff;
        pixels[1] = pixels[6] = 0xff000000;
        pixels[2] = pixels[3] = pixels[8] = pixels[9] = 0xffff0000;
        var encoder = new WindowDelta();
        byte[] Decode(ReadOnlyMemory<byte> packet, int width, int height)
        {
            var frame = packet.Span;
            check(frame[..4].SequenceEqual("SFNB"u8) && BinaryPrimitives.ReadUInt16BigEndian(frame[4..]) == width
                && BinaryPrimitives.ReadUInt16BigEndian(frame[6..]) == height
                && BinaryPrimitives.ReadInt32BigEndian(frame[8..]) == frame.Length - 12, "Invalid block header");
            byte[] data = new byte[width * height * 3 / 2];
            check(BrotliDecoder.TryDecompress(frame[12..], data, out int size) && size == data.Length,
                "Wrong decoded NV12 size");
            return data;
        }
        var mode = new WindowNv12(5, 3);
        var first = Decode(encoder.Frame(mode, (byte*)pixels, 24), 4, 2);
        ReadOnlySpan<byte> expected = [255, 0, 76, 76, 0, 255, 76, 76, 128, 128, 85, 255];
        check(first.AsSpan().SequenceEqual(expected), "Wrong pitch, range, matrix or chroma order");
        pixels[0] = 0xff000000;
        var delta = Decode(encoder.Frame(mode, (byte*)pixels, 24), 4, 2);
        check(delta[0] == 255 && !delta.AsSpan(1).ContainsAnyExcept((byte)0), "Wrong XOR after single-pixel edit");

        new Span<uint>(pixels, 4).Fill(0xff0000ff);
        var next = Decode(encoder.Frame(new WindowNv12(2, 2), (byte*)pixels, 8), 2, 2);
        ReadOnlySpan<byte> resized = [29, 29, 29, 29, 255, 107];
        check(next.AsSpan().SequenceEqual(resized), "Resize leaked stale pixels or lost the next record header");

        // Guard the tiny source with white so accidental 64x64 reads become
        // visible even without an access violation. MFT black is 16, not 0.
        byte* guarded = stackalloc byte[64 * 64 * 4];
        new Span<byte>(guarded, 64 * 64 * 4).Fill(255);
        new Span<byte>(guarded, 2 * 2 * 4).Clear();
        var legacy = new WindowNv12(2, 2, minimum: 64);
        byte* output = stackalloc byte[legacy.Bytes];
        legacy.Convert(guarded, 8, output, fullRange: false);
        check(legacy.Width == 64 && legacy.Height == 64 &&
            !new ReadOnlySpan<byte>(output, 64 * 64).ContainsAnyExcept((byte)16) &&
            !new ReadOnlySpan<byte>(output + 64 * 64, 64 * 32).ContainsAnyExcept((byte)128),
            "Tiny window read beyond the captured surface or changed legacy range");
    }
}
