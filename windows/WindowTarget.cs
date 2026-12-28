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
    private VirtualDesktop destination;
    private long deadline;
    private bool connected;
    private volatile bool revoked;
    private bool Expired => !connected && deadline <= Environment.TickCount64;
    public nint Handle { get; }
    public int Pid => owner.Pid;
    internal Microsoft.Win32.SafeHandles.SafeProcessHandle? OpenRenderer(int pid) =>
        Desktop.OpenRenderer(pid, user, owner.Pid, owner.Started);
    public uint ThreadId => owner.ThreadId;

    private WindowTarget(nint hwnd, SecurityIdentifier user, (int, uint, long, string) owner, VirtualDesktop destination)
    {
        this.destination = destination;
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

    private bool Selected()
    {
        if (revoked || !Shareable(Handle)) return false;
        var current = Desktop.AppCandidate(Handle, user, out var location);
        return destination == location && WindowPolicy.SameWindow(owner, current, cookie, GetProp(Handle, Marker));
    }

    public void Validate()
    {
        if (revoked || !Desktop.Unlocked() || !Shareable(Handle)
            || !WindowPolicy.SameWindow(owner, Desktop.Owner(Handle, user), cookie, GetProp(Handle, Marker)))
            throw new UnauthorizedAccessException();
    }

    // A selection issued for an active window must never start switching desktops
    // on reconnect. An inactive selection authorizes only the advertised destination.
    private void Activate()
    {
        if (destination == default) return;
        if (!Desktop.Unlocked() || !Selected() || !VirtualDesktopSwitch.TrySwitch(destination.Id))
            throw new UnauthorizedAccessException();

        long until = Environment.TickCount64 + 2000;
        do
        {
            if (!Desktop.Unlocked() || !Shareable(Handle) || GetProp(Handle, Marker) != cookie)
                throw new UnauthorizedAccessException();
            if (destination.IsCurrent(Handle) && Desktop.Owner(Handle, user) != null)
            {
                destination = default;
                return;
            }
            Thread.Sleep(25);
        } while (Environment.TickCount64 < until);
        throw new TimeoutException();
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
                        && (target.Expired || target.destination != location
                            || !WindowPolicy.SameWindow(target.owner, owner, target.cookie, GetProp(hwnd, Marker))))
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
                    if (!target.Selected())
                    {
                        target.Invalidate();
                        continue;
                    }
                    // Keep the strict three-field inventory readable by existing receivers.
                    if (location != default) title.Insert(0, $"[Switch to desktop {location.Number}] ");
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

    public static WindowTarget Acquire(string id, out bool switched)
    {
        lock (Listed)
        {
            foreach (var target in Listed.Values)
            {
                if (target.id != id || target.connected || target.Expired) continue;
                switched = target.destination != default;
                target.Activate();
                target.Validate();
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
