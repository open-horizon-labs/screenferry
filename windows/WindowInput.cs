using System;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;

namespace Screenferry;

// Deliberately use addressed window messages, never global SendInput, cursor
// warping, activation or attached input queues. Raw-input-only apps can ignore
// these messages; that is not permission to redirect input to the foreground.
internal sealed class WindowInput(WindowTarget target, int mask) : IDisposable
{
    private readonly Dictionary<int, Key> held = new();
    private readonly byte[] state = new byte[256];
    private readonly char[] text = new char[8];
    private readonly string marker = "Screenferry.Input." + Guid.NewGuid().ToString("N");
    private nint clicked;
    private int buttons;
    private Point last;
    private readonly record struct Key(nint Window, int Virtual, int Scan);

    public void Consume(ReadOnlySpan<byte> record)
    {
        int action = record[0];
        int x = BinaryPrimitives.ReadUInt16BigEndian(record[1..]);
        int y = BinaryPrimitives.ReadUInt16BigEndian(record[3..]);
        int steps = BinaryPrimitives.ReadInt16BigEndian(record[5..]);
        switch (action)
        {
            case 4: Release(); break;
            case 17 or 18:
                if ((mask & 1) != 0 && y == 0 && steps == 0) Keyboard(x, action == 17);
                break;
            case 0 or 1 or 2 or 8 or 9 or 3 or 10:
                if ((mask & 2) != 0 && (steps == 0 || action is 3 or 10)) Pointer(action, x, y, steps);
                break;
            default: throw new InvalidDataException();
        }
    }

    public void Release()
    {
        foreach (int code in held.Keys) Keyboard(code, false);
        if ((buttons & 1) != 0) Button(2, clicked, last);
        if ((buttons & 2) != 0) Button(9, clicked, last);
    }

    public void Dispose()
    {
        try { Release(); }
        finally
        {
            // A failed send may have interrupted Release.
            foreach (var key in held.Values)
                if (key.Window != target.Handle) WindowTarget.RemoveProp(key.Window, marker);
            if (clicked != 0 && clicked != target.Handle) WindowTarget.RemoveProp(clicked, marker);
        }
    }

    // A child can be destroyed and its HWND reused under the very same root.
    // Never re-stamp a handle while a click, drag or held key still refers to it.
    private bool Retained(nint hwnd)
    {
        if (clicked == hwnd) return true;
        foreach (var key in held.Values)
            if (key.Window == hwnd) return true;
        return false;
    }

    private void Remember(nint hwnd)
    {
        if (hwnd == target.Handle || Retained(hwnd)) return;
        target.Validate();
        if (!Inside(hwnd) || !WindowTarget.SetProp(hwnd, marker, 1)) throw new UnauthorizedAccessException();
    }

    private void Forget(nint hwnd)
    {
        if (hwnd != 0 && hwnd != target.Handle && !Retained(hwnd)) WindowTarget.RemoveProp(hwnd, marker);
    }

    private bool Inside(nint hwnd) => hwnd != 0 && GetWindowThreadProcessId(hwnd, out int pid) != 0
        && WindowPolicy.CanAddress(target.Handle, target.Pid, Desktop.GetAncestor(hwnd, 2), pid,
            hwnd != target.Handle && Retained(hwnd) ? WindowTarget.GetProp(hwnd, marker) : null);

    private void Send(nint hwnd, int message, int value, int detail)
    {
        target.Validate();
        if (!Inside(hwnd)) throw new UnauthorizedAccessException();
        SendAddressed(hwnd, message, value, detail);
    }

    internal static void SendAddressed(nint hwnd, int message, int value, int detail)
    {
        const int flags = 2 | 32; // SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT
        if (SendMessageTimeout(hwnd, message, value, detail, flags, 150, out _) == 0)
            throw new IOException("Selected control unavailable");
    }

    private void Keyboard(int code, bool down)
    {
        if (!down)
        {
            if (!held.TryGetValue(code, out var previous)) return;
            try
            {
                if (Inside(previous.Window)) Send(previous.Window, 0x101, previous.Virtual,
                    unchecked((int)0xc0000001) | previous.Scan << 16);
            }
            finally
            {
                held.Remove(code);
                Forget(previous.Window);
            }
            state[previous.Virtual] &= 1;
            foreach (var other in held.Values)
                if (other.Virtual == previous.Virtual) state[previous.Virtual] |= 128;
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
        bool repeat = held.TryGetValue(code, out var key);
        if (!repeat)
        {
            GuiThreadInfo info = new() { Size = Marshal.SizeOf<GuiThreadInfo>() };
            nint window = GetGUIThreadInfo(target.ThreadId, ref info) && Inside(info.Focus) ? info.Focus :
                clicked != 0 ? clicked : target.Handle;
            if (!Inside(window)) return;
            var layout = GetKeyboardLayout(GetWindowThreadProcessId(window, out _));
            int vk = MapVirtualKeyEx(scan > 255 ? 0xe000 | (scan & 255) : scan, 1, layout);
            if (vk is <= 0 or > 255) return;
            Remember(window);
            key = new Key(window, vk, scan);
            held.Add(code, key);
            if (vk == 20) state[vk] ^= 1;
            state[vk] |= 128;
        }
        int detail = 1 | scan << 16 | (repeat ? 1 << 30 : 0);
        Send(key.Window, 0x100, key.Virtual, detail); // WM_KEYDOWN
        // SendMessage doesn't run TranslateMessage. Translate only this lease's
        // modifiers without changing the user's dead-key or keyboard state.
        int count = ToUnicodeEx(key.Virtual, scan & 255, state, text, text.Length, 4,
            GetKeyboardLayout(GetWindowThreadProcessId(key.Window, out _)));
        for (int i = 0; i < Math.Min(count, text.Length); i++) Send(key.Window, 0x102, text[i], detail);
    }

    private void Pointer(int action, int x, int y, int steps)
    {
        // Extended frame bounds are physical pixels. ScreenToClient must see
        // the same coordinates even on a mixed DPI desktop.
        nint previous = SetThreadDpiAwarenessContext(-4); // PER_MONITOR_AWARE_V2
        if (previous == 0) throw new InvalidOperationException();
        try { RoutePointer(action, x, y, steps); }
        finally { SetThreadDpiAwarenessContext(previous); }
    }

    private void RoutePointer(int action, int x, int y, int steps)
    {
        if (DwmGetWindowAttribute(target.Handle, 9, out var rect, Marshal.SizeOf<Rect>()) != 0
            || rect.Right <= rect.Left || rect.Bottom <= rect.Top) return;
        var point = new Point
        {
            X = rect.Left + (int)((x * (long)(rect.Right - rect.Left - 1) + 32767) / 65535),
            Y = rect.Top + (int)((y * (long)(rect.Bottom - rect.Top - 1) + 32767) / 65535)
        };
        var screen = point;
        // Never redirect a drag if its original control disappeared.
        if (buttons != 0 && !Inside(clicked)) throw new UnauthorizedAccessException();
        nint window = target.Handle;
        for (int depth = 0; ; depth++)
        {
            point = screen;
            if (depth > 32 || !Inside(window) || !ScreenToClient(window, ref point)) return;
            // A drag may leave the child, but never the selected root's client area.
            if (!GetClientRect(window, out var bounds)) return;
            if (!WindowPolicy.InClient(point.X, point.Y, bounds.Right, bounds.Bottom))
            {
                if (buttons != 0 && action is 2 or 9) Button(action, clicked, last);
                return;
            }
            if (buttons != 0)
            {
                window = clicked;
                point = screen;
                if (!Inside(window) || !ScreenToClient(window, ref point)) return;
                break;
            }
            nint child = ChildWindowFromPointEx(window, point, 7); // skip invisible, disabled, transparent
            if (child == 0 || child == window) break;
            window = child;
        }
        last = point;
        if (action == 0) Send(window, 0x200, Flags, point.Pack());
        else if (action is 3 or 10)
        {
            int delta = Math.Clamp(steps, -273, 273) * (action == 3 ? -120 : 120);
            if (delta != 0) Send(window, action == 3 ? 0x20a : 0x20e, Flags | delta << 16, screen.Pack());
        }
        else Button(action, window, point);
    }

    private int Flags => buttons | (state[16] >= 128 ? 4 : 0) | (state[17] >= 128 ? 8 : 0);

    private void Button(int action, nint window, Point point)
    {
        int bit = action is 1 or 2 ? 1 : 2;
        bool down = action is 1 or 8;
        if (((buttons & bit) != 0) == down) return;
        if (down && clicked != window)
        {
            Remember(window);
            nint previous = clicked;
            clicked = window;
            Forget(previous);
        }
        buttons ^= bit;
        Send(window, (bit == 1 ? 0x201 : 0x204) + (down ? 0 : 1), Flags, point.Pack());
    }

    [StructLayout(LayoutKind.Sequential)]
    internal struct Point
    {
        public int X, Y;
        // Mouse messages encode signed 16-bit coordinates, including screen coordinates for wheel events.
        public readonly int Pack() => X is >= short.MinValue and <= short.MaxValue && Y is >= short.MinValue and <= short.MaxValue
            ? (X & 65535) | Y << 16 : throw new InvalidDataException();
    }
    [StructLayout(LayoutKind.Sequential)]
    internal struct Rect { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)]
    private struct GuiThreadInfo { public int Size, Flags; public nint Active, Focus, Capture, Menu, Move, Caret; public Rect Bounds; }
    [DllImport("user32.dll")] internal static extern uint GetWindowThreadProcessId(nint hwnd, out int pid);
    [DllImport("user32.dll")] private static extern bool GetGUIThreadInfo(uint thread, ref GuiThreadInfo info);
    [DllImport("user32.dll")] private static extern nint GetKeyboardLayout(uint thread);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int MapVirtualKeyEx(int code, int type, nint layout);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)] private static extern int ToUnicodeEx(int key, int scan, byte[] state, [Out] char[] text, int max, int flags, nint layout);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern nint SendMessageTimeout(nint hwnd, int msg, nint wParam, nint lParam, int flags, int timeout, out nint result);
    [DllImport("user32.dll")] private static extern nint ChildWindowFromPointEx(nint hwnd, Point point, int flags);
    [DllImport("user32.dll")] internal static extern nint SetThreadDpiAwarenessContext(nint awareness);
    [DllImport("user32.dll")] internal static extern bool ScreenToClient(nint hwnd, ref Point point);
    [DllImport("user32.dll")] internal static extern bool GetClientRect(nint hwnd, out Rect rect);
    [DllImport("dwmapi.dll")] private static extern int DwmGetWindowAttribute(nint hwnd, int attribute, out Rect rect, int size);
}
