using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;
using Microsoft.Win32.SafeHandles;
using System.Windows.Forms;

// Standalone guest-side mouse endpoint for a single auxiliary VM display.
// No window enumeration, keyboard hooks, clipboard, or desktop reconfiguration.
internal static class VmPointer
{
    private static readonly byte[] Ready = Encoding.ASCII.GetBytes("VDP1\n");
    private const uint Move = 0x0001, LeftDown = 0x0002, LeftUp = 0x0004, RightDown = 0x0008, RightUp = 0x0010;
    private const uint Wheel = 0x0800, HorizontalWheel = 0x1000, VirtualDesktop = 0x4000, Absolute = 0x8000;
    private const int Record = 7, MotionRecheckMs = 250;
    private static readonly int InputSize = Marshal.SizeOf(typeof(Input));
    private static uint pendingRelease;

    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Length != 3 || args[0] != "serve"
            || !System.Text.RegularExpressions.Regex.IsMatch(args[1], "^[a-f0-9]{32}$"))
            return 2;
        if (!Environment.UserInteractive || Process.GetCurrentProcess().SessionId == 0)
            return Fail("interactive-session-required");
        try
        {
            using (var identity = WindowsIdentity.GetCurrent())
            {
                if (!Named(GetProcessWindowStation(), "WinSta0")) return Fail("interactive-window-station-required");
                if (!SetProcessDpiAwarenessContext(new IntPtr(-4))) return Fail("dpi-initialization-failed");
                Serve("Screenferry.VmPointer." + args[1], identity, args[2]);
            }
            return 0;
        }
        catch (Exception ex)
        {
            if (!(ex is IOException || ex is UnauthorizedAccessException || ex is InvalidOperationException || ex is TimeoutException)) throw;
            return Fail(ex.GetType().Name);
        }
    }

    private static void Status(string state)
    {
        try { File.WriteAllText(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "helper-status"), state); }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    private static int Fail(string state)
    {
        Status(state);
        return 1;
    }

    private static void Serve(string name, WindowsIdentity identity, string instance)
    {
        if (identity.IsSystem || new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator)) throw new UnauthorizedAccessException();
        var security = new PipeSecurity();
        security.SetAccessRuleProtection(true, false);
        security.SetOwner(identity.User);
        security.AddAccessRule(new PipeAccessRule(identity.User, PipeAccessRights.FullControl, AccessControlType.Allow));
        bool announced = false;
        for (;;)
        {
            using (var pipe = new NamedPipeServerStream(name, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous, 4096, 4096, security))
            {
                if (!announced)
                {
                    Status("same-user-pipe-ready");
                    announced = true;
                }
                pipe.WaitForConnection();
                try { Pump(pipe, instance); }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
                catch (OperationCanceledException) { }
            }
        }
    }

    private static void Reply(Stream pipe)
    {
        pipe.Write(Ready, 0, Ready.Length);
        pipe.Flush();
    }

    private static void Pump(Stream pipe, string instance)
    {
        // The authenticated relay must remain available while Windows is
        // locked, changing desktops, or still enumerating the monitor.
        // Only drawing/display and native keyboard reach the console then.
        Reply(pipe);
        var buffer = new byte[4096];
        int next = 0, end = 0;
        Pointer pointer = null;
        bool attached = false;
        try
        {
            using (var deadline = new CancellationTokenSource())
            using (deadline.Token.Register(() => CancelIoEx(((PipeStream)pipe).SafePipeHandle, IntPtr.Zero)))
            for (;;)
            {
                if (end - next < Record)
                {
                    Buffer.BlockCopy(buffer, next, buffer, 0, end - next);
                    end -= next;
                    next = 0;
                    deadline.CancelAfter(3000);
                    while (end < Record)
                    {
                        int count = pipe.ReadAsync(buffer, end, buffer.Length - end, deadline.Token).GetAwaiter().GetResult();
                        if (count == 0) return;
                        end += count;
                    }
                    deadline.CancelAfter(Timeout.Infinite);
                }
                int at = next;
                next += Record;
                // A move already followed by another one is only visible lag.
                if (buffer[at] == 0 && end - next >= Record && buffer[next] == 0) continue;
                int action = buffer[at], x = buffer[at + 1] << 8 | buffer[at + 2], y = buffer[at + 3] << 8 | buffer[at + 4];
                short delta = unchecked((short)(buffer[at + 5] << 8 | buffer[at + 6]));
                if (action == 32 && x == 0 && y == 0 && delta == 0) continue;
                if (action == 30 && !attached && x == 0 && y == 0 && delta == 0)
                {
                    attached = true;
                    Reply(pipe);
                }
                else if (action == 31 && attached && x == 0 && y == 0 && delta == 0)
                {
                    if (pointer != null) pointer.Dispose();
                    pointer = null;
                    attached = false;
                    Reply(pipe);
                }
                else if (attached)
                {
                    try
                    {
                        if (pointer == null)
                        {
                            RequireDesktop();
                            pointer = new Pointer(instance);
                        }
                        pointer.Apply(action, x, y, delta);
                    }
                    catch (UnauthorizedAccessException)
                    {
                        // Drop this event, not the lease. No pending click is
                        // replayed when the exact normal desktop comes back.
                        if (pointer != null) pointer.Dispose();
                        pointer = null;
                    }
                }
                else throw new InvalidDataException();
            }
        }
        finally { if (pointer != null) pointer.Dispose(); }
    }

    private sealed class Pointer : IDisposable
    {
        private readonly string instance;
        private readonly string displayName;
        private readonly Rectangle bounds;
        private readonly Stopwatch verified = new Stopwatch();
        private Rectangle desktop;
        private bool left, right;

        internal Pointer(string instance)
        {
            this.instance = instance;
            var screen = Resolve(instance);
            bounds = screen.Bounds;
            displayName = screen.DeviceName;
        }

        internal void Apply(int action, int x, int y, short delta)
        {
            if (action == 4) { Dispose(); return; }
            if (action != 3 && action != 10 && delta != 0) throw new InvalidDataException();
            uint flags;
            switch (action)
            {
                case 0: flags = 0; break;
                case 1: if (left) return; flags = LeftDown; break;
                case 2: if (!left) return; flags = LeftUp; break;
                case 3: flags = Wheel; break;
                case 8: if (right) return; flags = RightDown; break;
                case 9: if (!right) return; flags = RightUp; break;
                case 10: flags = HorizontalWheel; break;
                default: throw new InvalidDataException();
            }
            int px = bounds.Left + (int)((x * (long)(bounds.Width - 1) + 32767) / 65535);
            int py = bounds.Top + (int)((y * (long)(bounds.Height - 1) + 32767) / 65535);
            // Finding the desktop and monitor costs far more than moving. Only
            // plain motion may reuse a recent answer, never a click, wheel or drag.
            if (flags != 0 || left || right || pendingRelease != 0
                || !verified.IsRunning || verified.ElapsedMilliseconds >= MotionRecheckMs)
                Verify(new Point(px, py), flags != 0);
            else if (!desktop.Contains(px, py)) throw new UnauthorizedAccessException();
#if POINTER_SELF_TEST
            if (flags != 0 && GetAncestor(WindowFromPoint(new Point(px, py)), 2) != TestTarget)
                throw new UnauthorizedAccessException();
#endif
            int wheel = (int)Math.Max(-16, Math.Min(16, (int)delta)) * (action == 3 ? -120 : 120);
            Inject(Move | VirtualDesktop | Absolute | flags,
                Normalize(px - desktop.Left, desktop.Width), Normalize(py - desktop.Top, desktop.Height), wheel);
            if (action == 1 || action == 2) left = action == 1;
            if (action == 8 || action == 9) right = action == 8;
        }

        private void Verify(Point point, bool click)
        {
            RequireDesktop();
            ReleasePending();
            // Recheck the monitor at click time, so a topology change cannot
            // send a held click to a monitor that inherited those coordinates.
            if (click)
            {
                var current = Resolve(instance);
                if (current.DeviceName != displayName || current.Bounds != bounds) throw new UnauthorizedAccessException();
            }
            desktop = SystemInformation.VirtualScreen;
            if (!desktop.Contains(point) || !String.Equals(Screen.FromPoint(point).DeviceName, displayName, StringComparison.OrdinalIgnoreCase))
                throw new UnauthorizedAccessException();
            verified.Restart();
        }

        private static int Normalize(int offset, int span)
        {
            return (int)(((2L * offset + 1) * 65536) / (2L * span));
        }

        public void Dispose()
        {
            pendingRelease |= (left ? LeftUp : 0) | (right ? RightUp : 0);
            left = right = false;
            if (pendingRelease == 0) return;
            try { RequireDesktop(); ReleasePending(); }
            catch (UnauthorizedAccessException) { }
        }
    }

    private static void ReleasePending()
    {
        if (pendingRelease == 0) return;
        Inject(pendingRelease, 0, 0, 0);
        pendingRelease = 0;
    }

    private static void RequireDesktop()
    {
#if POINTER_SELF_TEST
        if (!TestDesktopAvailable) throw new UnauthorizedAccessException();
#endif
        var handle = OpenInputDesktop(0, false, 1);
        if (handle == IntPtr.Zero) throw new UnauthorizedAccessException();
        try
        {
            if (!Named(handle, "Default") || !Named(GetThreadDesktop(GetCurrentThreadId()), "Default"))
                throw new UnauthorizedAccessException();
        }
        finally { CloseDesktop(handle); }
    }

    private static bool Named(IntPtr handle, string name)
    {
        var value = new StringBuilder(128);
        uint ignored;
        return handle != IntPtr.Zero && GetUserObjectInformation(handle, 2, value, (uint)value.Capacity * 2, out ignored)
            && value.ToString().Equals(name, StringComparison.OrdinalIgnoreCase);
    }

    private static void Inject(uint flags, int x, int y, int data)
    {
        var input = new Input { Mouse = new Mouse { X = x, Y = y, Data = data, Flags = flags } };
        if (SendInput(1, ref input, InputSize) != 1) throw new UnauthorizedAccessException();
    }

    private static Screen Resolve(string instance)
    {
        const uint Active = 2;
        uint paths, modes;
        if (GetDisplayConfigBufferSizes(Active, out paths, out modes) != 0 || paths < 1 || paths > 64 || modes < 1 || modes > 128)
            throw new UnauthorizedAccessException();
        var entries = new DisplayPath[paths];
        var buffer = Marshal.AllocHGlobal((int)modes * 64); // DISPLAYCONFIG_MODE_INFO
        try
        {
            if (QueryDisplayConfig(Active, ref paths, entries, ref modes, buffer, IntPtr.Zero) != 0)
                throw new UnauthorizedAccessException();
            Screen match = null;
            for (int i = 0; i < paths; i++)
            {
                var source = entries[i].Source;
                var adapter = new AdapterName { Header = Header(4, typeof(AdapterName), source.Adapter, 0) };
                if (ReadAdapter(ref adapter) != 0 || String.IsNullOrEmpty(adapter.Device) || !adapter.Device.StartsWith(@"\\?\", StringComparison.Ordinal)) continue;
                if (!adapter.Device.Substring(4).Replace('#', '\\').StartsWith(instance + @"\{", StringComparison.OrdinalIgnoreCase)) continue;
                var name = new SourceName { Header = Header(1, typeof(SourceName), source.Adapter, source.Id) };
                if (ReadSource(ref name) != 0 || match != null) throw new UnauthorizedAccessException();
                foreach (var screen in Screen.AllScreens)
                    if (screen.DeviceName.Equals(name.Device, StringComparison.OrdinalIgnoreCase)) match = screen;
            }
            if (match == null || match.Primary) throw new UnauthorizedAccessException();
            return match;
        }
        finally { Marshal.FreeHGlobal(buffer); }
    }

    private static DisplayHeader Header(uint type, Type size, Luid adapter, uint id)
    {
        return new DisplayHeader { Type = type, Size = (uint)Marshal.SizeOf(size), Adapter = adapter, Id = id };
    }

    [StructLayout(LayoutKind.Sequential)] private struct Mouse { public int X, Y, Data; public uint Flags, Time; public IntPtr Extra; }
    [StructLayout(LayoutKind.Sequential)] private struct Input { public uint Type; public Mouse Mouse; }
    [StructLayout(LayoutKind.Sequential)] private struct Luid { public uint Low; public int High; }
    [StructLayout(LayoutKind.Sequential)] private struct DisplaySource { public Luid Adapter; public uint Id, Mode, Status; }
    [StructLayout(LayoutKind.Sequential)] private struct DisplayTarget { public Luid Adapter; public uint Id, Mode, Technology, Rotation, Scaling, HzN, HzD, Scan, Available, Status; }
    [StructLayout(LayoutKind.Sequential)] private struct DisplayPath { public DisplaySource Source; public DisplayTarget Target; public uint Flags; }
    [StructLayout(LayoutKind.Sequential)] private struct DisplayHeader { public uint Type, Size; public Luid Adapter; public uint Id; }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)] private struct AdapterName { public DisplayHeader Header; [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Device; }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)] private struct SourceName { public DisplayHeader Header; [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string Device; }
#if POINTER_SELF_TEST
    internal static IntPtr TestTarget;
    internal static volatile bool TestDesktopAvailable = true;
    internal static Rectangle TestDisplay(string instance) { return Resolve(instance).Bounds; }
    internal static void TestInput(Stream pipe, string instance) { Pump(pipe, instance); }
    [DllImport("user32.dll")] private static extern IntPtr WindowFromPoint(Point point);
    [DllImport("user32.dll")] private static extern IntPtr GetAncestor(IntPtr window, int flags);
#endif
    [DllImport("user32.dll")] private static extern uint SendInput(uint count, ref Input input, int size);
    [DllImport("user32.dll")] private static extern bool SetProcessDpiAwarenessContext(IntPtr area);
    [DllImport("user32.dll")] private static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll")] private static extern IntPtr GetThreadDesktop(uint thread);
    [DllImport("user32.dll")] private static extern IntPtr GetProcessWindowStation();
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
    [DllImport("kernel32.dll")] private static extern bool CancelIoEx(SafePipeHandle handle, IntPtr overlapped);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern bool GetUserObjectInformation(IntPtr handle, int what, StringBuilder result, uint size, out uint needed);
    [DllImport("user32.dll")] private static extern int GetDisplayConfigBufferSizes(uint flags, out uint paths, out uint modes);
    [DllImport("user32.dll")] private static extern int QueryDisplayConfig(uint flags, ref uint paths, [Out] DisplayPath[] pathInfo, ref uint modes, IntPtr modeInfo, IntPtr topology);
    [DllImport("user32.dll", EntryPoint = "DisplayConfigGetDeviceInfo")] private static extern int ReadAdapter(ref AdapterName value);
    [DllImport("user32.dll", EntryPoint = "DisplayConfigGetDeviceInfo")] private static extern int ReadSource(ref SourceName value);
}
