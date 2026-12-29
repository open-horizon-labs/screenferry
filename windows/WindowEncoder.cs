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
    private readonly WindowNv12 video;
    public int Width => video.Width;
    public int Height => video.Height;

    public WindowEncoder(int width, int height)
    {
        video = new WindowNv12(width, height, minimum: 64, maxWidth: WindowNv12.H264MaxWidth);
        Check(MFStartup(0x20070, 0));
        try
        {
            Guid clsid = new("6ca50344-051a-4ded-9779-a43305165e35"), iid = new("bf94c121-5b05-4e6f-8000-ba598961414d");
            Check(CoCreateInstance(&clsid, 0, 1, &iid, out transform));
            nint attributes;
            Check(((delegate* unmanaged[Stdcall]<nint, nint*, int>)Method(transform, 8))(transform, &attributes));
            try { Set32(attributes, new("9c27891a-ed7a-40e1-88e8-b22727a024ee"), 1); } // MF_LOW_LATENCY
            finally { Release(ref attributes); }
            ConfigureQuality(100);
            int profile = SetOutputProfile();
            if (profile < 77) ConfigureQuality(profile);
            MediaType(output: false, profile: profile);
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

    private int SetOutputProfile()
    {
        foreach (int profile in new[] { 100, 77, 66 }) // High, Main, Baseline
        {
            if (TryMediaType(output: true, profile: profile) >= 0) return profile;
        }
        MediaType(output: true, profile: 66);
        return 66;
    }

    private int TryMediaType(bool output, int profile)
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
            // Windows' inbox H.264 MFT omits SPS VUI color flags, so receiver.cpp selects
            // limited-range BT.601 by default. Match limited-range BT.601 on both sides.
            Set32(type, new("3e23d450-2c75-4d25-a00e-b91670d12327"), 2); // MF_MT_YUV_MATRIX = BT601
            Set32(type, new("c21b8ee5-b956-4071-8daf-325edf5cab11"), 2); // MF_MT_VIDEO_NOMINAL_RANGE = 16_235
            if (output)
            {
                int avgBitrate = (int)Math.Clamp((long)Width * Height * 12, 4_000_000L, 40_000_000L);
                Set32(type, new("20332624-fb0d-4d9e-bd0d-cbf6786c102e"), avgBitrate);
                Set32(type, new("ad76a80b-2d5c-4e0b-b375-64e520137036"), profile);
            }
            // IMFTransform.SetOutputType must precede SetInputType.
            return ((delegate* unmanaged[Stdcall]<nint, int, nint, int, int>)Method(transform, output ? 16 : 15))(transform, 0, type, 0);
        }
        finally { Release(ref type); }
    }

    private void MediaType(bool output, int profile) => Check(TryMediaType(output, profile));

    private void ConfigureQuality(int profile)
    {
        Guid codecApiIid = new("901db4c7-31ce-41a2-85dc-8fa0bf41b8da");
        nint api = 0;
        if (((delegate* unmanaged[Stdcall]<nint, Guid*, nint*, int>)Method(transform, 0))(transform, &codecApiIid, &api) < 0 || api == 0)
            return;
        try
        {
            // Prefer Quality rate control (CRF-like, crisp static/scrolling text); fall back to PeakConstrainedVBR.
            Guid rateControl = new("1c0608e9-370c-4710-8a58-cb6181c42423");
            if (SetCodecU32(api, rateControl, 3) < 0)
                SetCodecU32(api, rateControl, 2);
            SetCodecU32(api, new("fcbf57a3-7ea5-4b0c-9644-69b40c39c391"), 90); // AVEncCommonQuality
            SetCodecU32(api, new("98332df8-03cd-476b-89fa-3f9e442dec9f"), 50); // AVEncCommonQualityVsSpeed
            SetCodecU32(api, new("9651eae4-39b9-4ebf-85ef-d7f444ec7465"),
                (uint)Math.Clamp((long)Width * Height * 20, 8_000_000L, 60_000_000L)); // AVEncCommonMaxBitRate
            SetCodecU32(api, new("95f31b26-95a4-41aa-9303-246a7fc6eef1"), 60); // AVEncMPVGOPSize
            if (profile >= 77)
                SetCodecBool(api, new("ee6cad62-d305-4248-a50e-e1b255f7caf8"), true); // AVEncH264CABACEnable
        }
        finally { Release(ref api); }
    }

    private static int SetCodecU32(nint api, Guid key, uint value)
    {
        var v = new Variant { Vt = 19, UInt = value }; // VT_UI4
        return ((delegate* unmanaged[Stdcall]<nint, Guid*, Variant*, int>)Method(api, 9))(api, &key, &v);
    }

    private static int SetCodecBool(nint api, Guid key, bool value)
    {
        var v = new Variant { Vt = 11, Bool = value ? (short)-1 : (short)0 }; // VT_BOOL
        return ((delegate* unmanaged[Stdcall]<nint, Guid*, Variant*, int>)Method(api, 9))(api, &key, &v);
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
        int bytes = video.Bytes;
        Sample(bytes, out nint sample, out nint buffer);
        try
        {
            byte* dest = Lock(buffer, out _);
            try { video.Convert(pixels, pitch, dest, fullRange: false); }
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
                        7 => previous != 0 || i + 4 >= end || data[i + 4] is not (66 or 77 or 100),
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

    [StructLayout(LayoutKind.Explicit, Size = 24)]
    private struct Variant
    {
        [FieldOffset(0)] public ushort Vt;
        [FieldOffset(8)] public uint UInt;
        [FieldOffset(8)] public short Bool;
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
