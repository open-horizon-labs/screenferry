using System;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.Drawing;
using System.IO.Compression;
using Screenferry;

internal static class WindowRegionsTests
{
    public static unsafe void Run(Action<bool, string> check)
    {
        const int width = 320, height = 64, stride = width + 6, pitch = stride * 4;
        uint* source = stackalloc uint[stride * (height + 1)];
        for (int i = 0; i < stride * (height + 1); i++) source[i] = 0xff443322u + (uint)i;
        var encoder = new WindowDelta();
        var mode = new WindowNv12(width + 1, height + 1);
        byte[] picture = [];
        int lastWidth = 0, lastHeight = 0;

        // Independent wire receiver. Compare every reconstructed row, not just
        // the patch, so stale XOR scratch and missing history updates surface.
        void Receive(ReadOnlySpan<Rectangle> hints, int patchLimit = 0, uint? scaledColor = null)
        {
            var packet = encoder.RegionFrame(mode, (byte*)source, pitch, hints).Span;
            int w = mode.Width, h = mode.Height;
            bool reset = w != lastWidth || h != lastHeight;
            check(packet.Length > 12 && packet[..4].SequenceEqual(patchLimit == 0 ? "SFBG"u8 : "SFBR"u8)
                && BinaryPrimitives.ReadUInt16BigEndian(packet[4..]) == w
                && BinaryPrimitives.ReadUInt16BigEndian(packet[6..]) == h
                && BinaryPrimitives.ReadInt32BigEndian(packet[8..]) == packet.Length - 12,
                "Wrong negotiated block type, dimensions or compressed size");
            byte[] data = new byte[w * h * 4];
            check(BrotliDecoder.TryDecompress(packet[12..], data, out int size) && size > 0,
                "Empty or oversized region payload");
            if (packet[..4].SequenceEqual("SFBG"u8))
            {
                check(size == data.Length, "Truncated full BGRA block");
                if (reset) picture = data;
                else for (int i = 0; i < size; i++) picture[i] ^= data[i];
            }
            else
            {
                check(!reset && size <= patchLimit, "Missing base or small edit grew into a large patch");
                var rects = new List<Rectangle>();
                var payload = data.AsSpan(0, size);
                while (!payload.IsEmpty)
                {
                    check(payload.Length >= 8 && rects.Count < 256, "Truncated or excessive rectangles");
                    var r = new Rectangle(BinaryPrimitives.ReadUInt16BigEndian(payload),
                        BinaryPrimitives.ReadUInt16BigEndian(payload[2..]),
                        BinaryPrimitives.ReadUInt16BigEndian(payload[4..]),
                        BinaryPrimitives.ReadUInt16BigEndian(payload[6..]));
                    check(r.Width > 0 && r.Height > 0 && r.Right <= w && r.Bottom <= h
                        && payload.Length >= 8 + r.Width * r.Height * 4, "Invalid rectangle extent");
                    foreach (var prior in rects) check(!r.IntersectsWith(prior), "Overlapping region payloads");
                    rects.Add(r);
                    payload = payload[8..];
                    for (int y = r.Y; y < r.Bottom; y++)
                    {
                        payload[..(r.Width * 4)].CopyTo(picture.AsSpan((y * w + r.X) * 4));
                        payload = payload[(r.Width * 4)..];
                    }
                }
            }
            lastWidth = w;
            lastHeight = h;
            for (int y = 0; y < h; y++)
            {
                var row = picture.AsSpan(y * w * 4, w * 4);
                if (scaledColor is uint color)
                {
                    for (int x = 0; x < w; x++)
                        check(BinaryPrimitives.ReadUInt32LittleEndian(row[(x * 4)..]) == color,
                            "Scaled fallback lost the predictor");
                }
                else check(row.SequenceEqual(new ReadOnlySpan<byte>(source + y * stride, w * 4)),
                    "Region stream diverged from the captured picture");
            }
            check(encoder.RegionFrame(mode, (byte*)source, pitch, []).IsEmpty,
                "Unchanged picture emitted a block or guest history diverged");
        }

        Receive([new Rectangle(5, 5, 1, 1)]); // a hint cannot replace the initial base
        source[width] ^= 255;
        source[stride - 1] ^= 255;
        source[height * stride] ^= 255;
        check(encoder.RegionFrame(mode, (byte*)source, pitch, []).IsEmpty,
            "Padding or cropped odd edges generated a patch");

        // A narrow L and a separate dot on the same scanline. Even a whole
        // surface hint (or no hint) must not transmit the gap between them.
        for (int pass = 0; pass < 2; pass++)
        {
            for (int y = 9; y <= 20; y++) source[y * stride + 7] ^= 0x00ffffff;
            for (int x = 8; x < 15; x++) source[20 * stride + x] ^= 0x00ffffff;
            source[20 * stride + 310] ^= 0x80000000;
            if (pass == 0) Receive([new Rectangle(0, 0, width, height)], patchLimit: 256);
            else Receive([], patchLimit: 256);
        }

        source[0] ^= 1;
        source[8] ^= 2;
        source[11] ^= 4;
        source[(height - 1) * stride + width - 1] ^= 8;
        Receive([new Rectangle(7, -2, 6, 5), new Rectangle(-12, -6, 22, 10),
            new Rectangle(width - 1, height - 1, int.MaxValue, 9), new Rectangle(-5, 0, 2, 1),
            new Rectangle(7, 0, 6, 1)], patchLimit: 64);

        // Overflow the record count midway through a row, then force a dense
        // redraw. Both must XOR against the last reconstructed picture.
        for (int y = 2; y <= 4; y++)
            for (int x = y % 2; x < width; x += 2) source[y * stride + x] ^= 0xff;
        Receive([new Rectangle(0, 2, width, 3), new Rectangle(40, 2, width, 3)]);
        for (int y = 0; y < height; y++) new Span<uint>(source + y * stride, width).Fill(0xff123456);
        Receive([]);
        source[15 * stride + 15] ^= 0xff00;
        Receive([new Rectangle(15, 15, 1, 1)], patchLimit: 12);

        mode = new WindowNv12(16, 16);
        Receive([new Rectangle(0, 0, 2, 2)]);
        source[1] ^= 0xff0000;
        Receive([], patchLimit: 12);
        mode = new WindowNv12(2, 2, minimum: 16);
        source[0] = source[1] = source[stride] = source[stride + 1] = 0xff765432;
        Receive([], scaledColor: 0xff765432);
        mode = new WindowNv12(16, 16);
        Receive([]);
    }
}
