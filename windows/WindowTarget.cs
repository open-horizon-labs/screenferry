using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.Json;
using System.Threading;

namespace Screenferry;

// --list-windows and --window are separate SSH processes. Capabilities live
// only in this user's broker. Even PID + start time + thread + HWND may repeat
// after DestroyWindow; a private window property dies with the HWND instead.
internal sealed class WindowTarget : IDisposable
{
    private static readonly string Marker = "Screenferry." + Guid.NewGuid().ToString("N");
    private static readonly Dictionary<nint, WindowTarget> Listed = new();
    private static readonly Timer Expiry = new(_ => Expire(), null, Timeout.Infinite, Timeout.Infinite);
    private readonly string id = Guid.NewGuid().ToString("N");
    private readonly nint cookie = RandomNumberGenerator.GetInt32(1, int.MaxValue);
    private readonly SecurityIdentifier user;
    private readonly (int Pid, uint ThreadId, long Started, string App) owner;
    private readonly Guid desktopId;
    private long deadline;
    private volatile bool connected, revoked, inputBlocked;
    private int desktopEpoch;
    private bool Expired => !connected && deadline <= Environment.TickCount64;
    public nint Handle { get; }
    public int Pid => owner.Pid;
    internal Microsoft.Win32.SafeHandles.SafeProcessHandle? OpenRenderer(int pid) =>
        Desktop.OpenRenderer(pid, user, owner.Pid, owner.Started);
    public uint ThreadId => owner.ThreadId;
    internal int DesktopEpoch => Volatile.Read(ref desktopEpoch);
    internal Microsoft.Win32.SafeHandles.SafeProcessHandle PinOwner() =>
        Desktop.PinOwner(owner.Pid, owner.Started, user);

    internal bool Pinned(Microsoft.Win32.SafeHandles.SafeProcessHandle process)
    {
        uint thread = WindowInput.GetWindowThreadProcessId(Handle, out int pid);
        return WindowPolicy.PinnedOwner(owner, connected && !revoked && !inputBlocked,
            Desktop.Alive(process), pid, thread, cookie, GetProp(Handle, Marker));
    }

    internal bool LiveInput(Microsoft.Win32.SafeHandles.SafeProcessHandle process)
    {
        if (revoked || inputBlocked || !connected) return false;
        Guid current = Desktop.CurrentVirtualDesktop();
        if (current == Guid.Empty || desktopId == Guid.Empty)
        {
            if (Validate().Inactive) return false;
        }
        else if (current != desktopId) return false;
        return Desktop.InputReady() && Desktop.Uncloaked(Handle) && Shareable(Handle)
            && Desktop.GetAncestor(Handle, 2) == Handle && Pinned(process);
    }

    private WindowTarget(nint hwnd, SecurityIdentifier user, (int, uint, long, string) owner, VirtualDesktop destination)
    {
        desktopId = destination.Id;
        Handle = hwnd;
        this.user = user;
        this.owner = owner;
    }

    private static unsafe bool DesktopSurface(nint hwnd)
    {
        char* name = stackalloc char[256];
        int length = GetClassName(hwnd, name, 256);
        return length == 0 || new ReadOnlySpan<char>(name, length) is
            "Progman" or "WorkerW" or "Shell_TrayWnd" or "Shell_SecondaryTrayWnd";
    }

    private static bool Eligible(nint hwnd) => hwnd != 0 && hwnd != GetDesktopWindow() && hwnd != GetShellWindow()
        && GetWindow(hwnd, 4) == 0 && (GetWindowLongW(hwnd, -20) & 0x80) == 0 // no owner or WS_EX_TOOLWINDOW
        && GetWindowDisplayAffinity(hwnd, out uint affinity) && affinity == 0 && !DesktopSurface(hwnd);

    private static bool Shareable(nint hwnd) => !IsIconic(hwnd) && Eligible(hwnd);

    internal static bool VisiblePopup(nint hwnd) => !IsIconic(hwnd) && Desktop.Uncloaked(hwnd)
        && GetWindowDisplayAffinity(hwnd, out uint affinity) && affinity == 0;

    // Explorer, DWM and IVirtualDesktopManager publish a switch independently.
    // During disagreement wait without sending a frame or admitting input.
    private bool Selected(out VirtualDesktop location, out bool switching)
    {
        location = default;
        switching = false;
        if (revoked || !Shareable(Handle)) return false;
        var current = Desktop.AppCandidate(Handle, user, out location, out switching);
        return WindowPolicy.SameSelection(desktopId, location.Id, owner, current, cookie, GetProp(Handle, Marker));
    }

    public VirtualDesktop Validate()
    {
        long until = Environment.TickCount64 + 1000;
        do
        {
            if (revoked || !Desktop.Unlocked()) break;
            if (Selected(out var location, out bool switching))
            {
                if (location.Inactive) Interlocked.Increment(ref desktopEpoch);
                return location;
            }
            if (switching) Interlocked.Increment(ref desktopEpoch);
            if (!switching || desktopId == Guid.Empty || GetProp(Handle, Marker) != cookie) break;
            Thread.Sleep(15);
        } while (Environment.TickCount64 < until);
        inputBlocked = true;
        throw new UnauthorizedAccessException();
    }

    // Called only with the shared input seat held, never on open or reconnect.
    public bool Activate()
    {
        var location = Validate();
        if (!location.Inactive) return true;
        if (!VirtualDesktopSwitch.TrySwitch(desktopId)) return false;
        long until = Environment.TickCount64 + 2000;
        do
        {
            if (!Validate().Inactive) return true;
            Thread.Sleep(15);
        } while (Environment.TickCount64 < until);
        return false;
    }

    internal static string Label(string text, int limit)
    {
        var label = new StringBuilder(Math.Min(text.Length, limit));
        foreach (var rune in text.EnumerateRunes())
        {
            if (label.Length + rune.Utf16SequenceLength > limit) break;
            if (Rune.IsControl(rune) || rune.Value is 0x2028 or 0x2029) label.Append(' ');
            else label.Append(rune);
        }
        return label.ToString().Trim();
    }

    // A minimized match may be restored on an explicit launch, never listed or
    // captured while minimized. Avoid choosing between multiple minimized windows.
    internal static bool Reuse(StartApp app, SecurityIdentifier user)
    {
        nint restore = 0;
        foreach (var hwnd in Desktop.Windows())
        {
            try
            {
                if (!Eligible(hwnd) || Desktop.AppCandidate(hwnd, user, out _) is not { } owner
                    || !AppWindow.Matches(app, hwnd, owner.Pid, owner.Started)) continue;
                if (!IsIconic(hwnd)) return true;
                if (restore != 0) throw new InvalidOperationException("Restore the intended window in Windows.");
                restore = hwnd;
            }
            catch (Exception e) when (e is ArgumentException or Win32Exception) { }
        }
        if (restore == 0) return false;
        Desktop.RequireInteractive();
        if (!Eligible(restore) || Desktop.AppCandidate(restore, user, out _) is not { } match
            || !AppWindow.Matches(app, restore, match.Pid, match.Started))
            throw new UnauthorizedAccessException();
        if (IsIconic(restore)) ShowWindowAsync(restore, 9); // SW_RESTORE
        return true;
    }

    public static void List(Stream pipe, SecurityIdentifier user, StartApp? filter = null)
    {
        Desktop.RequireInteractive();
        using var result = new MemoryStream();
        result.WriteByte((byte)'[');
        var title = new StringBuilder(513);
        int count = 0;
        lock (Listed)
        {
            foreach (var hwnd in Desktop.Windows())
            {
                try
                {
                    if (!Shareable(hwnd) || Desktop.AppCandidate(hwnd, user, out var location) is not { } owner) continue;
                    if (filter != null && !AppWindow.Matches(filter, hwnd, owner.Pid, owner.Started)) continue;
                    string app = Label(owner.App, 160);
                    if (app.Length == 0) continue;
                    if (Listed.TryGetValue(hwnd, out var target)
                        && (target.Expired || !WindowPolicy.SameSelection(target.desktopId, location.Id,
                            target.owner, owner, target.cookie, GetProp(hwnd, Marker))))
                    {
                        target.Invalidate();
                        target = null;
                    }
                    if (target == null)
                    {
                        if (Listed.Count >= 512) break;
                        target = new WindowTarget(hwnd, user, owner, location);
                        if (!SetProp(hwnd, Marker, target.cookie)) continue;
                        Listed.Add(hwnd, target);
                        if (Listed.Count == 1) Expiry.Change(1000, 1000);
                    }
                    GetWindowText(hwnd, title.Clear(), title.Capacity);
                    // The HWND may have changed hands before SetProp attached our marker.
                    if (!target.Selected(out location, out bool switching))
                    {
                        if (!switching) target.Invalidate();
                        continue;
                    }
                    // Keep the strict three-field inventory readable by existing receivers.
                    if (location.Inactive) title.Insert(0, $"[Desktop {location.Number}] ");
                    var item = JsonSerializer.SerializeToUtf8Bytes(new { target.id, app, title = Label(title.ToString(), 512) });
                    if (result.Length + item.Length + 3 > 65536) break;
                    if (target.deadline != long.MaxValue) target.deadline = Environment.TickCount64 + 120000;
                    if (count != 0) result.WriteByte((byte)',');
                    result.Write(item);
                    if (++count == 128) break;
                }
                catch (Exception ex) when (ex is ArgumentException or InvalidOperationException or Win32Exception or UnauthorizedAccessException)
                { /* A window disappeared during enumeration. */ }
            }
        }
        result.Write("]\n"u8);
        Desktop.RequireInteractive();
        pipe.Write(result.GetBuffer(), 0, (int)result.Length);
    }

    public static WindowTarget Acquire(string id)
    {
        lock (Listed)
        {
            foreach (var target in Listed.Values)
            {
                if (target.id != id || target.connected || target.Expired) continue;
                target.Validate();
                target.inputBlocked = false;
                target.connected = true;
                return target;
            }
            throw new UnauthorizedAccessException();
        }
    }

    private static void Expire()
    {
        lock (Listed)
        {
            bool available = Desktop.Unlocked();
            foreach (var target in Listed.Values)
                if (!available || target.Expired
                    || GetProp(target.Handle, Marker) != target.cookie || !Shareable(target.Handle))
                    target.Invalidate();
        }
    }

    private void Invalidate()
    {
        revoked = true; // Removing a foreign window property can fail; never rely on it for revocation.
        Listed.Remove(Handle);
        if (GetProp(Handle, Marker) == cookie) RemoveProp(Handle, Marker);
        if (Listed.Count == 0) Expiry.Change(Timeout.Infinite, Timeout.Infinite);
    }

    // Hiding a viewer drops its entire transport. Keep a proven selection,
    // not a capture session, until the original HWND or unlocked desktop dies.
    public void Presented()
    {
        lock (Listed) deadline = long.MaxValue;
    }

    public void Dispose()
    {
        lock (Listed) connected = false;
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern unsafe int GetClassName(nint hwnd, char* name, int max);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetWindowText(nint hwnd, StringBuilder text, int max);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] internal static extern bool SetProp(nint hwnd, string name, nint value);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] internal static extern nint GetProp(nint hwnd, string name);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] internal static extern nint RemoveProp(nint hwnd, string name);
    [DllImport("user32.dll")] private static extern nint GetDesktopWindow();
    [DllImport("user32.dll")] private static extern nint GetShellWindow();
    [DllImport("user32.dll")] private static extern nint GetWindow(nint hwnd, int command);
    [DllImport("user32.dll")] private static extern int GetWindowLongW(nint hwnd, int index);
    [DllImport("user32.dll")] private static extern bool IsIconic(nint hwnd);
    [DllImport("user32.dll")] private static extern bool ShowWindowAsync(nint hwnd, int command);
    [DllImport("user32.dll")] private static extern bool GetWindowDisplayAffinity(nint hwnd, out uint affinity);
}
