using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using Rectangle = System.Drawing.Rectangle;
using static Screenferry.VideoCom;

namespace Screenferry;

// Windows.Graphics.Capture only. Each surface is pinned to one GraphicsCaptureItem;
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
    internal bool SoftwareRendering { get; private set; }

    private readonly nint popup;
    private readonly string? marker;
    private WindowCapture? toolbar;
    private long nextSearch;
    private System.Drawing.Rectangle overlay;
    private byte[] saved = [];
    private bool writable;
    private FrameArrival? arrival;
    internal AutoResetEvent Arrived { get; }
    // The staging texture and the encoded composite have different damage:
    // toolbar movement affects both its old and new position, never the clean base.
    private readonly Rectangle[] damage = new Rectangle[66];
    private int changed;
    private bool needFullCopy;

    public WindowCapture(WindowTarget target) : this(target, 0, null) { }

    private WindowCapture(WindowTarget target, nint popup, AutoResetEvent? wake)
    {
        this.target = target;
        this.popup = popup;
        Check(RoInitialize(1)); // RO_INIT_MULTITHREADED
        Arrived = wake ?? new AutoResetEvent(false);
        nint factory = 0;
        bool started = false;
        try
        {
            factory = Factory("GraphicsCaptureItem", new("3628e81b-3cac-4c60-b7f4-23ce0e0c3356"));
            Guid iid = new("79c3f95b-31f7-4ec2-a464-632ef5d30760");
            // IGraphicsCaptureItemInterop.CreateForWindow, not CreateForMonitor.
            target.Validate();
            if (popup != 0)
            {
                marker = "Screenferry.Bar." + Guid.NewGuid().ToString("N");
                if (!WindowTarget.SetProp(popup, marker, target.Handle) || !ToolbarPosition(out _, out _))
                    throw new UnauthorizedAccessException();
            }
            nint selected;
            Check(((delegate* unmanaged[Stdcall]<nint, nint, Guid*, nint*, int>)Method(factory, 3))(
                factory, popup != 0 ? popup : target.Handle, &iid, &selected));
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
            arrival = new FrameArrival(pool, Arrived);
            nint capture;
            Check(((delegate* unmanaged[Stdcall]<nint, nint, nint*, int>)Method(pool, 10))(pool, item, &capture));
            session = capture;
            options = Query(session, new("2c39ae40-7d2e-5044-804e-8b6799d4cf9e"));
            Check(((delegate* unmanaged[Stdcall]<nint, byte, int>)Method(options, 7))(options, 0)); // no desktop cursor
            // Keep the OS indicator. IncludeSecondaryWindows can also expose
            // unrelated same-process windows. Never enable it, even for VDI.
            target.Validate();
            if (popup != 0 && !ToolbarPosition(out _, out _)) throw new UnauthorizedAccessException();
            Check(((delegate* unmanaged[Stdcall]<nint, int>)Method(session, 6))(session)); // StartCapture
        }
        finally { Release(ref options); Release(ref factory); }
    }

    private bool ToolbarPosition(out System.Drawing.Rectangle frame, out System.Drawing.Rectangle bar) =>
        target.ToolbarBounds(popup, out frame, out bar) && WindowTarget.GetProp(popup, marker!) == target.Handle;

    private void CreateDevice()
    {
        // A VirtIO guest may expose only D3D11 WARP. It is still the same
        // window capture, with software staging instead of a hardware GPU.
        const int hardware = 1, warp = 5, bgraSupport = 32;
        if (D3D11CreateDevice(0, hardware, 0, bgraSupport, 0, 0, 7, out device, 0, out context) < 0)
            Check(D3D11CreateDevice(0, warp, 0, bgraSupport, 0, 0, 7, out device, 0, out context));
        nint dxgi = Query(device, new("54ec77fa-1377-44e6-8c32-88fd5f44c84c"));
        try
        {
            Check(CreateDirect3D11DeviceFromDXGIDevice(dxgi, out winrtDevice));
            // A display-only driver can satisfy D3D_DRIVER_TYPE_HARDWARE
            // with Microsoft Basic Render Driver. Check the actual adapter.
            if (popup == 0 && OperatingSystem.IsWindowsVersionAtLeast(10, 0, 22000))
                SoftwareRendering = UsesBasicRenderer(dxgi);
        }
        finally { Release(ref dxgi); }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct AdapterDesc
    {
        public fixed char Description[128];
        public uint Vendor, Device, Subsystem, Revision;
        public nuint VideoMemory, SystemMemory, SharedMemory;
        public long Luid;
    }

    private static bool UsesBasicRenderer(nint dxgi)
    {
        nint adapter;
        // IDXGIDevice.GetAdapter and IDXGIAdapter.GetDesc. This hint must
        // never prevent streaming when the descriptor is unavailable.
        if (((delegate* unmanaged[Stdcall]<nint, nint*, int>)Method(dxgi, 7))(dxgi, &adapter) < 0)
            return false;
        try
        {
            AdapterDesc desc;
            return ((delegate* unmanaged[Stdcall]<nint, AdapterDesc*, int>)Method(adapter, 8))(adapter, &desc) >= 0
                && desc.Vendor == 0x1414 && desc.Device == 0x008c;
        }
        finally { Release(ref adapter); }
    }

    private void StopSession()
    {
        arrival?.Dispose();
        arrival = null;
        Close(ref session);
        Close(ref pool);
        encoder?.Dispose();
        encoder = null;
        Release(ref staging);
    }

    public void Dispose()
    {
        toolbar?.Dispose();
        if (marker != null && WindowTarget.GetProp(popup, marker) == target.Handle)
            WindowTarget.RemoveProp(popup, marker);
        StopSession();
        Release(ref item);
        Release(ref winrtDevice);
        Release(ref context);
        Release(ref device);
        if (popup == 0) Arrived.Dispose();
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
        finally { Restore(mapped); }
    }

    public ReadOnlyMemory<byte> ReadDelta(bool bgra, WindowTiming? timing, bool regions)
    {
        var before = overlay;
        changed = 0;
        if (!Poll(timing, regions)) return default;
        delta ??= new WindowDelta();
        var video = new WindowNv12(size.Width, size.Height);
        var mapped = Map();
        try
        {
            if (regions)
            {
                if (changed >= 0)
                {
                    if (!before.IsEmpty && before != overlay) damage[changed++] = before;
                    if (!overlay.IsEmpty) damage[changed++] = overlay;
                }
                return delta.RegionFrame(video, mapped.Data, mapped.Pitch, damage.AsSpan(0, Math.Max(0, changed)));
            }
            return bgra
                ? delta.BgraFrame(video, mapped.Data, mapped.Pitch)
                : delta.Frame(video, mapped.Data, mapped.Pitch);
        }
        finally { Restore(mapped); }
    }

    private nint NextFrame()
    {
        nint frame;
        Check(((delegate* unmanaged[Stdcall]<nint, nint*, int>)Method(pool, 7))(pool, &frame)); // TryGetNextFrame
        return frame;
    }

    private bool Poll(WindowTiming? timing = null, bool regions = false)
    {
        if (target.Minimized) throw new UnauthorizedAccessException();
        // A toolbar move or dismissal can change the composite without
        // either pool returning a frame. Never reuse the previous stamp.
        timing?.Selected(timing.Stamp(), 0);
        bool fresh = PollSurface(timing, regions);
        if (staging == 0) return false;
        // A static VDI surface may never repaint when its toolbar appears,
        // animates or closes. Poll the small owned surface independently.
        try
        {
            if (toolbar == null && Environment.TickCount64 >= nextSearch)
            {
                nextSearch = Environment.TickCount64 + 250;
                nint hwnd = target.FindToolbar();
                if (hwnd != 0) toolbar = new WindowCapture(target, hwnd, Arrived);
            }
            if (toolbar != null)
            {
                if (!toolbar.ToolbarPosition(out var bounds, out var bar)) return DropToolbar() || fresh;
                bool updated = toolbar.PollSurface(fresh ? null : timing);
                var previous = overlay;
                overlay = default;
                if (writable && toolbar.staging != 0 && bounds.Width == size.Width && bounds.Height == size.Height &&
                    toolbar.size.Width == bar.Width && toolbar.size.Height == bar.Height)
                {
                    bar.Offset(-bounds.Left, -bounds.Top);
                    overlay = bar;
                }
                return fresh || updated || previous != overlay;
            }
        }
        catch (Exception e) when (e is COMException or UnauthorizedAccessException or InvalidDataException
            or ArgumentException or System.ComponentModel.Win32Exception)
        {
            nextSearch = Environment.TickCount64 + 2000;
            return DropToolbar() || fresh;
        }
        return fresh;
    }

    private bool DropToolbar()
    {
        bool visible = !overlay.IsEmpty;
        overlay = default;
        toolbar?.Dispose();
        toolbar = null;
        return visible;
    }

    private bool PollSurface(WindowTiming? timing, bool regions = false)
    {
        int pending = arrival!.Take();
        if (pending == 0) return false;
        nint frame = NextFrame();
        if (frame == 0) return false;
        long polled = timing?.Stamp() ?? 0;
        Size current;
        try
        {
            // After a slow write, drop old surfaces before encoding. Once
            // encoded, neither a delta nor an H.264 frame can be dropped.
            nint newer = NextFrame();
            if (newer != 0)
            {
                polled = timing?.Stamp() ?? 0;
                Close(ref frame);
                frame = newer;
            }
            Check(((delegate* unmanaged[Stdcall]<nint, Size*, int>)Method(frame, 8))(frame, &current));
            current.Validate();
            if (current.Equals(size))
            {
                // The report only describes this frame. Dropping even one
                // surface invalidates it; rebuild from the complete texture.
                changed = regions && pending == 1 && newer == 0 && staging != 0 && !needFullCopy
                    ? WindowDamage.Read(frame, size.Width, size.Height, damage.AsSpan(0, damage.Length - 2))
                    : -1;
                needFullCopy = !TryCopy(frame);
                if (needFullCopy)
                {
                    changed = 0;
                    return false;
                }
                if (polled != 0)
                {
                    // IDirect3D11CaptureFrame.SystemRelativeTime is QPC
                    // in 100 ns ticks. Only attribute main-window captures.
                    long ticks = 0;
                    if (popup == 0 && ((delegate* unmanaged[Stdcall]<nint, long*, int>)Method(frame, 7))(
                            frame, &ticks) < 0) ticks = 0;
                    long wgc = ticks / 10;
                    timing!.Selected(polled, wgc > 0 && wgc <= polled ? wgc : 0);
                }
                return true;
            }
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
        var main = MapSurface();
        if (overlay.IsEmpty) return main;
        try
        {
            var bar = toolbar!.MapSurface();
            try
            {
                int stride = overlay.Width * 4, bytes = stride * overlay.Height;
                if (saved.Length < bytes) saved = GC.AllocateUninitializedArray<byte>(bytes);
                for (int y = 0; y < overlay.Height; y++)
                {
                    var row = new Span<byte>(main.Data + (overlay.Top + y) * main.Pitch + overlay.Left * 4, stride);
                    row.CopyTo(saved.AsSpan(y * stride, stride));
                    var src = new ReadOnlySpan<byte>(bar.Data + y * bar.Pitch, stride);
                    // WGC delivers premultiplied BGRA, including transparent corners.
                    for (int i = 0; i < stride; i += 4)
                    {
                        int inverse = 255 - src[i + 3];
                        for (int c = i; c < i + 4; c++)
                            row[c] = (byte)Math.Min(255, src[c] + (row[c] * inverse + 127) / 255);
                    }
                }
            }
            finally { toolbar.Unmap(); }
            return main;
        }
        catch { Unmap(); throw; }
    }

    private void Restore(Mapping main)
    {
        // Only back up the covered strip. Keep the last clean main surface
        // available when a popup changes on an otherwise idle desktop.
        int stride = overlay.Width * 4;
        for (int y = 0; y < overlay.Height; y++)
            saved.AsSpan(y * stride, stride).CopyTo(
                new Span<byte>(main.Data + (overlay.Top + y) * main.Pitch + overlay.Left * 4, stride));
        Unmap();
    }

    private Mapping MapSurface()
    {
        Mapping mapped;
        Check(((delegate* unmanaged[Stdcall]<nint, nint, int, int, int, Mapping*, int>)Method(context, 14))(
            context, staging, 0, writable ? 3 : 1, 0, &mapped)); // READ_WRITE or READ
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
                // The same top-level HWND can switch to borderless after capture begins.
                writable = popup == 0 && string.Equals(target.Application, "horizon-client", StringComparison.OrdinalIgnoreCase);
                desc.Access = writable ? 0x30000 : 0x20000; // CPU read/write only for composition
                desc.Bind = desc.Misc = 0;
                nint copy;
                Check(((delegate* unmanaged[Stdcall]<nint, Texture*, nint, nint*, int>)Method(device, 5))(device, &desc, 0, &copy));
                staging = copy;
            }
            if (changed > 0)
            {
                foreach (var rect in damage.AsSpan(0, changed))
                {
                    Box box = new(rect.Left, rect.Top, 0, rect.Right, rect.Bottom, 1);
                    // ID3D11DeviceContext.CopySubresourceRegion
                    ((delegate* unmanaged[Stdcall]<nint, nint, int, int, int, int, nint, int, Box*, void>)
                        Method(context, 46))(context, staging, 0, rect.X, rect.Y, 0, texture, 0, &box);
                }
            }
            else ((delegate* unmanaged[Stdcall]<nint, nint, nint, void>)Method(context, 47))(context, staging, texture);
            return true;
        }
        finally { Release(ref texture); Release(ref access); Release(ref surface); }
    }

    [StructLayout(LayoutKind.Sequential)]
    private readonly record struct Box(int Left, int Top, int Front, int Right, int Bottom, int Back);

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
