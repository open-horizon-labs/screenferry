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
    private const int SwShowNoActivate = 4;
    private static readonly string Marker = "Screenferry." + Guid.NewGuid().ToString("N");
    private static readonly Dictionary<nint, WindowTarget> Listed = new();
    private static readonly Timer Expiry = new(_ => Expire(), null, Timeout.Infinite, Timeout.Infinite);
    private readonly string id = Guid.NewGuid().ToString("N");
    private readonly nint cookie = RandomNumberGenerator.GetInt32(1, int.MaxValue);
    private readonly SecurityIdentifier user;
    private readonly (int Pid, uint ThreadId, long Started, string App) owner;
    private readonly Guid desktopId;
    private WindowSelection selection;
    private volatile bool connected, revoked, inputBlocked;
    private int desktopEpoch;
    private bool Expired => !connected && selection.Expired(Environment.TickCount64);
    public nint Handle { get; }
    internal bool Minimized => IsIconic(Handle);
    public int Pid => owner.Pid;
    internal string Application => owner.App;
    internal bool IsHorizonSession => WindowFit.IsHorizonSession(GetWindowLongW(Handle, -16), Application);
    internal Microsoft.Win32.SafeHandles.SafeProcessHandle? OpenRenderer(int pid) =>
        Desktop.OpenRenderer(pid, user, owner.Pid, owner.Started);
    public uint ThreadId => owner.ThreadId;
    internal int DesktopEpoch => Volatile.Read(ref desktopEpoch);
    // One handle per live attachment. Capture and input both finish before
    // the attachment is disposed and an inventory token can be reused.
    internal Microsoft.Win32.SafeHandles.SafeProcessHandle Process { get; private set; } = null!;

    internal bool Pinned(Microsoft.Win32.SafeHandles.SafeProcessHandle process)
    {
        uint thread = WindowInput.GetWindowThreadProcessId(Handle, out int pid);
        return WindowPolicy.PinnedOwner(owner, connected && !revoked && !inputBlocked && !Minimized,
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
        return Desktop.InputReady() && Desktop.Uncloaked(Handle) && Eligible(Handle)
            && Desktop.GetAncestor(Handle, 2) == Handle && Pinned(process);
    }

    private WindowTarget(nint hwnd, SecurityIdentifier user, (int, uint, long, string) owner,
        VirtualDesktop destination, bool minimized)
    {
        desktopId = destination.Id;
        selection = new WindowSelection(minimized);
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

    internal static bool VisiblePopup(nint hwnd) => !IsIconic(hwnd) && Desktop.Uncloaked(hwnd)
        && GetWindowDisplayAffinity(hwnd, out uint affinity) && affinity == 0;

    internal unsafe bool ToolbarBounds(nint hwnd, out System.Drawing.Rectangle frame, out System.Drawing.Rectangle bar)
    {
        frame = bar = default;
        if (GetWindow(hwnd, 4) != Handle || !IsHorizonSession || !VisiblePopup(hwnd)
            || WindowInput.GetWindowThreadProcessId(hwnd, out int pid) == 0 || pid != Pid
            || Desktop.GetAncestor(hwnd, 2) != hwnd) return false;
        char* name = stackalloc char[256];
        int length = GetClassName(hwnd, name, 256);
        if (length <= 0 || !new ReadOnlySpan<char>(name, length).StartsWith("Avalonia-")
            || WindowInput.DwmGetWindowAttribute(Handle, 9, out var main, sizeof(WindowInput.Rect)) != 0
            || WindowInput.DwmGetWindowAttribute(hwnd, 9, out var popup, sizeof(WindowInput.Rect)) != 0) return false;
        frame = main.Bounds;
        bar = popup.Bounds;
        return WindowFit.Toolbar(frame, bar);
    }

    internal nint FindToolbar()
    {
        if (!IsHorizonSession) return 0;
        nint match = 0;
        foreach (nint hwnd in Desktop.Windows())
        {
            if (!ToolbarBounds(hwnd, out _, out _)) continue;
            if (match != 0) return 0;
            match = hwnd;
        }
        return match;
    }

    // A desktop switch or briefly hidden HWND is not a valid selection.
    // Only Validate waits for a fresh, fully authorized snapshot.
    private bool Selected(out VirtualDesktop location, out bool transitioning)
    {
        location = default;
        transitioning = false;
        if (revoked || !Eligible(Handle)) return false;
        var current = Desktop.AppCandidate(Handle, user, out location, out transitioning);
        var match = WindowPolicy.MatchSelection(desktopId, location.Id, owner, current, cookie, GetProp(Handle, Marker));
        transitioning |= match == WindowMatch.AwaitDesktop;
        return match == WindowMatch.Verified;
    }

    // A tile can be visible locally while its verified HWND belongs to an
    // inactive Windows desktop. Only nonactivating placement uses this proof;
    // keyboard and pointer dispatch still require LiveInput on the active one.
    internal bool FitSelected(out VirtualDesktop location)
    {
        location = default;
        return Desktop.Unlocked() && Selected(out location, out _);
    }

    internal bool CanFit(Microsoft.Win32.SafeHandles.SafeProcessHandle process, int buttons, VirtualDesktop location,
        out bool borderless) =>
        WindowFit.Resizable(GetWindowLongW(Handle, -16), buttons, Application, out borderless) && Desktop.InputReady()
        && Desktop.VisibleOn(Handle, location) && Eligible(Handle) && Desktop.GetAncestor(Handle, 2) == Handle && Pinned(process);

    internal bool RestoreForFit() => ShowWindowAsync(Handle, SwShowNoActivate);

    public VirtualDesktop Validate()
    {
        long until = Environment.TickCount64 + 1000;
        do
        {
            if (revoked || !Desktop.Unlocked()) break;
            if (Selected(out var location, out bool transitioning))
            {
                if (Minimized) break;
                if (location.Inactive) Interlocked.Increment(ref desktopEpoch);
                return location;
            }
            if (!transitioning || Minimized || desktopId == Guid.Empty || GetProp(Handle, Marker) != cookie) break;
            // A renderer can change while the top-level HWND stays the same.
            // Invalidate cached focus before waiting, not after the next input.
            Interlocked.Increment(ref desktopEpoch);
            Thread.Sleep(15);
        } while (Environment.TickCount64 < until);
        inputBlocked = true;
        throw new UnauthorizedAccessException();
    }

    internal void ValidateFrame()
    {
        // Acquire already verified the user, token and process creation time.
        // Keep that process pinned and check the live HWND, not a new process
        // lookup and shell activation on every frame. A desktop change or a
        // transient hide still goes through the full transition policy.
        if (desktopId != Guid.Empty && Desktop.CurrentVirtualDesktop() == desktopId
            && Desktop.InputReady() && Desktop.Uncloaked(Handle) && Eligible(Handle)
            && Desktop.GetAncestor(Handle, 2) == Handle && Pinned(Process)) return;
        Validate();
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
            // The window can be uncloaked before Explorer's active desktop
            // and the input desktop agree. Don't spend the initiating click
            // in that gap: dispatch uses the same live check.
            if (!Validate().Inactive && LiveInput(Process)) return true;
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

    // Caller holds Listed. A newly minimized window needs a new token, not
    // an upgrade of a token already held by a viewer that might reconnect.
    private static WindowTarget? Track(nint hwnd, SecurityIdentifier user,
        (int Pid, uint ThreadId, long Started, string App) owner, VirtualDesktop location, bool minimized)
    {
        if (Listed.TryGetValue(hwnd, out var target))
        {
            if (!target.Expired && target.selection.Retain(minimized))
            {
                var match = WindowPolicy.MatchSelection(target.desktopId, location.Id,
                    target.owner, owner, target.cookie, GetProp(hwnd, Marker));
                if (match == WindowMatch.Verified) return target;
                // Concurrent discovery must not replace a live stream's marker.
                if (match == WindowMatch.AwaitDesktop && target.connected) return null;
            }
            target.Invalidate();
        }
        if (Listed.Count >= 512) return null;
        target = new WindowTarget(hwnd, user, owner, location, minimized);
        if (!SetProp(hwnd, Marker, target.cookie)) return null;
        Listed.Add(hwnd, target);
        if (Listed.Count == 1) Expiry.Change(1000, 1000);
        return target;
    }

    // The explicit Start launch route can reuse a unique minimized match.
    // Never choose between multiple minimized windows on the user's behalf.
    internal static bool Reuse(StartApp app, SecurityIdentifier user)
    {
        WindowTarget? restore = null;
        foreach (var hwnd in Desktop.Windows())
        {
            try
            {
                if (!Eligible(hwnd) || Desktop.AppCandidate(hwnd, user, out var location) is not { } owner
                    || !AppWindow.Matches(app, hwnd, owner.Pid, owner.Started)) continue;
                if (!IsIconic(hwnd)) return true;
                if (restore != null) throw new InvalidOperationException("Restore the intended window in Windows.");
                lock (Listed)
                {
                    restore = Track(hwnd, user, owner, location, true) ?? throw new UnauthorizedAccessException();
                    restore.selection.Listed(Environment.TickCount64);
                }
            }
            catch (Exception e) when (e is ArgumentException or Win32Exception) { }
        }
        if (restore == null) return false;
        lock (Listed)
        {
            if (restore.connected || restore.Expired
                || !AppWindow.Matches(app, restore.Handle, restore.owner.Pid, restore.owner.Started))
                throw new UnauthorizedAccessException();
            restore.Prepare(restore: true);
            return true;
        }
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
                    if (!Eligible(hwnd) || Desktop.AppCandidate(hwnd, user, out var location) is not { } owner) continue;
                    bool minimized = IsIconic(hwnd);
                    if (filter != null && (minimized || !AppWindow.Matches(filter, hwnd, owner.Pid, owner.Started))) continue;
                    string app = Label(owner.App, 160);
                    if (app.Length == 0) continue;
                    var target = Track(hwnd, user, owner, location, minimized);
                    if (target == null) continue;
                    GetWindowText(hwnd, title.Clear(), title.Capacity);
                    // The HWND may have changed hands before SetProp attached our marker.
                    if (!target.Selected(out location, out bool transitioning))
                    {
                        if (!transitioning) target.Invalidate();
                        continue;
                    }
                    minimized = target.Minimized;
                    if (!target.selection.Retain(minimized))
                    {
                        target.Invalidate();
                        continue;
                    }
                    // Keep the strict three-field inventory readable by existing receivers.
                    WindowPolicy.PrefixTitle(title, location.Number, minimized);
                    var item = JsonSerializer.SerializeToUtf8Bytes(new { target.id, app, title = Label(title.ToString(), 512) });
                    if (result.Length + item.Length + 3 > 65536) break;
                    target.selection.Listed(Environment.TickCount64);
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

    // Only an explicit first selection can request this one asynchronous
    // restore. Capture and input always go through the strict Validate path.
    private void Prepare(bool restore)
    {
        if (selection.TakeRestore(Minimized, restore))
        {
            Desktop.RequireInteractive();
            if (desktopId == Guid.Empty || !Selected(out _, out _) || Expired)
                throw new UnauthorizedAccessException();
            if (Minimized && !ShowWindowAsync(Handle, SwShowNoActivate))
                throw new Win32Exception();
            long until = Environment.TickCount64 + 1000;
            while (Minimized)
            {
                if (Environment.TickCount64 >= until || Expired || !Desktop.Unlocked() || GetProp(Handle, Marker) != cookie)
                    throw new UnauthorizedAccessException();
                Thread.Sleep(15);
            }
        }
        Validate();
        if (Expired) throw new UnauthorizedAccessException();
    }

    public static WindowTarget Acquire(string id, bool restore)
    {
        lock (Listed)
        {
            foreach (var target in Listed.Values)
            {
                if (target.id != id || target.connected || target.Expired) continue;
                target.Prepare(restore);
                target.Process = Desktop.PinOwner(target.owner.Pid, target.owner.Started, target.user);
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
                    || GetProp(target.Handle, Marker) != target.cookie || !Eligible(target.Handle)
                    || WindowInput.GetWindowThreadProcessId(target.Handle, out int pid) != target.ThreadId || pid != target.Pid
                    || !target.selection.Retain(target.Minimized))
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
        lock (Listed) selection.Presented();
    }

    public void Dispose()
    {
        lock (Listed)
        {
            connected = false;
            Process.Dispose();
        }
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
