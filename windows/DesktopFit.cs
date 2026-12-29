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
            var actual = Resize(target, operation == Maximize, (uint)process.SessionId, pipe.SafePipeHandle, started,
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
            if (order == 0) order = a.Area.CompareTo(b.Area);
            return order == 0 ? a.Width.CompareTo(b.Width) : order;
        });
        return sorted;
    }

    private static int Covered(Size mode, Size target) =>
        Math.Min(mode.Width, target.Width) * Math.Min(mode.Height, target.Height);

    // Favor aspect match but discount apparent matches that have very few usable pixels.
    private static double FitScore(Size mode, Size target)
    {
        long wide = (long)mode.Width * target.Height, tall = (long)mode.Height * target.Width;
        return Covered(mode, target) * ((double)Math.Min(wide, tall) / Math.Max(wide, tall));
    }

    private static Size Resize(Size target, bool maximize, uint session, SafePipeHandle pipe, long started,
        Action requireInteractive)
    {
        void CheckSession()
        {
            requireInteractive();
            if (session != WTSGetActiveConsoleSessionId())
                throw new UnauthorizedAccessException();
            if (Environment.TickCount64 - started >= RequestTimeout ||
                !PeekNamedPipe(pipe, IntPtr.Zero, 0, IntPtr.Zero, out var pending, IntPtr.Zero) || pending != 0)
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

    private static Device Primary(bool maximize)
    {
        // Include cloned physical targets: a single logical desktop can drive several heads.
        if (!maximize && !SingleActivePath())
            throw new InvalidOperationException("Cannot identify a single active display.");
        for (int i = 0; ; i++)
        {
            var device = new Device { Bytes = Marshal.SizeOf<Device>() };
            if (!EnumDisplayDevicesW(null, i, ref device, 0))
                throw new InvalidOperationException("Cannot identify the primary display.");
            if ((device.State & 5) == 5) return device; // Attached to desktop and primary.
        }
    }

    private static unsafe bool SingleActivePath()
    {
        const uint onlyActivePaths = 2;
        if (GetDisplayConfigBufferSizes(onlyActivePaths, out uint paths, out uint modes) != 0 || paths == 0 || modes == 0)
            return false;
        // The buffer-size API returns upper bounds, not the actual count.
        fixed (DisplayPath* pathData = new DisplayPath[paths])
        fixed (DisplayConfigMode* modeData = new DisplayConfigMode[modes])
            return QueryDisplayConfig(onlyActivePaths, ref paths, pathData, ref modes, modeData, IntPtr.Zero) == 0 && paths == 1;
    }

    // Opaque here: QueryDisplayConfig fills these Win32 records; we only need the counts.
    [StructLayout(LayoutKind.Explicit, Size = 72)] private struct DisplayPath { }
    [StructLayout(LayoutKind.Explicit, Size = 64)] private struct DisplayConfigMode { }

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
    [DllImport("user32.dll", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern bool EnumDisplayDevicesW(string? device, int index, ref Device info, int flags);
    [DllImport("user32.dll", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern bool EnumDisplaySettingsW(string device, int index, ref DisplayMode mode);
    [DllImport("user32.dll", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern int ChangeDisplaySettingsExW(string device, ref DisplayMode mode, IntPtr hwnd, int flags, IntPtr param);
}
