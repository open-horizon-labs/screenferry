using System;
using System.IO;
using System.Runtime.InteropServices;
using static Screenferry.VideoCom;

namespace Screenferry;

// Windows.Graphics.Capture only. The session is pinned to one GraphicsCaptureItem;
// never switch to screenshots, duplication, or a cropped desktop on failure.
internal sealed unsafe class WindowCapture : IDisposable
{
    private const int Bgra8 = 87, Buffers = 2;
    private readonly WindowTarget target;
    private nint device, context, winrtDevice, item, pool, session, staging;
    private Size size;
    private WindowEncoder? encoder;
    private WindowDelta? delta;
    public int Width => encoder!.Width;
    public int Height => encoder!.Height;

    public WindowCapture(WindowTarget target)
    {
        this.target = target;
        Check(RoInitialize(1)); // RO_INIT_MULTITHREADED
        nint factory = 0;
        bool started = false;
        try
        {
            factory = Factory("GraphicsCaptureItem", new("3628e81b-3cac-4c60-b7f4-23ce0e0c3356"));
            Guid iid = new("79c3f95b-31f7-4ec2-a464-632ef5d30760");
            // IGraphicsCaptureItemInterop.CreateForWindow, not CreateForMonitor.
            target.Validate();
            nint selected;
            Check(((delegate* unmanaged[Stdcall]<nint, nint, Guid*, nint*, int>)Method(factory, 3))(factory, target.Handle, &iid, &selected));
            item = selected;
            Release(ref factory);
            Size initial;
            Check(((delegate* unmanaged[Stdcall]<nint, Size*, int>)Method(item, 7))(item, &initial));
            size = initial.Validate();

            CreateDevice();
            StartSession();
            started = true;
        }
        finally
        {
            Release(ref factory);
            if (!started) Dispose();
        }
    }

    private void StartSession()
    {
        nint factory = 0, options = 0;
        try
        {
            factory = Factory("Direct3D11CaptureFramePool", new("589b103f-6bbc-5df5-a991-02e28b3b66d5"));
            nint frames;
            Check(((delegate* unmanaged[Stdcall]<nint, nint, int, int, Size, nint*, int>)Method(factory, 6))(
                factory, winrtDevice, Bgra8, Buffers, size, &frames)); // CreateFreeThreaded
            pool = frames;
            nint capture;
            Check(((delegate* unmanaged[Stdcall]<nint, nint, nint*, int>)Method(pool, 10))(pool, item, &capture));
            session = capture;
            options = Query(session, new("2c39ae40-7d2e-5044-804e-8b6799d4cf9e"));
            Check(((delegate* unmanaged[Stdcall]<nint, byte, int>)Method(options, 7))(options, 0)); // no desktop cursor
            // Keep the OS capture indicator and default exclusion of secondary windows.
            target.Validate();
            Check(((delegate* unmanaged[Stdcall]<nint, int>)Method(session, 6))(session)); // StartCapture
        }
        finally { Release(ref options); Release(ref factory); }
    }

    private void CreateDevice()
    {
        // A VirtIO guest may expose only D3D11 WARP. It is still the same
        // window capture, with software staging instead of a hardware GPU.
        const int hardware = 1, warp = 5, bgraSupport = 32;
        if (D3D11CreateDevice(0, hardware, 0, bgraSupport, 0, 0, 7, out device, 0, out context) < 0)
            Check(D3D11CreateDevice(0, warp, 0, bgraSupport, 0, 0, 7, out device, 0, out context));
        nint dxgi = Query(device, new("54ec77fa-1377-44e6-8c32-88fd5f44c84c"));
        try { Check(CreateDirect3D11DeviceFromDXGIDevice(dxgi, out winrtDevice)); }
        finally { Release(ref dxgi); }
    }

    private void StopSession()
    {
        Close(ref session);
        Close(ref pool);
        encoder?.Dispose();
        encoder = null;
        Release(ref staging);
    }

    public void Dispose()
    {
        StopSession();
        Release(ref item);
        Release(ref winrtDevice);
        Release(ref context);
        Release(ref device);
        RoUninitialize();
    }

    private static nint Factory(string name, Guid iid)
    {
        string full = "Windows.Graphics.Capture." + name;
        Check(WindowsCreateString(full, full.Length, out var type));
        try
        {
            Check(RoGetActivationFactory(type, &iid, out var factory));
            return factory;
        }
        finally { WindowsDeleteString(type); }
    }

    public void Encode(Action<ReadOnlySpan<byte>> emit)
    {
        if (!Poll()) return;
        encoder ??= new WindowEncoder(size.Width, size.Height);
        var mapped = Map();
        try { encoder.Encode(mapped.Data, mapped.Pitch, emit); }
        finally { Unmap(); }
    }

    public ReadOnlyMemory<byte> ReadDelta(bool bgra)
    {
        if (!Poll()) return default;
        delta ??= new WindowDelta();
        var video = new WindowNv12(size.Width, size.Height);
        var mapped = Map();
        try
        {
            return bgra
                ? delta.BgraFrame(video, mapped.Data, mapped.Pitch)
                : delta.Frame(video, mapped.Data, mapped.Pitch);
        }
        finally { Unmap(); }
    }

    private nint NextFrame()
    {
        nint frame;
        Check(((delegate* unmanaged[Stdcall]<nint, nint*, int>)Method(pool, 7))(pool, &frame)); // TryGetNextFrame
        return frame;
    }

    private bool Poll()
    {
        if (target.Minimized) throw new UnauthorizedAccessException();
        nint frame = NextFrame();
        if (frame == 0) return false;
        Size current;
        try
        {
            // After a slow write, drop old surfaces before encoding. Once
            // encoded, neither a delta nor an H.264 frame can be dropped.
            nint newer = NextFrame();
            if (newer != 0)
            {
                Close(ref frame);
                frame = newer;
            }
            Check(((delegate* unmanaged[Stdcall]<nint, Size*, int>)Method(frame, 8))(frame, &current));
            current.Validate();
            if (current.Equals(size)) return TryCopy(frame);
        }
        finally { Close(ref frame); }
        // Recreate can leave WARP with only a clipped, old-size surface
        // until the app repaints. Request a fresh first frame from the
        // same capture item, even when the resized window is now static.
        StopSession();
        size = current;
        StartSession();
        return false;
    }

    private Mapping Map()
    {
        Mapping mapped;
        Check(((delegate* unmanaged[Stdcall]<nint, nint, int, int, int, Mapping*, int>)Method(context, 14))(
            context, staging, 0, 1, 0, &mapped)); // D3D11_MAP_READ
        if (mapped.Data == null || mapped.Pitch < size.Width * 4)
        {
            Unmap();
            throw new InvalidDataException();
        }
        return mapped;
    }

    private void Unmap() =>
        ((delegate* unmanaged[Stdcall]<nint, nint, int, void>)Method(context, 15))(context, staging, 0);

    private bool TryCopy(nint frame)
    {
        nint surface = 0, access = 0, texture = 0;
        try
        {
            Check(((delegate* unmanaged[Stdcall]<nint, nint*, int>)Method(frame, 6))(frame, &surface));
            access = Query(surface, new("a9b3d012-3df2-4ee3-b8d1-8695f457d3c1")); // IDirect3DDxgiInterfaceAccess
            Guid iid = new("6f15aaf2-d208-4e89-9ab4-489535d34f9c"); // ID3D11Texture2D
            Check(((delegate* unmanaged[Stdcall]<nint, Guid*, nint*, int>)Method(access, 3))(access, &iid, &texture));
            Texture desc;
            ((delegate* unmanaged[Stdcall]<nint, Texture*, void>)Method(texture, 10))(texture, &desc);
            if (desc.Format != Bgra8 || desc.Count != 1) throw new InvalidDataException();
            // Never map a stale texture or advance the predictor with it.
            if (desc.Width != size.Width || desc.Height != size.Height) return false;
            if (staging == 0)
            {
                desc.Usage = 3; // D3D11_USAGE_STAGING
                desc.Access = 0x20000; // D3D11_CPU_ACCESS_READ
                desc.Bind = desc.Misc = 0;
                nint copy;
                Check(((delegate* unmanaged[Stdcall]<nint, Texture*, nint, nint*, int>)Method(device, 5))(device, &desc, 0, &copy));
                staging = copy;
            }
            ((delegate* unmanaged[Stdcall]<nint, nint, nint, void>)Method(context, 47))(context, staging, texture);
            return true;
        }
        finally { Release(ref texture); Release(ref access); Release(ref surface); }
    }

    private readonly record struct Size(int Width, int Height)
    {
        public Size Validate() => Width is >= 2 and <= 16384 && Height is >= 2 and <= 16384 && (long)Width * Height <= 16 * 1024 * 1024
            ? this : throw new InvalidDataException();
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct Mapping { public byte* Data; public int Pitch, DepthPitch; }
    [StructLayout(LayoutKind.Sequential)]
    private struct Texture { public int Width, Height, Mips, ArraySize, Format, Count, Quality, Usage, Bind, Access, Misc; }
    [DllImport("combase.dll")] private static extern int RoInitialize(int type);
    [DllImport("combase.dll")] private static extern void RoUninitialize();
    [DllImport("combase.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int WindowsCreateString(string text, int length, out nint result);
    [DllImport("combase.dll")] private static extern int WindowsDeleteString(nint value);
    [DllImport("combase.dll")] private static extern int RoGetActivationFactory(nint name, Guid* iid, out nint factory);
    [DllImport("d3d11.dll")] private static extern int CreateDirect3D11DeviceFromDXGIDevice(nint dxgi, out nint result);
    [DllImport("d3d11.dll")] private static extern int D3D11CreateDevice(nint adapter, int driverType, nint software,
        int flags, nint levels, int count, int sdk, out nint device, nint level, out nint context);
}
