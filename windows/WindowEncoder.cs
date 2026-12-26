using System;
using System.IO;
using System.Runtime.InteropServices;
using static Screenferry.VideoCom;

namespace Screenferry;

// Windows' synchronous inbox H.264 MFT. One transform per window (and per
// size), so a resize always starts a new SPS/PPS/IDR, never a dependent frame.
internal sealed unsafe class WindowEncoder : IDisposable
{
    private const int Fps = 30, NeedMoreInput = unchecked((int)0xc00d6d72);
    private const long Duration = 10_000_000 / Fps;
    private nint transform, outputSample, outputBuffer;
    private long time;
    private bool first = true;
    private readonly int sourceWidth, sourceHeight;
    public int Width { get; }
    public int Height { get; }

    public WindowEncoder(int width, int height)
    {
        sourceWidth = width;
        sourceHeight = height;
        double scale = Math.Min(1, Math.Min(1920.0 / width, 1080.0 / height));
        Width = Math.Max(64, (int)(width * scale) & ~1);
        Height = Math.Max(64, (int)(height * scale) & ~1);
        Check(MFStartup(0x20070, 0));
        try
        {
            Guid clsid = new("6ca50344-051a-4ded-9779-a43305165e35"), iid = new("bf94c121-5b05-4e6f-8000-ba598961414d");
            Check(CoCreateInstance(&clsid, 0, 1, &iid, out transform));
            nint attributes;
            Check(((delegate* unmanaged[Stdcall]<nint, nint*, int>)Method(transform, 8))(transform, &attributes));
            try { Set32(attributes, new("9c27891a-ed7a-40e1-88e8-b22727a024ee"), 1); } // MF_LOW_LATENCY
            finally { Release(ref attributes); }
            MediaType(output: true);
            MediaType(output: false);
            OutputInfo info;
            Check(((delegate* unmanaged[Stdcall]<nint, int, OutputInfo*, int>)Method(transform, 7))(transform, 0, &info));
            if (info.Size is <= 0 or > 8 * 1024 * 1024) throw new InvalidDataException();
            Sample(info.Size, out outputSample, out outputBuffer);
            Message(0x10000000); // MFT_MESSAGE_NOTIFY_BEGIN_STREAMING
            Message(0x10000003); // MFT_MESSAGE_NOTIFY_START_OF_STREAM
        }
        catch { Dispose(); throw; }
    }

    public void Dispose()
    {
        Release(ref outputSample);
        Release(ref outputBuffer);
        Release(ref transform);
        MFShutdown();
    }

    private void Message(uint code) =>
        Check(((delegate* unmanaged[Stdcall]<nint, uint, nint, int>)Method(transform, 23))(transform, code, 0));

    private static void Set32(nint obj, Guid key, int value) =>
        Check(((delegate* unmanaged[Stdcall]<nint, Guid*, int, int>)Method(obj, 21))(obj, &key, value));
    private static void SetPair(nint obj, Guid key, int hi, int lo) =>
        Check(((delegate* unmanaged[Stdcall]<nint, Guid*, long, int>)Method(obj, 22))(obj, &key, ((long)hi << 32) | (uint)lo));
    private static void SetGuid(nint obj, Guid key, Guid value) =>
        Check(((delegate* unmanaged[Stdcall]<nint, Guid*, Guid*, int>)Method(obj, 24))(obj, &key, &value));

    private void MediaType(bool output)
    {
        Check(MFCreateMediaType(out var type));
        try
        {
            SetGuid(type, new("48eba18e-f8c9-4687-bf11-0a74c9f96a8f"), new("73646976-0000-0010-8000-00aa00389b71")); // Video
            SetGuid(type, new("f7e34c9a-42e8-4714-b74b-cb29d72c35e5"), output
                ? new("34363248-0000-0010-8000-00aa00389b71") : new("3231564e-0000-0010-8000-00aa00389b71")); // H264 / NV12
            Set32(type, new("e2724bb8-e676-4806-b4b2-a8d6efb44ccd"), 2); // progressive
            SetPair(type, new("1652c33d-d6b2-4012-b834-72030849a37d"), Width, Height);
            SetPair(type, new("c459a2e8-3d2c-4e44-b132-fee5156c7bb0"), Fps, 1);
            SetPair(type, new("c6376a1e-8d0a-4027-be45-6d9a0ad39bb6"), 1, 1);
            if (output)
            {
                Set32(type, new("20332624-fb0d-4d9e-bd0d-cbf6786c102e"), Math.Max(512000, Width * Height * 4));
                Set32(type, new("ad76a80b-2d5c-4e0b-b375-64e520137036"), 66); // baseline
            }
            // IMFTransform.SetOutputType must precede SetInputType.
            Check(((delegate* unmanaged[Stdcall]<nint, int, nint, int, int>)Method(transform, output ? 16 : 15))(transform, 0, type, 0));
        }
        finally { Release(ref type); }
    }

    private static void Sample(int size, out nint sample, out nint buffer)
    {
        Check(MFCreateSample(out sample));
        buffer = 0;
        try
        {
            Check(MFCreateMemoryBuffer(size, out buffer));
            Check(((delegate* unmanaged[Stdcall]<nint, nint, int>)Method(sample, 42))(sample, buffer));
        }
        catch { Release(ref sample); Release(ref buffer); throw; }
    }

    private static byte* Lock(nint buffer, out int size)
    {
        byte* data;
        int length;
        Check(((delegate* unmanaged[Stdcall]<nint, byte**, int*, int*, int>)Method(buffer, 3))(buffer, &data, null, &length));
        size = length;
        return data;
    }
    private static void Unlock(nint buffer) => Check(((delegate* unmanaged[Stdcall]<nint, int>)Method(buffer, 4))(buffer));
    private static void Length(nint buffer, int size) => Check(((delegate* unmanaged[Stdcall]<nint, int, int>)Method(buffer, 6))(buffer, size));

    public void Encode(byte* pixels, int pitch, Action<ReadOnlySpan<byte>> emit)
    {
        int bytes = Width * Height * 3 / 2;
        Sample(bytes, out nint sample, out nint buffer);
        try
        {
            byte* dest = Lock(buffer, out _);
            try { ConvertNV12(pixels, pitch, dest); }
            finally { Unlock(buffer); }
            Length(buffer, bytes);
            Check(((delegate* unmanaged[Stdcall]<nint, long, int>)Method(sample, 36))(sample, time));
            Check(((delegate* unmanaged[Stdcall]<nint, long, int>)Method(sample, 38))(sample, Duration));
            time += Duration;
            Check(((delegate* unmanaged[Stdcall]<nint, int, nint, int, int>)Method(transform, 24))(transform, 0, sample, 0));
        }
        finally { Release(ref sample); Release(ref buffer); }

        while (true)
        {
            Length(outputBuffer, 0);
            Output result = new() { Sample = outputSample };
            int status;
            int hr = ((delegate* unmanaged[Stdcall]<nint, int, int, Output*, int*, int>)Method(transform, 25))(
                transform, 0, 1, &result, &status);
            Release(ref result.Events);
            if (hr == NeedMoreInput) break;
            Check(hr);
            byte* data = Lock(outputBuffer, out int size);
            try { emit(AnnexB(new Span<byte>(data, size))); }
            finally { Unlock(outputBuffer); }
        }
    }

    // Strip AUD/SEI/filler without copying the picture into another buffer.
    // The flat receiver expects either SPS/PPS/IDR or a non-IDR slice first.
    private ReadOnlySpan<byte> AnnexB(Span<byte> data)
    {
        int written = 0, previous = 0;
        ReadOnlySpan<byte> start = [0, 0, 1];
        for (int i = data.IndexOf(start); i >= 0; )
        {
            if (i + 3 >= data.Length) throw new InvalidDataException();
            int kind = data[i + 3] & 31;
            int next = data[(i + 3)..].IndexOf(start);
            int end = next < 0 ? data.Length : i + 3 + next;
            if (kind is 7 or 8 or 5 or 1)
            {
                if (kind switch
                    {
                        7 => previous != 0 || i + 4 >= end || data[i + 4] != 66,
                        8 => previous != 7,
                        5 => previous is not (8 or 5),
                        _ => first || previous is not (0 or 1)
                    }) throw new InvalidDataException();
                int begin = i == 1 && data[0] == 0 ? 0 : i;
                if (written != begin) data[begin..end].CopyTo(data[written..]);
                written += end - begin;
                previous = kind;
            }
            i = next < 0 ? -1 : end;
        }
        if (previous is not (5 or 1)) throw new InvalidDataException();
        first = false;
        return data[..written];
    }

    // Top-down BGRA to limited-range BT.601, 2x2 box-filtered chroma. Never
    // sample the undefined padding outside a WGC frame's ContentSize.
    private void ConvertNV12(byte* source, int pitch, byte* yPlane)
    {
        byte* uv = yPlane + Width * Height;
        int dx = (sourceWidth << 16) / Width;
        for (int y = 0; y < Height; y += 2)
        {
            byte* row = source + y * sourceHeight / Height * pitch;
            byte* next = source + (y + 1) * sourceHeight / Height * pitch;
            for (int x = 0, fx = 0; x < Width; x += 2, fx += 2 * dx)
            {
                int a = (fx >> 16) * 4, b = ((fx + dx) >> 16) * 4;
                int r = 0, g = 0, blue = 0;
                yPlane[x] = Luma(row + a, ref r, ref g, ref blue);
                yPlane[x + 1] = Luma(row + b, ref r, ref g, ref blue);
                yPlane[Width + x] = Luma(next + a, ref r, ref g, ref blue);
                yPlane[Width + x + 1] = Luma(next + b, ref r, ref g, ref blue);
                *uv++ = (byte)(128 + ((-38 * r - 74 * g + 112 * blue + 512) >> 10));
                *uv++ = (byte)(128 + ((112 * r - 94 * g - 18 * blue + 512) >> 10));
            }
            yPlane += 2 * Width;
        }
    }

    private static byte Luma(byte* p, ref int r, ref int g, ref int b)
    {
        r += p[2]; g += p[1]; b += p[0];
        return (byte)(16 + ((66 * p[2] + 129 * p[1] + 25 * p[0] + 128) >> 8));
    }

    private struct OutputInfo { public int Flags, Size, Alignment; }
    private struct Output { public int Stream; public nint Sample; public int Status; public nint Events; }
    [DllImport("ole32.dll")] private static extern int CoCreateInstance(Guid* clsid, nint outer, int context, Guid* iid, out nint instance);
    [DllImport("mfplat.dll")] private static extern int MFStartup(int version, int flags);
    [DllImport("mfplat.dll")] private static extern int MFShutdown();
    [DllImport("mfplat.dll")] private static extern int MFCreateMediaType(out nint type);
    [DllImport("mfplat.dll")] private static extern int MFCreateSample(out nint sample);
    [DllImport("mfplat.dll")] private static extern int MFCreateMemoryBuffer(int bytes, out nint buffer);
}
