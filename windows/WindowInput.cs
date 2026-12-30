using System;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using Microsoft.Win32.SafeHandles;

namespace Screenferry;

// Target-verified foreground SendInput so modern apps (Chromium/Edge, WorkSpaces,
// Horizon, Electron, WinUI3) receive real keyboard modifiers, clicks, drags, wheel,
// and non-client interactions. Foreground and hit tests must resolve to the
// selected window, not another session in the same process.
internal sealed class WindowInput(WindowTarget target, int mask) : IDisposable, IInputSeat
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
    private readonly InputRoute route = new();
    private readonly SafeProcessHandle process = target.Process;
    private bool explicitControl;
    private SafeProcessHandle? renderer;
    private int rendererPid;
    private bool captured, activating;
    internal CancellationToken Cancellation { private get; set; }
    internal WindowTiming? Timing { private get; set; }
    internal bool WakeCompositor { private get; set; }
    private KeyboardCadence keyboardCadence;

    public WindowInputBatch Batch(AutoResetEvent wake) => new(Consume, mask, wake);

    // Only button downs use the result: true means SendInput accepted the event.
    private bool Consume(ReadOnlySpan<byte> record)
    {
        if (record.Length != 7) throw new InvalidDataException();
        long arrival = Timing != null && record[0] == 17 && (mask & 1) != 0 ? Timing.Stamp() : 0;
        int action = record[0], x = BinaryPrimitives.ReadUInt16BigEndian(record[1..]),
            y = BinaryPrimitives.ReadUInt16BigEndian(record[3..]),
            steps = BinaryPrimitives.ReadInt16BigEndian(record[5..]);
        if (action == 5)
        {
            if (WindowPolicy.ClaimRequest(mask, x, y, steps))
            {
                lock (Seat)
                {
                    Cancellation.ThrowIfCancellationRequested();
                    // A handoff can beat the former owner's release on
                    // its separate pipe. Release old modifiers here too.
                    explicitControl = true;
                    active?.Release();
                    // Record the grant even if Windows isn't ready to activate
                    // yet. A fresh click or key may retry foreground validation;
                    // without an owner both paths reject it before that check.
                    active = this;
                    route.Reset();
                    route.Prepare(this, deliberate: true, keyboard: (mask & 1) != 0);
                }
            }
            else if (WindowFit.Decode(mask, x, y, steps) is { } request) Fit(request);
            return false;
        }
        using var seat = Seat.EnterScope();
        Cancellation.ThrowIfCancellationRequested();
        switch (action)
        {
            case 4:
                if (x != 0 || y != 0 || steps != 0) throw new InvalidDataException();
                Release();
                break;
            case 17 or 18:
                if ((mask & 1) != 0 && y == 0 && steps == 0) Keyboard(x, action == 17, arrival);
                break;
            case 0 or 1 or 2 or 8 or 9 or 3 or 10:
                return WindowPolicy.AllowPointerRecord(mask, action, steps, explicitControl, active == this)
                    && Pointer(action, x, y, action is 1 or 8 ? 0 : steps);
            default: throw new InvalidDataException();
        }
        return false;
    }

    private void Release()
    {
        route.Reset();
        if (active != this) return;
        active = null;
        // Cleanup is deliberately independent of focus, capture and cancellation.
        // Never activate or move the pointer for an up, even on disconnect.
        if ((held.Count != 0 || buttons != 0) && Desktop.InputReady())
        {
            foreach (int scan in held.Values) SendKey(scan, false);
            if ((buttons & 1) != 0) SendMouse(MouseLeftUp, 0, 0, 0);
            if ((buttons & 2) != 0) SendMouse(MouseRightUp, 0, 0, 0);
        }
        held.Clear();
        buttons = 0;
    }

    public void Dispose()
    {
        lock (Seat)
        {
            try { Release(); }
            finally { renderer?.Dispose(); }
        }
    }

    private bool OwnsWindow(nint hwnd, bool allowProbe = true)
    {
        const int root = 2, rootOwner = 3;
        if (hwnd == 0) return false;
        // The root is checked against the pinned process, thread and property
        // separately. Never extend that shortcut to a sibling or child HWND.
        if (hwnd == target.Handle) return true;
        uint thread = GetWindowThreadProcessId(hwnd, out int pid);
        if (thread == 0 || !Desktop.IsWindowVisible(hwnd)) return false;
        nint top = Desktop.GetAncestor(hwnd, root);
        if (pid == target.Pid)
        {
            if (top == target.Handle) return true;
            if (top == 0) return false;
            nint owner = Desktop.GetAncestor(hwnd, rootOwner);
            // GA_ROOTOWNER walks GetParent. Horizon's overlapped bar has
            // a GW_OWNER but no WS_POPUP, so that walk stops at the bar.
            // Recheck the same direct owner, class, visibility and bounds as capture.
            bool toolbar = owner == top && target.ToolbarBounds(top, out _, out _);
            return WindowPolicy.OwnsWindow(target.Handle, target.Pid, top, owner, pid, false, toolbar)
                && (toolbar || WindowTarget.VisiblePopup(top));
        }
        if (top != target.Handle || hwnd == top) return false;
        if (renderer == null || rendererPid != pid || !Desktop.Alive(renderer))
        {
            if (!allowProbe) return false;
            renderer?.Dispose();
            renderer = target.OpenRenderer(pid);
            rendererPid = pid;
            if (renderer == null || !Desktop.Alive(renderer)) return false;
        }
        return GetWindowThreadProcessId(hwnd, out var current) == thread && current == pid
            && WindowPolicy.OwnsWindow(target.Handle, target.Pid, Desktop.GetAncestor(hwnd, root), 0, pid, true);
    }

    bool IInputSeat.Activate()
    {
        if (Cancellation.IsCancellationRequested || !Desktop.InputReady() || !target.Pinned(process)) return false;
        if (active != this)
        {
            // A late focus-loss packet from the old viewer must not release
            // a modifier or button already pressed by the new viewer.
            active?.Release();
            active = this;
        }
        if (!target.Activate() || Cancellation.IsCancellationRequested || !Desktop.InputReady()
            || !target.Pinned(process)) return false;
        nint fg = GetForegroundWindow();
        if (OwnsWindow(fg)) return true;
        if (SetForegroundWindow(target.Handle) && OwnsWindow(GetForegroundWindow())) return true;
        if (VirtualDesktopSwitch.TryActivate(target.Handle, this))
        {
            // SwitchTo can acknowledge without actually displacing Search.
            // If the same queue still owns focus, continue with the normal
            // foreground fallback. Never chase a different foreground app.
            long until = Environment.TickCount64 + 500;
            do
            {
                if (Cancellation.IsCancellationRequested || !target.Pinned(process)) return false;
                if (OwnsWindow(GetForegroundWindow())) return true;
                Thread.Sleep(10);
            } while (Environment.TickCount64 < until);
            if (GetForegroundWindow() != fg || !target.LiveInput(process)) return false;
        }
        // The reader runs on a pool thread. AttachThreadInput requires a
        // message queue on both threads, even if this thread owns no windows.
        PeekMessageW(out _, 0, 0, 0, 0);
        uint me = GetCurrentThreadId();
        if (fg != GetForegroundWindow()) return false;
        uint fgThread = fg != 0 ? GetWindowThreadProcessId(fg, out _) : 0;
        bool attached = fgThread != 0 && fgThread != me && AttachThreadInput(me, fgThread, true);
        try
        {
            if (Cancellation.IsCancellationRequested || !target.LiveInput(process)) return false;
            if (fg != GetForegroundWindow()) return OwnsWindow(GetForegroundWindow());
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

    bool IInputSeat.Validate() => !Cancellation.IsCancellationRequested && !target.Validate().Inactive;
    bool IInputSeat.Live() => !Cancellation.IsCancellationRequested && target.LiveInput(process);

    // Windows can foreground the owner before its renderer gets the queue.
    // Wait only for a deliberate acquisition, never for hover or dispatch.
    InputFocus? IInputSeat.Observe(bool keyboard, bool acquiring)
    {
        if (acquiring && renderer != null)
        {
            renderer.Dispose();
            renderer = null;
        }
        var gui = new GuiThreadInfo { Size = Marshal.SizeOf<GuiThreadInfo>() };
        long until = acquiring && (keyboard || activating) ? Environment.TickCount64 + (keyboard ? 250 : 75) : 0;
        while (!Cancellation.IsCancellationRequested)
        {
            nint fg = GetForegroundWindow();
            if (!OwnsWindow(fg, acquiring)) return null;
            if (GetGUIThreadInfo(0, ref gui) && gui.Active == fg
                && (gui.Focus == 0 ? !keyboard : gui.Focus == fg || OwnsWindow(gui.Focus, acquiring))
                && (gui.Capture == 0 || OwnsWindow(gui.Capture, acquiring))
                && (gui.Menu == 0 || OwnsWindow(gui.Menu, acquiring))
                && (gui.Move == 0 || OwnsWindow(gui.Move, acquiring))
                && GetForegroundWindow() == fg)
            {
                captured = gui.Capture != 0;
                return new InputFocus(fg, gui.Focus, target.DesktopEpoch);
            }
            if (until == 0 || Environment.TickCount64 >= until) return null;
            Thread.Sleep(5);
        }
        return null;
    }

    private bool StillAttached() => !Cancellation.IsCancellationRequested && active == this && target.Pinned(process);

    private void Keyboard(int code, bool down, long arrival)
    {
        if (!down)
        {
            if (active == this && held.Remove(code, out int released)
                && ((explicitControl && GetForegroundWindow() == target.Handle) || Desktop.InputReady()))
                SendKey(released, false);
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
        if (explicitControl)
        {
            if (active != this) return;
            if (!route.CanType(this))
            {
                // The grant is still ours, but Windows focus moved outside
                // the selected app. Reacquire once, never mid-chord.
                if (held.Count != 0 || buttons != 0) return;
                route.Reset();
                if (!route.Prepare(this, deliberate: true, keyboard: true) || !route.CanType(this)) return;
            }
        }
        else if (!route.Prepare(this, deliberate: true, keyboard: true)
                 || !route.CanDispatch(this, keyboard: true)) return;
        if (!StillAttached()) return;
        if (WakeCompositor && keyboardCadence.AfterPause(Environment.TickCount64))
            ThreadPool.UnsafeQueueUserWorkItem(static token => WakeAfterPause(token), Cancellation, preferLocal: false);
        if (SendKey(scan, true))
        {
            long injected = arrival != 0 ? Timing!.Stamp() : 0;
            // The scan mapping is fixed per code. Repeats are still injected.
            if (held.TryAdd(code, scan) && injected != 0) Timing!.Key(arrival, injected);
        }
    }

    // An idle software compositor can take an extra refresh to wake. Request
    // only the next few ticks, never blocking input, capture or key releases.
    private static void WakeAfterPause(CancellationToken stop)
    {
        for (int i = 0; i < 3 && !stop.IsCancellationRequested; i++)
            if (DCompositionWaitForCompositorClock(0, 0, 50) != 0) break;
    }

    [DllImport("dcomp.dll")]
    private static extern uint DCompositionWaitForCompositorClock(uint count, nint handles, uint timeout);

    private bool ReadyToFit(VirtualDesktop location, out bool borderless)
    {
        borderless = false;
        var gui = new GuiThreadInfo { Size = Marshal.SizeOf<GuiThreadInfo>() };
        return !Cancellation.IsCancellationRequested && GetGUIThreadInfo(target.ThreadId, ref gui)
            && gui.Move == 0 && gui.Capture == 0 && gui.Menu == 0
            && target.CanFit(process, active?.buttons ?? 0, location, out borderless);
    }

    private void Fit(WindowFit request)
    {
        nint previous = SetThreadDpiAwarenessContext(-4); // PER_MONITOR_AWARE_V2
        if (previous == 0) return;
        try
        {
            nint hwnd = target.Handle;
            var monitor = new MonitorInfo { Size = Marshal.SizeOf<MonitorInfo>() };
            if (!GetMonitorInfoW(MonitorFromWindow(hwnd, 2), ref monitor)) return; // MONITOR_DEFAULTTONEAREST
            var work = monitor.Work.Bounds;
            if (!request.Oversize && (request.Width > work.Width || request.Height > work.Height))
            {
                int chromeHeight = Math.Max(0, monitor.Monitor.Bounds.Height - work.Height);
                if (DesktopFit.TryExpandForFit(request.Width, request.Height + chromeHeight, Cancellation, Desktop.RequireInteractive)
                    && GetMonitorInfoW(MonitorFromWindow(hwnd, 2), ref monitor))
                    work = monitor.Work.Bounds;
            }
            if (request.Constrain(work, target.Application) is not { } fit) return;

            // No foreground acquisition or synchronous message to the app.
            // Run selection checks and wait for normal borders outside Seat.
            bool restore = IsZoomed(hwnd);
            if (restore)
            {
                if (fit.Fills(work) || !target.FitSelected(out var location)) return;
                lock (Seat)
                {
                    if (!IsZoomed(hwnd) || !ReadyToFit(location, out _) || !target.RestoreForFit()) return;
                }
            }

            long until = Environment.TickCount64 + 500;
            while (!Cancellation.IsCancellationRequested && target.Pinned(process))
            {
                bool horizonSession = target.IsHorizonSession;
                if (!IsZoomed(hwnd) && GetWindowRect(hwnd, out var outer)
                    && DwmGetWindowAttribute(hwnd, 9, out var frame, Marshal.SizeOf<Rect>()) == 0
                    && fit.Place(work, outer.Bounds, frame.Bounds, horizonSession) is { } next)
                {
                    if (next == outer.Bounds || !target.FitSelected(out var location)) return;
                    lock (Seat)
                    {
                        if (IsZoomed(hwnd) || !ReadyToFit(location, out bool borderless) || borderless != horizonSession) return;
                        const int noZOrder = 4, noActivate = 0x10, noOwnerZOrder = 0x200, asyncWindowPos = 0x4000;
                        int flags = noZOrder | noActivate | noOwnerZOrder | asyncWindowPos;
                        // Skip the tracking-size preflight, never WM_SIZE. The
                        // borderless session is still constrained to the work area.
                        const int noSendChanging = 0x400;
                        if (borderless || (fit.Oversize && (fit.Width > work.Width || fit.Height > work.Height)))
                            flags |= noSendChanging;
                        SetWindowPos(hwnd, 0, next.X, next.Y, next.Width, next.Height, flags);
                        // Apps such as Amazon WorkSpaces (DCV WPF) defer remote display layout
                        // updates until resize ends; SetWindowPos alone never sends WM_EXITSIZEMOVE.
                        const uint wmExitSizeMove = 0x0232;
                        if (!borderless) PostMessageW(hwnd, wmExitSizeMove, 0, 0);
                    }
                    return;
                }
                if (!restore || Environment.TickCount64 >= until) return;
                Thread.Sleep(15);
            }
        }
        catch (Exception e) when (e is UnauthorizedAccessException or InvalidOperationException
            or ArgumentException or System.ComponentModel.Win32Exception)
        {
            // The selected process or desktop disappeared during its snapshot.
        }
        finally { SetThreadDpiAwarenessContext(previous); }
    }

    private bool Pointer(int action, int x, int y, int steps)
    {
        // Extended frame bounds and virtual screen metrics must both be physical pixels.
        nint previous = SetThreadDpiAwarenessContext(-4); // PER_MONITOR_AWARE_V2
        if (previous == 0) throw new InvalidOperationException();
        try { return RoutePointer(action, x, y, steps); }
        finally { SetThreadDpiAwarenessContext(previous); }
    }

    private bool RoutePointer(int action, int x, int y, int steps)
    {
        if (action is 2 or 9)
        {
            int bit = action == 2 ? 1 : 2;
            if (active != this || !WindowPolicy.AllowPointer(action, buttons, false, false)) return false;
            buttons &= ~bit;
            // Release at the current cursor, never warp onto another desktop.
            return Desktop.InputReady() && SendMouse(action == 2 ? MouseLeftUp : MouseRightUp, 0, 0, 0);
        }
        bool deliberate = WindowPolicy.TakesPointerFocus(action, steps);
        if (!deliberate && (action != 0 || (active != null && active != this))) return false;
        int press = action == 1 ? 1 : action == 8 ? 2 : 0;
        if ((buttons & press) != 0) return false;
        activating = deliberate;
        try
        {
            if (!route.Prepare(this, deliberate, keyboard: false)) return false;
        }
        finally { activating = false; }
        // A first hover can use an already foreground app, never displace a holder.
        active ??= this;
        if (DwmGetWindowAttribute(target.Handle, 9, out var rect, Marshal.SizeOf<Rect>()) != 0
            || rect.Right <= rect.Left || rect.Bottom <= rect.Top) return false;
        var (px, py) = WindowPolicy.TargetPoint(rect.Left, rect.Top, rect.Right, rect.Bottom, x, y);
        var point = new Point { X = px, Y = py };
        bool pointOwned = OwnsWindow(WindowFromPoint(point));
        if (!WindowPolicy.AllowPointer(action, buttons, true, pointOwned, captured)) return false;

        int vx = GetSystemMetrics(SmXVirtualScreen), vy = GetSystemMetrics(SmYVirtualScreen);
        int vw = GetSystemMetrics(SmCxVirtualScreen), vh = GetSystemMetrics(SmCyVirtualScreen);
        if (!WindowPolicy.InClient(px - vx, py - vy, vw, vh)) return false;
        int nx = WindowPolicy.NormalizeDesktop(px, vx, vw);
        int ny = WindowPolicy.NormalizeDesktop(py, vy, vh);

        uint flags = MouseMove | MouseVirtualDesk | MouseAbsolute;
        uint data = 0;
        switch (action)
        {
            case 0: break;
            case 1: flags |= MouseLeftDown; break;
            case 8: flags |= MouseRightDown; break;
            case 3 or 10:
                int delta = Math.Clamp(steps, -16, 16) * (action == 3 ? -120 : 120);
                if (delta == 0) return false;
                flags |= action == 3 ? MouseWheel : MouseHWheel;
                data = unchecked((uint)delta);
                break;
            default: return false;
        }
        if (!route.CanDispatch(this, keyboard: false)
            || !WindowPolicy.AllowPointer(action, buttons, true, OwnsWindow(WindowFromPoint(point), false), captured)
            || !StillAttached() || !SendMouse(flags, nx, ny, data)) return false;
        buttons |= press;
        return true;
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

    private static bool SendMouse(uint flags, int dx, int dy, uint data)
    {
        var input = new Input
        {
            Type = InputMouse,
            Data = new InputUnion { Mouse = new MouseInput { Dx = dx, Dy = dy, MouseData = data, Flags = flags } },
        };
        return SendInput(1, ref input, InputSize) == 1;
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
    [StructLayout(LayoutKind.Sequential)] internal struct Rect
    {
        public int Left, Top, Right, Bottom;
        public readonly System.Drawing.Rectangle Bounds => System.Drawing.Rectangle.FromLTRB(Left, Top, Right, Bottom);
    }
    [StructLayout(LayoutKind.Sequential)] private struct MonitorInfo
    {
        public int Size;
        public Rect Monitor, Work;
        public uint Flags;
    }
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
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] internal static extern uint GetWindowThreadProcessId(nint hwnd, out int pid);
    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(nint hwnd);
    [DllImport("user32.dll")] private static extern bool BringWindowToTop(nint hwnd);
    [DllImport("user32.dll")] private static extern bool AttachThreadInput(uint attach, uint attachTo, bool enable);
    [DllImport("user32.dll")] private static extern nint WindowFromPoint(Point point);
    [DllImport("user32.dll")] private static extern nint MonitorFromWindow(nint hwnd, int flags);
    [DllImport("user32.dll")] private static extern bool GetMonitorInfoW(nint monitor, ref MonitorInfo info);
    [DllImport("user32.dll")] private static extern bool GetWindowRect(nint hwnd, out Rect rect);
    [DllImport("user32.dll")] private static extern bool IsZoomed(nint hwnd);
    [DllImport("user32.dll")] private static extern bool SetWindowPos(nint hwnd, nint after, int x, int y, int w, int h, int flags);
    [DllImport("user32.dll")] private static extern bool PostMessageW(nint hwnd, uint msg, nuint wParam, nint lParam);
    [DllImport("user32.dll")] private static extern int GetSystemMetrics(int index);
    [DllImport("user32.dll")] private static extern uint SendInput(uint count, ref Input input, int size);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern nint SendMessageTimeout(nint hwnd, int msg, nint wParam, nint lParam, int flags, int timeout, out nint result);
    [DllImport("user32.dll")] internal static extern nint SetThreadDpiAwarenessContext(nint awareness);
    [DllImport("user32.dll")] internal static extern bool ScreenToClient(nint hwnd, ref Point point);
    [DllImport("user32.dll")] internal static extern bool GetClientRect(nint hwnd, out Rect rect);
    [DllImport("dwmapi.dll")] internal static extern int DwmGetWindowAttribute(nint hwnd, int attribute, out Rect rect, int size);
}
