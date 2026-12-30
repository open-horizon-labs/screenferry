using System;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Threading;
using Microsoft.Win32.SafeHandles;

namespace Screenferry;

internal static class DesktopFit
{
    internal const byte Mode = 0xf0;
    private const byte Fit = 1, Maximize = 2;
    private const int RequestTimeout = 4000;

    internal readonly record struct Size(int Width, int Height)
    {
        internal bool ValidTarget => Width is > 0 and <= ushort.MaxValue && Height is > 0 and <= ushort.MaxValue;
        internal bool InBudget => Width is >= 2 and <= 5120 && Height is >= 2 and <= 2304 &&
            ((Width | Height) & 1) == 0 && ((Width + 15) & ~15) * ((Height + 15) & ~15) <= 4096 * 2304;
        internal bool Covers(Size other) => Width >= other.Width && Height >= other.Height;
        internal int Area => Width * Height;
    }

    internal static bool TryCommand(string[] args, out byte operation, out Size target)
    {
        operation = 0;
        target = default;
        if (args is not ["--fit-desktop" or "--maximize-workspace", var width, var height] ||
            !ushort.TryParse(width, NumberStyles.None, CultureInfo.InvariantCulture, out var w) ||
            !ushort.TryParse(height, NumberStyles.None, CultureInfo.InvariantCulture, out var h))
            return false;
        target = new(w, h);
        operation = args[0] == "--fit-desktop" ? Fit : Maximize;
        return target.ValidTarget;
    }

    internal static int Relay(NamedPipeClientStream pipe, byte operation, Size target)
    {
        Span<byte> request = stackalloc byte[6] { Mode, operation, 0, 0, 0, 0 };
        Encode(request[2..], target);
        pipe.Write(request);
        using var timeout = new CancellationTokenSource(RequestTimeout * 2);
        var response = new byte[5];
        pipe.ReadExactlyAsync(response.AsMemory(0, 1), timeout.Token).AsTask().GetAwaiter().GetResult();
        if (response[0] != Mode)
        {
            Console.Error.WriteLine("The desktop broker refused the display request.");
            return 1;
        }
        pipe.ReadExactlyAsync(response.AsMemory(1), timeout.Token).AsTask().GetAwaiter().GetResult();
        Size actual = Decode(response.AsSpan(1));
        if (!actual.ValidTarget || (operation == Fit && !actual.InBudget))
            return 1;
        Console.Write(FormattableString.Invariant($"DESKTOP {actual.Width} {actual.Height}\n"));
        return 0;
    }

    internal static void Serve(NamedPipeServerStream pipe, Action requireInteractive)
    {
        long started = Environment.TickCount64;
        using var timeout = new CancellationTokenSource(RequestTimeout);
        var request = new byte[5];
        pipe.ReadExactlyAsync(request, timeout.Token).AsTask().GetAwaiter().GetResult();
        Size target = Decode(request.AsSpan(1));
        byte operation = request[0];
        if (!target.ValidTarget || operation is not (Fit or Maximize))
        {
            pipe.WriteByte(0);
            return;
        }
        // Reject concurrent resizes instead of queuing a request for a later desktop.
        if (!Monitor.TryEnter(ResizeLock))
        {
            pipe.WriteByte(0);
            return;
        }
        try
        {
            using var process = Process.GetCurrentProcess();
            var actual = Resize(target, operation == Maximize, (uint)process.SessionId, started,
                () => !PeekNamedPipe(pipe.SafePipeHandle, IntPtr.Zero, 0, IntPtr.Zero, out var pending, IntPtr.Zero) || pending != 0,
                requireInteractive);
            Span<byte> response = stackalloc byte[5];
            response[0] = Mode;
            Encode(response[1..], actual);
            pipe.Write(response);
        }
        catch (Exception e) when (e is InvalidOperationException or UnauthorizedAccessException or OperationCanceledException)
        {
            pipe.WriteByte(0);
        }
        finally { Monitor.Exit(ResizeLock); }
    }

    private static readonly object ResizeLock = new();

    internal static bool TryExpandForFit(int width, int height, CancellationToken stop, Action requireInteractive)
    {
        var target = new Size(Math.Clamp(width, 2, 5120), Math.Clamp(height, 2, 2304));
        if (!target.ValidTarget || !Monitor.TryEnter(ResizeLock)) return false;
        try
        {
            long started = Environment.TickCount64;
            using var process = Process.GetCurrentProcess();
            Resize(target, maximize: true, (uint)process.SessionId, started,
                () => stop.IsCancellationRequested, requireInteractive);
            return true;
        }
        catch (Exception e) when (e is InvalidOperationException or UnauthorizedAccessException or OperationCanceledException)
        {
            return false;
        }
        finally { Monitor.Exit(ResizeLock); }
    }

    private static Size Decode(ReadOnlySpan<byte> data) =>
        new(BinaryPrimitives.ReadUInt16BigEndian(data), BinaryPrimitives.ReadUInt16BigEndian(data[2..]));

    private static void Encode(Span<byte> data, Size size)
    {
        BinaryPrimitives.WriteUInt16BigEndian(data, (ushort)size.Width);
        BinaryPrimitives.WriteUInt16BigEndian(data[2..], (ushort)size.Height);
    }

    internal static List<Size> Candidates(Size target, Size current, IEnumerable<Size> modes, bool maximize)
    {
        if (maximize && (!current.InBudget || current.Covers(target)))
            return new() { current };
        var choices = new HashSet<Size>();
        if (current.InBudget) choices.Add(current);
        foreach (Size mode in modes)
            if (mode.InBudget && (!maximize || mode.Covers(current))) choices.Add(mode);
        var sorted = new List<Size>(choices);
        sorted.Sort((a, b) =>
        {
            if (!maximize && (a == target || b == target)) return (b == target).CompareTo(a == target);
            int order = maximize ? Covered(b, target).CompareTo(Covered(a, target)) :
                FitScore(b, target).CompareTo(FitScore(a, target));
            if (!maximize && order == 0) order = Covered(b, target).CompareTo(Covered(a, target));
            if (order == 0) order = a.Area.CompareTo(b.Area);
            return order == 0 ? a.Width.CompareTo(b.Width) : order;
        });
        return sorted;
    }

    private static int Covered(Size mode, Size target) =>
        Math.Min(mode.Width, target.Width) * Math.Min(mode.Height, target.Height);

    // Prefer filling the viewer once a mode covers at least half its pixels.
    // Below that, discount small modes even if their aspect is a perfect match.
    private static double FitScore(Size mode, Size target)
    {
        long wide = (long)mode.Width * target.Height, tall = (long)mode.Height * target.Width;
        long readable = (long)target.Width * target.Height / 2;
        return Math.Min(Covered(mode, target), readable) * ((double)Math.Min(wide, tall) / Math.Max(wide, tall));
    }

    private static Size Resize(Size target, bool maximize, uint session, long started, Func<bool> cancelled,
        Action requireInteractive)
    {
        void CheckSession()
        {
            requireInteractive();
            if (session != WTSGetActiveConsoleSessionId())
                throw new UnauthorizedAccessException();
            if (Environment.TickCount64 - started >= RequestTimeout || cancelled())
                throw new OperationCanceledException();
        }

        CheckSession();
        IntPtr focus = GetForegroundWindow();
        Device display = Primary(maximize);
        DisplayMode current = Current(display);

        DisplayMode CheckDisplay()
        {
            CheckSession();
            Device primary = Primary(maximize);
            if (display.Name != primary.Name || display.Id != primary.Id || display.Key != primary.Key)
                throw new InvalidOperationException("The primary display changed.");
            return Current(primary);
        }

        void CheckUnchanged()
        {
            DisplayMode before = CheckDisplay();
            if (before.Size != current.Size || before.Orientation != current.Orientation ||
                before.FixedOutput != current.FixedOutput || before.Frequency != current.Frequency ||
                before.Bits != current.Bits || before.Flags != current.Flags || before.X != current.X || before.Y != current.Y ||
                GetForegroundWindow() != focus)
                throw new InvalidOperationException("The desktop changed during the display request.");
        }

        if (maximize && (!current.Size.InBudget || current.Size.Covers(target)))
        {
            CheckUnchanged();
            return current.Size;
        }

        var modes = new List<Size>();
        for (int i = 0; Read(display, i, out var offered); i++)
        {
            if (Environment.TickCount64 - started >= RequestTimeout) throw new OperationCanceledException();
            modes.Add(offered.Size);
        }
        if (!maximize && target != current.Size && !modes.Contains(target)
            && CanHint(display.Id, target) && ApplyHint(display.Name, target, CheckUnchanged))
        {
            if (CheckDisplay().Size != target)
                throw new InvalidOperationException("Windows did not apply the requested display size.");
            return target;
        }
        foreach (Size size in Candidates(target, current.Size, modes, maximize))
        {
            CheckUnchanged();
            if (size == current.Size) return size;
            var request = current;
            request.Width = size.Width;
            request.Height = size.Height;
            request.DriverExtra = 0; // This buffer has no driver-private trailing data.
            request.Fields = 0x180000; // DM_PELSWIDTH | DM_PELSHEIGHT; leave other settings alone.
            var probe = request;
            if (ChangeDisplaySettingsExW(display.Name, ref probe, IntPtr.Zero, 2, IntPtr.Zero) != 0) continue; // CDS_TEST
            CheckUnchanged();
            // Runtime only: no registry persistence, global changes or updates to other heads.
            if (ChangeDisplaySettingsExW(display.Name, ref request, IntPtr.Zero, 0, IntPtr.Zero) != 0)
                throw new InvalidOperationException("Windows refused the tested display mode.");
            Size actual = CheckDisplay().Size;
            if (actual != size)
                throw new InvalidOperationException("Windows did not apply the tested display mode.");
            return actual;
        }
        throw new InvalidOperationException("No usable display mode.");
    }

    internal static bool CanHint(string id, Size size) =>
        id.StartsWith(@"PCI\VEN_1AF4&DEV_1050&", StringComparison.OrdinalIgnoreCase)
        && size.InBudget && size.Width >= 640 && size.Height >= 480;

    // The QEMU console's SetUIInfo advertises a transient mode to viogpudo.
    // Read only VIOGPU_GET_CUSTOM_RESOLUTION: the driver's SET escape persists
    // a registry setting. Never ask for a mode other than the exact hint.
    // https://github.com/virtio-win/kvm-guest-drivers-windows/blob/a4d7a45f/viogpu/shared/viogpum.h#L32-L54
    private static unsafe bool ApplyHint(string displayName, Size size, Action checkUnchanged)
    {
        const uint active = 2;
        if (GetDisplayConfigBufferSizes(active, out uint paths, out uint modes) != 0 || paths == 0 || modes == 0)
            return false;
        fixed (DisplayPath* path = new DisplayPath[paths])
        fixed (DisplayConfigMode* config = new DisplayConfigMode[modes])
        {
            if (QueryDisplayConfig(active, ref paths, path, ref modes, config, 0) != 0 || paths == 0)
                return false;
            int match = FindUniquePath(path, paths, displayName);
            if (match < 0 || path[match].SourceIndex >= modes) return false;
            DisplayPath* target = path + match;
            DisplayConfigMode* source = config + target->SourceIndex;
            if (source->Type != 1 || source->Adapter != target->Adapter || source->Id != target->SourceId)
                return false;
            checkUnchanged();
            var adapter = new Adapter { Luid = target->Adapter };
            if (D3DKMTOpenAdapterFromLuid(ref adapter) != 0) return false;
            try
            {
                long until = Environment.TickCount64 + 750;
                while (true)
                {
                    var mode = new CustomMode { Operation = 1, Length = 4 };
                    var query = new Escape { Adapter = adapter.Handle, Data = &mode, Bytes = sizeof(CustomMode) };
                    if (D3DKMTEscape(ref query) != 0) return false;
                    if (mode.Width == size.Width && mode.Height == size.Height) break;
                    if (Environment.TickCount64 >= until) return false;
                    Thread.Sleep(25);
                    checkUnchanged();
                }
            }
            finally { D3DKMTCloseAdapter(ref adapter.Handle); }

            source->Width = size.Width;
            source->Height = size.Height;
            target->TargetIndex = uint.MaxValue; // let Windows select the corresponding timing
            const uint supplied = 0x20, validate = 0x40, apply = 0x80, allowChanges = 0x400;
            checkUnchanged();
            if (SetDisplayConfig(paths, path, modes, config, supplied | validate | allowChanges) != 0)
                return false;
            checkUnchanged();
            // Do not use SDC_SAVE_TO_DATABASE. Re-read the active mode above.
            return SetDisplayConfig(paths, path, modes, config, supplied | apply | allowChanges) == 0;
        }
    }

    private static Device Primary(bool maximize)
    {
        for (int i = 0; ; i++)
        {
            var device = new Device { Bytes = Marshal.SizeOf<Device>() };
            if (!EnumDisplayDevicesW(null, i, ref device, 0))
                throw new InvalidOperationException("Cannot identify the primary display.");
            if ((device.State & 5) != 5) continue; // Attached to desktop and primary.
            // Refuse cloned primary targets on Fit: a single logical desktop can drive several heads.
            if (!maximize && !UniqueActivePath(device.Name))
                throw new InvalidOperationException("Cannot identify a unique active primary display.");
            return device;
        }
    }

    private static unsafe int FindUniquePath(DisplayPath* pathData, uint paths, string displayName)
    {
        int found = -1;
        for (int i = 0; i < (int)paths; i++)
        {
            var info = new SourceDeviceName
            {
                Type = 1, // DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME
                Size = Marshal.SizeOf<SourceDeviceName>(),
                Adapter = pathData[i].Adapter,
                Id = pathData[i].SourceId,
            };
            if (DisplayConfigGetDeviceInfo(ref info) != 0) continue;
            if (!string.Equals(info.ViewGdiDeviceName, displayName, StringComparison.OrdinalIgnoreCase)) continue;
            if (found >= 0) return -1;
            found = i;
        }
        return found;
    }

    private static unsafe bool UniqueActivePath(string displayName)
    {
        const uint onlyActivePaths = 2;
        if (GetDisplayConfigBufferSizes(onlyActivePaths, out uint paths, out uint modes) != 0 || paths == 0 || modes == 0)
            return false;
        // The buffer-size API returns upper bounds, not the actual count.
        fixed (DisplayPath* pathData = new DisplayPath[paths])
        fixed (DisplayConfigMode* modeData = new DisplayConfigMode[modes])
            return QueryDisplayConfig(onlyActivePaths, ref paths, pathData, ref modes, modeData, IntPtr.Zero) == 0
                && FindUniquePath(pathData, paths, displayName) >= 0;
    }

    [StructLayout(LayoutKind.Sequential, Pack = 4, CharSet = CharSet.Unicode)]
    private struct SourceDeviceName
    {
        public int Type;
        public int Size;
        public long Adapter;
        public uint Id;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string ViewGdiDeviceName;
    }

    // Non-virtual DISPLAYCONFIG_PATH_INFO and DISPLAYCONFIG_MODE_INFO. Preserve
    // the active path's other fields, including pixel format and position.
    [StructLayout(LayoutKind.Explicit, Size = 72)] private struct DisplayPath
    {
        [FieldOffset(0)] public long Adapter;
        [FieldOffset(8)] public uint SourceId;
        [FieldOffset(12)] public uint SourceIndex;
        [FieldOffset(32)] public uint TargetIndex;
    }

    [StructLayout(LayoutKind.Explicit, Size = 64)] private struct DisplayConfigMode
    {
        [FieldOffset(0)] public int Type;
        [FieldOffset(4)] public uint Id;
        [FieldOffset(8)] public long Adapter;
        [FieldOffset(16)] public int Width;
        [FieldOffset(20)] public int Height;
    }

    [StructLayout(LayoutKind.Sequential)] private struct Adapter { public long Luid; public uint Handle; }
    [StructLayout(LayoutKind.Sequential)] private struct CustomMode { public ushort Operation, Length, Width, Height; }
    [StructLayout(LayoutKind.Sequential)] private unsafe struct Escape
    {
        public uint Adapter, Device, Type, Flags;
        public CustomMode* Data;
        public int Bytes;
        public uint Context;
    }

    private static bool Read(Device device, int index, out DisplayMode mode)
    {
        mode = new DisplayMode { Bytes = (ushort)Marshal.SizeOf<DisplayMode>() };
        return EnumDisplaySettingsW(device.Name, index, ref mode);
    }

    private static DisplayMode Current(Device device) => Read(device, -1, out var mode) && mode.Size.ValidTarget ? mode :
        throw new InvalidOperationException("Cannot read the current display mode.");

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct Device
    {
        public int Bytes;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string Name;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Description;
        public int State;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Id;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Key;
    }

    // Display arm of the DEVMODEW union; dimensions are physical pixels.
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct DisplayMode
    {
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string DeviceName;
        public ushort SpecVersion, DriverVersion, Bytes, DriverExtra;
        public int Fields, X, Y, Orientation, FixedOutput;
        public short Color, Duplex, YResolution, TTOption, Collate;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string FormName;
        public ushort LogPixels;
        public int Bits, Width, Height, Flags, Frequency;
        public int ICMMethod, ICMIntent, MediaType, DitherType, Reserved1, Reserved2, PanningWidth, PanningHeight;
        public Size Size => new(Width, Height);
    }

    [DllImport("kernel32.dll")] private static extern uint WTSGetActiveConsoleSessionId();
    [DllImport("kernel32.dll")] private static extern bool PeekNamedPipe(SafePipeHandle pipe, IntPtr buffer,
        uint size, IntPtr read, out uint available, IntPtr left);
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern int GetDisplayConfigBufferSizes(uint flags, out uint paths, out uint modes);
    [DllImport("user32.dll")] private static extern unsafe int QueryDisplayConfig(uint flags, ref uint paths,
        DisplayPath* pathData, ref uint modes, DisplayConfigMode* modeData, IntPtr topology);
    [DllImport("user32.dll")] private static extern unsafe int SetDisplayConfig(uint paths, DisplayPath* pathData,
        uint modes, DisplayConfigMode* modeData, uint flags);
    [DllImport("user32.dll")] private static extern int DisplayConfigGetDeviceInfo(ref SourceDeviceName request);
    [DllImport("gdi32.dll")] private static extern int D3DKMTOpenAdapterFromLuid(ref Adapter adapter);
    [DllImport("gdi32.dll")] private static extern int D3DKMTCloseAdapter(ref uint handle);
    [DllImport("gdi32.dll")] private static extern int D3DKMTEscape(ref Escape query);
    [DllImport("user32.dll", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern bool EnumDisplayDevicesW(string? device, int index, ref Device info, int flags);
    [DllImport("user32.dll", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern bool EnumDisplaySettingsW(string device, int index, ref DisplayMode mode);
    [DllImport("user32.dll", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern int ChangeDisplaySettingsExW(string device, ref DisplayMode mode, IntPtr hwnd, int flags, IntPtr param);
}
