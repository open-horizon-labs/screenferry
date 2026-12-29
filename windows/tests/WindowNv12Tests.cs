using System;
using System.Buffers.Binary;
using System.IO.Compression;
using Screenferry;

internal static class WindowNv12Tests
{
    public static unsafe void Run(Action<bool, string> check)
    {
        var cadence = new WindowCadence();
        const long ms = TimeSpan.TicksPerMillisecond, start = 1000 * ms;
        check(cadence.Remaining(start, start + 144 * ms, true) == 0,
            "A blocked write added a second delay before taking the latest frame");
        long nextStart = start + 144 * ms;
        long wait = cadence.Remaining(nextStart, nextStart + 12 * ms, true);
        check(wait > 21 * ms && wait < 22 * ms,
            "Catch-up burst or conversion time added to the frame interval");
        long missed = nextStart + 12 * ms + wait;
        long retry = cadence.Remaining(missed, missed, false);
        long idle = cadence.Remaining(missed + start, missed + start, false);
        check(retry > 0 && retry < 10 * ms && idle > retry && idle < 17 * ms,
            "A duplicate update cost a full frame interval, spun, or kept fast polling while idle");

        foreach (var (w, h) in new[] { (5120, 1600), (5120, 1080), (4096, 2304) })
        {
            var native = new WindowNv12(w, h);
            check(native.Width == w && native.Height == h && !native.Resample,
                "A raw frame inside the budget was resampled");
        }
        var mft = new WindowNv12(5120, 1600, minimum: 64, maxWidth: WindowNv12.H264MaxWidth);
        check(mft.Width == 4096 && mft.Height == 1280, "H.264 exceeded its narrower width");
        static bool Fits(WindowNv12 frame) => frame.Width is >= 2 and <= 5120 && frame.Height is >= 2 and <= 2304
            && ((frame.Width | frame.Height) & 1) == 0
            && (long)((frame.Width + 15) / 16) * ((frame.Height + 15) / 16) <= 4096 * 2304 / 256;
        for (int w = 4090; w <= 5200; w++)
            for (int h = 1780; h <= 2310; h++)
                if (!Fits(new WindowNv12(w, h))) check(false, $"Capture {w}x{h} left the wire limit");
        foreach (var (w, h) in new[] { (16384, 1024), (1024, 16384), (16384, 2), (2, 16384), (4096, 4096) })
            check(Fits(new WindowNv12(w, h)), $"Capture {w}x{h} left the wire limit");

        // A 5x3 BGRA texture with one padding pixel per row. Neither the odd
        // edges nor the padding may be copied into the 4x2 result.
        uint* pixels = stackalloc uint[12];
        new Span<uint>(pixels, 12).Fill(0xff00ff00);
        pixels[0] = pixels[7] = 0xffffffff;
        pixels[1] = pixels[6] = 0xff000000;
        pixels[2] = pixels[3] = pixels[8] = pixels[9] = 0xffff0000;
        var encoder = new WindowDelta();
        byte[] Decode(ReadOnlyMemory<byte> packet, int width, int height, bool bgra = false)
        {
            var frame = packet.Span;
            check(frame[..4].SequenceEqual(bgra ? "SFBG"u8 : "SFNB"u8) && BinaryPrimitives.ReadUInt16BigEndian(frame[4..]) == width
                && BinaryPrimitives.ReadUInt16BigEndian(frame[6..]) == height
                && BinaryPrimitives.ReadInt32BigEndian(frame[8..]) == frame.Length - 12, "Invalid block header");
            byte[] data = new byte[bgra ? width * height * 4 : width * height * 3 / 2];
            check(BrotliDecoder.TryDecompress(frame[12..], data, out int size) && size == data.Length,
                "Wrong decoded picture size");
            return data;
        }
        var mode = new WindowNv12(5, 3);
        var text = new WindowDelta();
        uint* stripes = stackalloc uint[12];
        new Span<uint>(stripes, 12).Fill(0xff0000ff);
        stripes[1] = stripes[7] = 0xffff0000;
        ReadOnlySpan<byte> stripe = [255,0,0,255, 0,0,255,255, 255,0,0,255, 255,0,0,255];
        var original = Decode(text.BgraFrame(mode, (byte*)stripes, 24), 4, 2, true);
        check(original.AsSpan(0, 16).SequenceEqual(stripe) && original.AsSpan(16).SequenceEqual(stripe),
            "One-pixel red stroke bled into blue neighbours or picked up row padding");
        stripes[5] = stripes[10] = 0xffffffff;
        check(text.BgraFrame(mode, (byte*)stripes, 24).IsEmpty, "Padding or cropped pixels caused damage");
        foreach (int index in new[] { 1, 7, 1 })
        {
            stripes[index] ^= 0x0000ff00;
            var change = Decode(text.BgraFrame(mode, (byte*)stripes, 24), 4, 2, true);
            int green = index == 1 ? 5 : 21;
            check(change[green] == 255, "Lost one-pixel colour delta");
            change[green] = 0;
            check(!change.AsSpan().ContainsAnyExcept((byte)0), "Replayed stale row damage");
        }
        var smaller = Decode(text.BgraFrame(new WindowNv12(2, 2), (byte*)stripes, 24), 2, 2, true);
        check(smaller.AsSpan().SequenceEqual(new byte[] {255,0,0,255, 0,0,255,255, 255,0,0,255, 0,255,255,255}),
            "Resize did not restart with a full BGRA picture");
        var scaled = new WindowNv12(2, 2, minimum: 4);
        var expanded = Decode(text.BgraFrame(scaled, (byte*)stripes, 24), 4, 4, true);
        check(expanded.AsSpan(4, 4).SequenceEqual(new byte[] {128,0,128,255})
            && text.BgraFrame(scaled, (byte*)stripes, 24).IsEmpty, "Bilinear BGRA resize or idle detection failed");
        var first = Decode(encoder.Frame(mode, (byte*)pixels, 24), 4, 2);
        ReadOnlySpan<byte> expected = [255, 0, 76, 76, 0, 255, 76, 76, 128, 128, 85, 255];
        check(first.AsSpan().SequenceEqual(expected), "Wrong pitch, range, matrix or chroma order");
        pixels[4] = pixels[5] = pixels[10] = pixels[11] = 0xffffffff;
        check(encoder.Frame(mode, (byte*)pixels, 24).IsEmpty, "Odd edge or pitch padding produced a picture");
        pixels[0] = 0x00ffffff;
        check(encoder.Frame(mode, (byte*)pixels, 24).IsEmpty, "Invisible alpha change produced a picture");
        pixels[0] = 0xff000000;
        var delta = Decode(encoder.Frame(mode, (byte*)pixels, 24), 4, 2);
        check(delta[0] == 255 && !delta.AsSpan(1).ContainsAnyExcept((byte)0), "Wrong XOR after single-pixel edit");

        new Span<uint>(pixels, 4).Fill(0xff0000ff);
        var next = Decode(encoder.Frame(new WindowNv12(2, 2), (byte*)pixels, 8), 2, 2);
        ReadOnlySpan<byte> resized = [29, 29, 29, 29, 255, 107];
        check(next.AsSpan().SequenceEqual(resized), "Resize leaked stale pixels or lost the next record header");

        // Compare the wire predictor with a fresh full conversion. The odd
        // offsets and 34-byte chroma rows exercise SIMD tails as well as the
        // first and last row pairs. Never replay an old XOR on an idle row.
        const int side = 34, stride = 36;
        uint* surface = stackalloc uint[stride * side];
        new Span<uint>(surface, stride * side).Fill(0xff000000);
        var direct = new WindowNv12(side, side);
        var picture = Decode(encoder.Frame(direct, (byte*)surface, stride * 4), side, side);
        void Update(WindowNv12 geometry, uint* source, int pitch)
        {
            var xor = Decode(encoder.Frame(geometry, (byte*)source, pitch), side, side);
            for (int i = 0; i < picture.Length; i++) picture[i] ^= xor[i];
            byte* reference = stackalloc byte[geometry.Bytes];
            geometry.Convert((byte*)source, pitch, reference, fullRange: true);
            check(new ReadOnlySpan<byte>(reference, geometry.Bytes).SequenceEqual(picture),
                "Partial conversion diverged from a full NV12 frame");
            check(encoder.Frame(geometry, (byte*)source, pitch).IsEmpty, "Duplicate picture advanced the stream");
        }

        surface[(side - 1) * stride + side - 1] = 0xffff0000;
        Update(direct, surface, stride * 4);
        surface[0] = 0xff00ff00;
        Update(direct, surface, stride * 4);
        surface[9 * stride + 7] = 0xff404040;
        surface[22 * stride + 4] = 0xff004499;
        Update(direct, surface, stride * 4);
        // Same wire geometry, but no valid direct-row history after resampling.
        Update(new WindowNv12(2, 2, minimum: side), pixels, 8);
        Update(direct, surface, stride * 4);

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
