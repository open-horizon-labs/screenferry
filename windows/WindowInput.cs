using System;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;

namespace Screenferry;

// Target-verified foreground SendInput so modern apps (Chromium/Edge, WorkSpaces,
// Horizon, Electron, WinUI3) receive real keyboard modifiers, clicks, drags, wheel,
// and non-client interactions. Foreground and hit tests must resolve to the
// selected window, not another session in the same process.
internal sealed class WindowInput(WindowTarget target, int mask) : IDisposable
{
    private const uint InputMouse = 0, InputKeyboard = 1;
    private const uint KeyExtended = 0x0001, KeyUp = 0x0002, KeyScancode = 0x0008;
    private const uint MouseMove = 0x0001, MouseLeftDown = 0x0002, MouseLeftUp = 0x0004;
    private const uint MouseRightDown = 0x0008, MouseRightUp = 0x0010;
    private const uint MouseWheel = 0x0800, MouseHWheel = 0x1000, MouseVirtualDesk = 0x4000, MouseAbsolute = 0x8000;
    private const int SmXVirtualScreen = 76, SmYVirtualScreen = 77, SmCxVirtualScreen = 78, SmCyVirtualScreen = 79;
    private static readonly int InputSize = Marshal.SizeOf<Input>();

    // Windows has one foreground input queue for these streams. Serialize the
    // whole switch / verify / inject operation, not video or transport reads.
    private static readonly Lock Seat = new();
    private static WindowInput? active;
    private readonly Dictionary<int, int> held = new();
    private int buttons;
    private Microsoft.Win32.SafeHandles.SafeProcessHandle? renderer;
    private int rendererPid;

    public void Consume(ReadOnlySpan<byte> record)
    {
        if (record.Length != 7) throw new InvalidDataException();
        int action = record[0], x = BinaryPrimitives.ReadUInt16BigEndian(record[1..]),
            y = BinaryPrimitives.ReadUInt16BigEndian(record[3..]),
            steps = BinaryPrimitives.ReadInt16BigEndian(record[5..]);
        using var seat = Seat.EnterScope();
        switch (action)
        {
            case 4:
                if (x != 0 || y != 0 || steps != 0) throw new InvalidDataException();
                Release();
                break;
            case 17 or 18:
                if ((mask & 1) != 0 && y == 0 && steps == 0) Keyboard(x, action == 17);
                break;
            case 0 or 1 or 2 or 8 or 9 or 3 or 10:
                if ((mask & 2) != 0 && (steps == 0 || action is 3 or 10)) Pointer(action, x, y, steps);
                break;
            default: throw new InvalidDataException();
        }
    }

    private void Release()
    {
        if (active != this) return;
        active = null;
        foreach (int scan in held.Values) SendKey(scan, false);
        held.Clear();
        if ((buttons & 1) != 0) { buttons &= ~1; SendMouse(MouseLeftUp, 0, 0, 0); }
        if ((buttons & 2) != 0) { buttons &= ~2; SendMouse(MouseRightUp, 0, 0, 0); }
    }

    public void Dispose()
    {
        try { lock (Seat) Release(); }
        finally { renderer?.Dispose(); }
    }

    private bool OwnsWindow(nint hwnd)
    {
        const int root = 2, rootOwner = 3;
        if (hwnd == 0 || GetWindowThreadProcessId(hwnd, out int pid) == 0) return false;
        nint top = Desktop.GetAncestor(hwnd, root);
        if (pid == target.Pid)
            return WindowPolicy.OwnsWindow(target.Handle, target.Pid, top, Desktop.GetAncestor(hwnd, rootOwner), pid, false);
        if (top != target.Handle || hwnd == top) return false;
        const uint waitTimeout = 258; // An unsignaled process handle is still alive.
        if (renderer == null || rendererPid != pid || WaitForSingleObject(renderer, 0) != waitTimeout)
        {
            renderer?.Dispose();
            renderer = target.OpenRenderer(pid);
            rendererPid = pid;
            if (renderer == null || WaitForSingleObject(renderer, 0) != waitTimeout) return false;
        }
        return GetWindowThreadProcessId(hwnd, out var current) != 0 && current == pid
            && WindowPolicy.OwnsWindow(target.Handle, target.Pid, Desktop.GetAncestor(hwnd, root), 0, pid, true);
    }

    private bool EnsureForeground()
    {
        if (active != this)
        {
            // A late focus-loss packet from the old viewer must not release
            // a modifier or button already pressed by the new viewer.
            active?.Release();
            active = this;
        }
        if (!target.Activate()) return false;
        nint fg = GetForegroundWindow();
        if (OwnsWindow(fg)) return true;
        if (SetForegroundWindow(target.Handle) && OwnsWindow(GetForegroundWindow())) return true;
        // The reader runs on a pool thread. AttachThreadInput requires a
        // message queue on both threads, even if this thread owns no windows.
        PeekMessageW(out _, 0, 0, 0, 0);
        uint me = GetCurrentThreadId();
        uint fgThread = fg != 0 ? GetWindowThreadProcessId(fg, out _) : 0;
        bool attached = fgThread != 0 && fgThread != me && AttachThreadInput(me, fgThread, true);
        try
        {
            BringWindowToTop(target.Handle);
            SetForegroundWindow(target.Handle);
        }
        finally
        {
            if (attached) AttachThreadInput(me, fgThread, false);
        }
        for (int i = 0; i < 10; i++)
        {
            if (OwnsWindow(GetForegroundWindow())) return true;
            Thread.Sleep(5);
        }
        return OwnsWindow(GetForegroundWindow());
    }

    private void Keyboard(int code, bool down)
    {
        if (!down)
        {
            if (held.Remove(code, out int released)) SendKey(released, false);
            return;
        }
        // Linux evdev follows scan set 1 through F12; navigation and right
        // modifiers have explicit E0 prefixes. Unknown/system keys stay local.
        int scan = code switch
        {
            >= 1 and <= 83 or 86 or 87 or 88 => code,
            96 => 0x11c, 97 => 0x11d, 98 => 0x135, 100 => 0x138,
            102 => 0x147, 103 => 0x148, 104 => 0x149, 105 => 0x14b, 106 => 0x14d,
            107 => 0x14f, 108 => 0x150, 109 => 0x151, 110 => 0x152, 111 => 0x153,
            125 => 0x15b, 126 => 0x15c, 127 => 0x15d,
            _ => 0
        };
        if (scan == 0) return;
        if (!EnsureForeground()) return;
        // Foreground ownership can change before the app has assigned focus
        // to its input control, especially during a virtual desktop switch.
        // Never send through a transition to a different foreground window.
        var gui = new GuiThreadInfo { Size = Marshal.SizeOf<GuiThreadInfo>() };
        long until = Environment.TickCount64 + 250;
        while (true)
        {
            if (!OwnsWindow(GetForegroundWindow())) return;
            if (GetGUIThreadInfo(0, ref gui) && OwnsWindow(gui.Active) && OwnsWindow(gui.Focus)) break;
            if (Environment.TickCount64 >= until) return;
            Thread.Sleep(5);
        }
        if (target.Validate().Inactive || !OwnsWindow(GetForegroundWindow())) return;
        if (SendKey(scan, true)) held[code] = scan;
    }

    private void Pointer(int action, int x, int y, int steps)
    {
        // Extended frame bounds and virtual screen metrics must both be physical pixels.
        nint previous = SetThreadDpiAwarenessContext(-4); // PER_MONITOR_AWARE_V2
        if (previous == 0) throw new InvalidOperationException();
        try { RoutePointer(action, x, y, steps); }
        finally { SetThreadDpiAwarenessContext(previous); }
    }

    private void RoutePointer(int action, int x, int y, int steps)
    {
        if (action is 2 or 9)
        {
            int bit = action == 2 ? 1 : 2;
            if (!WindowPolicy.AllowPointer(action, buttons, false, false)) return;
            buttons &= ~bit;
            // Release at the current cursor, never warp onto another desktop.
            SendMouse(action == 2 ? MouseLeftUp : MouseRightUp, 0, 0, 0);
            return;
        }
        if (WindowPolicy.TakesPointerFocus(action, steps))
        {
            if (!EnsureForeground()) return;
        }
        else if (action != 0 || !OwnsWindow(GetForegroundWindow())) return;
        if (target.Validate().Inactive) return;
        if (DwmGetWindowAttribute(target.Handle, 9, out var rect, Marshal.SizeOf<Rect>()) != 0
            || rect.Right <= rect.Left || rect.Bottom <= rect.Top) return;
        var (px, py) = WindowPolicy.TargetPoint(rect.Left, rect.Top, rect.Right, rect.Bottom, x, y);
        bool fgOwned = OwnsWindow(GetForegroundWindow());
        bool pointOwned = OwnsWindow(WindowFromPoint(new Point { X = px, Y = py }));
        if (!WindowPolicy.AllowPointer(action, buttons, fgOwned, pointOwned)) return;

        int vx = GetSystemMetrics(SmXVirtualScreen), vy = GetSystemMetrics(SmYVirtualScreen);
        int vw = GetSystemMetrics(SmCxVirtualScreen), vh = GetSystemMetrics(SmCyVirtualScreen);
        if (vw <= 0 || vh <= 0) return;
        int nx = WindowPolicy.NormalizeDesktop(px, vx, vw);
        int ny = WindowPolicy.NormalizeDesktop(py, vy, vh);

        uint flags = MouseMove | MouseVirtualDesk | MouseAbsolute;
        uint data = 0;
        switch (action)
        {
            case 0: break;
            case 1:
                if ((buttons & 1) != 0) return;
                buttons |= 1;
                flags |= MouseLeftDown;
                break;
            case 8:
                if ((buttons & 2) != 0) return;
                buttons |= 2;
                flags |= MouseRightDown;
                break;
            case 3 or 10:
                int delta = Math.Clamp(steps, -16, 16) * (action == 3 ? -120 : 120);
                if (delta == 0) return;
                flags |= action == 3 ? MouseWheel : MouseHWheel;
                data = unchecked((uint)delta);
                break;
            default: return;
        }
        SendMouse(flags, nx, ny, data);
    }

    private static bool SendKey(int scan, bool down)
    {
        uint flags = KeyScancode | (scan > 0xff ? KeyExtended : 0u) | (down ? 0u : KeyUp);
        var input = new Input
        {
            Type = InputKeyboard,
            Data = new InputUnion { Keyboard = new KeybdInput { Scan = (ushort)(scan & 0xff), Flags = flags } },
        };
        return SendInput(1, ref input, InputSize) == 1;
    }

    private static void SendMouse(uint flags, int dx, int dy, uint data)
    {
        var input = new Input
        {
            Type = InputMouse,
            Data = new InputUnion { Mouse = new MouseInput { Dx = dx, Dy = dy, MouseData = data, Flags = flags } },
        };
        SendInput(1, ref input, InputSize);
    }

    internal static void SendAddressed(nint hwnd, int message, int value, int detail)
    {
        const int flags = 2 | 32; // SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT
        if (SendMessageTimeout(hwnd, message, value, detail, flags, 150, out _) == 0)
            throw new IOException("Selected control unavailable");
    }

    [StructLayout(LayoutKind.Sequential)] internal struct Point
    {
        public int X, Y;
        public readonly int Pack() => X is >= short.MinValue and <= short.MaxValue && Y is >= short.MinValue and <= short.MaxValue
            ? (X & 65535) | Y << 16 : throw new InvalidDataException();
    }
    [StructLayout(LayoutKind.Sequential)] internal struct Rect { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)] private struct Input { public uint Type; public InputUnion Data; }
    [StructLayout(LayoutKind.Explicit)] private struct InputUnion
    {
        [FieldOffset(0)] public MouseInput Mouse;
        [FieldOffset(0)] public KeybdInput Keyboard;
    }
    [StructLayout(LayoutKind.Sequential)] private struct MouseInput
    {
        public int Dx, Dy;
        public uint MouseData, Flags, Time;
        public nuint ExtraInfo;
    }
    [StructLayout(LayoutKind.Sequential)] private struct KeybdInput
    {
        public ushort Vk, Scan;
        public uint Flags, Time;
        public nuint ExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)] private struct GuiThreadInfo
    {
        public int Size, Flags;
        public nint Active, Focus, Capture, Menu, Move, Caret;
        public Rect CaretRect;
    }
    [StructLayout(LayoutKind.Sequential)] private struct Message
    {
        public nint Window;
        public uint Id;
        public nuint WParam;
        public nint LParam;
        public uint Time;
        public Point Position;
        public uint Private;
    }
    [DllImport("user32.dll")] private static extern bool PeekMessageW(out Message message, nint hwnd, uint min, uint max, uint remove);
    [DllImport("user32.dll")] private static extern bool GetGUIThreadInfo(uint thread, ref GuiThreadInfo info);
    [DllImport("kernel32.dll")] private static extern uint WaitForSingleObject(Microsoft.Win32.SafeHandles.SafeProcessHandle handle, uint milliseconds);
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] internal static extern uint GetWindowThreadProcessId(nint hwnd, out int pid);
    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(nint hwnd);
    [DllImport("user32.dll")] private static extern bool BringWindowToTop(nint hwnd);
    [DllImport("user32.dll")] private static extern bool AttachThreadInput(uint attach, uint attachTo, bool enable);
    [DllImport("user32.dll")] private static extern nint WindowFromPoint(Point point);
    [DllImport("user32.dll")] private static extern int GetSystemMetrics(int index);
    [DllImport("user32.dll")] private static extern uint SendInput(uint count, ref Input input, int size);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern nint SendMessageTimeout(nint hwnd, int msg, nint wParam, nint lParam, int flags, int timeout, out nint result);
    [DllImport("user32.dll")] internal static extern nint SetThreadDpiAwarenessContext(nint awareness);
    [DllImport("user32.dll")] internal static extern bool ScreenToClient(nint hwnd, ref Point point);
    [DllImport("user32.dll")] internal static extern bool GetClientRect(nint hwnd, out Rect rect);
    [DllImport("dwmapi.dll")] private static extern int DwmGetWindowAttribute(nint hwnd, int attribute, out Rect rect, int size);
}
