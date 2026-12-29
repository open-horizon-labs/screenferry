using System;
using System.Drawing;

namespace Screenferry;

// One per ACCESS1 connection. Even a rejected click spends the latest token.
internal sealed class ScreenshotTicket
{
    private (string Token, string Window, System.Drawing.Rectangle Bounds)? latest;

    public string Issue(string window, System.Drawing.Rectangle bounds, bool active)
    {
        string token = Guid.NewGuid().ToString("N");
        latest = active ? (token, window, bounds) : null;
        return token;
    }

    public void Clear() => latest = null;

    public System.Drawing.Rectangle Take(string token, string window, int x, int y)
    {
        var shot = latest;
        Clear();
        if (shot is not { } s || s.Token != token || s.Window != window
            || !WindowPolicy.InClient(x, y, s.Bounds.Width, s.Bounds.Height))
            throw new InvalidOperationException();
        return s.Bounds;
    }
}

// Only the expensive proof travels between records. Every dispatch still
// needs a live selection and a fresh observation of the actual recipient.
internal readonly record struct InputFocus(nint Foreground, nint Focus, int DesktopEpoch);

internal interface IInputSeat
{
    bool Activate();
    InputFocus? Observe(bool keyboard, bool acquiring);
    bool Validate();
    bool Live();
}

internal sealed class InputRoute
{
    private InputFocus? authorized;

    public void Reset() => authorized = null;

    public bool Prepare(IInputSeat seat, bool deliberate, bool keyboard)
    {
        if (authorized is { } current && seat.Observe(keyboard, false) == current) return true;
        Reset();
        if (deliberate && !seat.Activate()) return false;
        if (seat.Observe(keyboard, true) is not { } focus || !seat.Validate()) return false;
        authorized = focus;
        return true;
    }

    // Only reuse a grant on the same desktop. Observe verifies the
    // foreground queue and renderer without trying to switch focus.
    public bool CanType(IInputSeat seat) =>
        authorized is { } grant && seat.Observe(keyboard: true, acquiring: false) is { } focus
        && focus.DesktopEpoch == grant.DesktopEpoch;

    public bool CanDispatch(IInputSeat seat, bool keyboard)
    {
        if (authorized is { } focus && seat.Live() && seat.Observe(keyboard, false) == focus) return true;
        Reset();
        return false;
    }
}

// A token can restore only the minimized window it advertised. Once the
// window is seen open, even an interrupted first attach cannot restore it again.
internal struct WindowSelection(bool minimized)
{
    private bool restorePending = minimized;
    private long deadline;

    public readonly bool Expired(long now) => deadline <= now;

    public void Listed(long now)
    {
        if (deadline != long.MaxValue) deadline = now + 120000;
    }

    public void Presented() => deadline = long.MaxValue;

    public bool Retain(bool iconic)
    {
        if (!iconic) restorePending = false;
        return !iconic || restorePending;
    }

    public bool TakeRestore(bool iconic, bool requested)
    {
        if (iconic && (!requested || !restorePending || deadline == long.MaxValue))
            throw new UnauthorizedAccessException();
        restorePending = false;
        return iconic;
    }
}

// Fit is an addressed window operation, never a pointer or focus event.
internal readonly record struct WindowFit(int Width, int Height, bool Oversize = false)
{
    private const int MinWidth = 320, MinHeight = 240;

    public static WindowFit? Decode(int mask, int x, int y, int value)
    {
        // X must be tagged; only Y's high bit opts into off-screen pixels.
        int width = x ^ 0x8000, height = y & ~0x8000;
        return mask is 2 or 3 && value == 2 && ((width | height) & 1) == 0
            && width is >= MinWidth and <= WindowNv12.MaxWidth && height is >= MinHeight and <= WindowNv12.MaxHeight
            ? new WindowFit(width, height, (y & 0x8000) != 0) : null;
    }

    // Match the full-screen session, not fixed dialogs or the launcher.
    public static bool IsHorizonSession(int style, string application) =>
        style == 0x16020000 // VISIBLE | CLIPSIBLINGS | CLIPCHILDREN | MINIMIZEBOX
        && string.Equals(application, "horizon-client", StringComparison.OrdinalIgnoreCase);

    // Only the shallow, top-centred connection bar can join the session.
    // Do not include a launcher, dialog or a partial bar outside the input map.
    internal static bool Toolbar(Rectangle frame, Rectangle bar) =>
        bar.Height is >= 16 and <= 160 && bar.Width >= 8 * bar.Height &&
        bar.Top == frame.Top && frame.Contains(bar) &&
        Math.Abs((bar.Left - frame.Left) * 2 - (frame.Width - bar.Width)) <= 2;

    public static bool Resizable(int style, int buttons, string application, out bool borderless)
    {
        borderless = IsHorizonSession(style, application);
        const int thickFrame = 0x40000, disabled = 0x08000000, child = 0x40000000;
        return buttons == 0 && (borderless || (style & (thickFrame | disabled | child)) == thickFrame);
    }

    // Stay within the app frame's pixel budget. SendInput cannot reach
    // off-screen WGC pixels, so unless explicitly requested, also stay inside
    // the work area. Both retain aspect down to the minima.
    public WindowFit? Constrain(Rectangle work, string? application = null)
    {
        // VDI renderers can stop at the monitor size while the outer HWND
        // keeps growing. Scale the reachable window in the viewer instead:
        // its entire image then uses the same transform as pointer input.
        bool embeddedDesktop = string.Equals(application, "WorkSpacesPersonal", StringComparison.OrdinalIgnoreCase)
            || string.Equals(application, "horizon-client", StringComparison.OrdinalIgnoreCase);
        double scale = WindowNv12.LimitScale(Width, Height);
        var limited = scale < 1
            ? this with { Width = (int)(Width * scale) & ~1, Height = (int)(Height * scale) & ~1 }
            : this;
        if (Oversize && !embeddedDesktop) return work.Width > 0 && work.Height > 0 ? limited : null;
        if (work.Width < MinWidth || work.Height < MinHeight) return null;
        int width = Math.Min(limited.Width, work.Width), height = Math.Min(limited.Height, work.Height);
        return new WindowFit(Math.Max(MinWidth, Math.Min(width, limited.Width * height / limited.Height) & ~1),
            Math.Max(MinHeight, Math.Min(height, limited.Height * width / limited.Width) & ~1));
    }

    public bool Fills(Rectangle work) => Width == (work.Width & ~1) && Height == (work.Height & ~1);

    // SetWindowPos takes the outer rectangle, including invisible resize
    // borders. WGC and pointer mapping both use DWM's visible rectangle.
    public Rectangle? Place(Rectangle work, Rectangle outer, Rectangle frame, bool borderless = false)
    {
        if (frame.Width <= 0 || frame.Height <= 0 || !outer.Contains(frame)) return null;
        // Horizon anchors its owned toolbar to the monitor's top center,
        // not the resized session. Keep that strip inside the visible frame.
        // Other apps retain their origin, overflowing only right/bottom.
        int left = borderless ? work.Left + (work.Width - Width) / 2
            : Math.Clamp(frame.Left, work.Left, Math.Max(work.Left, work.Right - Width));
        int top = borderless ? work.Top
            : Math.Clamp(frame.Top, work.Top, Math.Max(work.Top, work.Bottom - Height));
        return new Rectangle(left - (frame.Left - outer.Left), top - (frame.Top - outer.Top),
            Width + outer.Width - frame.Width, Height + outer.Height - frame.Height);
    }
}

internal enum WindowMatch { Rejected, AwaitDesktop, Verified }

// Decisions over snapshots, independent of Win32 and the interactive desktop.
internal static class WindowPolicy
{
    // The private pipe still carries one ASCII digit. An older broker will
    // reject the flagged masks rather than silently accepting a different role.
    public const int RestoreFlag = 4;

    public static bool DecodeMask(byte encoded, out int mask, out bool restore)
    {
        int value = encoded - '0';
        mask = value & 3;
        restore = (value & RestoreFlag) != 0;
        return value is >= 0 and <= 7 and not RestoreFlag;
    }

    public static void PrefixTitle(System.Text.StringBuilder title, int desktop, bool minimized)
    {
        if (minimized) title.Insert(0, "[Minimized] ");
        if (desktop != 0) title.Insert(0, $"[Desktop {desktop}] ");
    }

    public static bool InactiveDesktop(int cloak, bool onCurrent, Guid windowDesktop,
        Guid currentDesktop, ReadOnlySpan<byte> desktopIds)
    {
        const int DwmCloakedShell = 2;
        const int GuidBytes = 16;
        const int MaxDesktops = 256; // Bound the duplicate scan over Explorer's packed GUIDs.

        if (cloak != DwmCloakedShell || onCurrent || windowDesktop == Guid.Empty
            || currentDesktop == Guid.Empty || windowDesktop == currentDesktop
            || desktopIds.Length < 2 * GuidBytes || desktopIds.Length > MaxDesktops * GuidBytes
            || desktopIds.Length % GuidBytes != 0)
            return false;

        bool windowListed = false, currentListed = false;
        for (int offset = 0; offset < desktopIds.Length; offset += GuidBytes)
        {
            var entry = desktopIds.Slice(offset, GuidBytes);
            var id = new Guid(entry);
            if (id == Guid.Empty) return false;

            for (int previous = 0; previous < offset; previous += GuidBytes)
                if (entry.SequenceEqual(desktopIds.Slice(previous, GuidBytes))) return false;

            windowListed |= id == windowDesktop;
            currentListed |= id == currentDesktop;
        }
        return windowListed && currentListed;
    }

    // Packaged apps may share a host. An unpackaged launcher may instead
    // hand off to a native client with the same AUMID under its install root.
    public static bool SameApplication(string? appId, string? executable, string? windowId, string? image)
    {
        bool sameId = !string.IsNullOrEmpty(appId) && string.Equals(appId, windowId, StringComparison.OrdinalIgnoreCase);
        if (executable == null) return sameId;
        if (image == null || (!string.IsNullOrEmpty(windowId) && appId != null && !sameId)) return false;
        if (string.Equals(image, executable, StringComparison.OrdinalIgnoreCase)) return true;
        int separator = executable.LastIndexOf('\\');
        return sameId && separator > 2 && image.AsSpan().StartsWith(executable.AsSpan(0, separator + 1),
            StringComparison.OrdinalIgnoreCase);
    }

    // Visibility and ordinal are not part of a window's identity. Moving a
    // window to a different desktop, however, requires a fresh selection.
    public static WindowMatch MatchSelection(Guid selected, Guid observed,
        (int Pid, uint ThreadId, long Started, string App) expected,
        (int Pid, uint ThreadId, long Started, string App)? current, nint cookie, nint marker)
    {
        if (!SameWindow(expected, current, cookie, marker)) return WindowMatch.Rejected;
        if (selected == observed) return WindowMatch.Verified;
        // A renderer rebuild can hide the HWND between IsWindowVisible and
        // the desktop lookup. Missing identity is not permission to switch.
        return observed == Guid.Empty ? WindowMatch.AwaitDesktop : WindowMatch.Rejected;
    }

    public static bool PinnedOwner((int Pid, uint ThreadId, long Started, string App) owner,
        bool connected, bool processAlive, int pid, uint thread, nint cookie, nint marker) =>
        connected && processAlive && thread != 0 && thread == owner.ThreadId && pid == owner.Pid
        && cookie != 0 && marker == cookie;

    // Only the gateway emits FAST, after an acknowledged APPS3 takeover.
    public static bool ClaimRequest(int mask, int x, int y, int steps) =>
        mask is 1 or 2 or 3 && x == 0x4641 && y == 0x5354 && steps == 3;

    // The batch admits tags only after SFCK. Unlike legacy clicks, they
    // cannot implicitly take the seat before a FAST claim or after handoff.
    public static bool AllowPointerRecord(int mask, int action, int steps, bool explicitControl, bool active) =>
        mask is 2 or 3 && (!explicitControl || active) && (steps == 0 || action is 3 or 10
            || (action is 1 or 8 && steps > 0 && explicitControl));

    public static bool TakesPointerFocus(int action, int steps) =>
        action is 1 or 8 || (action is 3 or 10 && steps != 0);

    public static bool SameWindow((int Pid, uint ThreadId, long Started, string App) expected,
        (int Pid, uint ThreadId, long Started, string App)? current, nint cookie, nint marker) =>
        current == expected && marker == cookie;

    // A window property dies with its HWND, so a recycled handle carries none. Reuse an
    // existing cookie: replacing it would revoke another session's selection. 0 = unmarkable.
    public static nint Pin(nint marker, nint fresh, Func<nint, bool> mark) =>
        marker != 0 ? marker : mark(fresh) ? fresh : 0;

    // Only a fresh hit-test or the separately validated root needs no child marker.
    public static bool CanAddress(nint target, int pid, nint root, int recipientPid, nint? retainedMarker) =>
        root == target && recipientPid == pid && (retainedMarker == null || retainedMarker == 1);

    public static bool InClient(int x, int y, int width, int height) =>
        x >= 0 && y >= 0 && x < width && y < height;

    // A second top-level window in the same process may be an entirely different session.
    public static bool OwnsWindow(nint target, int targetPid, nint root, nint rootOwner, int recipientPid,
        bool verifiedRenderer, bool verifiedToolbar = false) =>
        target != 0 && root != 0 && targetPid > 0 && recipientPid > 0 &&
        (targetPid == recipientPid
            ? root == target || rootOwner == target || (rootOwner == root && verifiedToolbar)
            : root == target && verifiedRenderer);

    // Only a direct child from the same protected installation can supply a
    // cross-process input surface. Never authorize by executable name alone.
    public static bool Renderer(int targetPid, nint parentPid, long targetStart, long childStart,
        string programFiles, string targetImage, string childImage)
    {
        int directory = targetImage.LastIndexOf('\\');
        return targetPid > 0 && parentPid == targetPid && childStart >= targetStart
            && programFiles.Length > 0 && directory > programFiles.Length
            && targetImage.StartsWith(programFiles, StringComparison.OrdinalIgnoreCase)
            && targetImage[programFiles.Length] == '\\' && childImage.LastIndexOf('\\') == directory
            && targetImage.AsSpan(0, directory).Equals(childImage.AsSpan(0, directory), StringComparison.OrdinalIgnoreCase);
    }

    public static (int X, int Y) TargetPoint(int left, int top, int right, int bottom, int x, int y)
    {
        if (right <= left || bottom <= top || x is < 0 or > 65535 || y is < 0 or > 65535)
            throw new ArgumentOutOfRangeException();
        int px = left + (int)((x * (long)(right - left - 1) + 32767) / 65535);
        int py = top + (int)((y * (long)(bottom - top - 1) + 32767) / 65535);
        return (px, py);
    }

    public static int NormalizeDesktop(int pos, int origin, int span)
    {
        if (span <= 0) throw new ArgumentOutOfRangeException(nameof(span));
        int offset = Math.Clamp(pos - origin, 0, span - 1);
        return (int)(((2L * offset + 1) * 65536) / (2L * span));
    }

    // Bare hover never steals focus or touches another window; clicks and wheel
    // require both foreground ownership and an unoccluded point on the target PID.
    public static bool AllowPointer(int action, int buttons, bool foregroundOwned, bool pointOwned,
        bool captured = false) => action switch
    {
        2 => (buttons & 1) != 0,
        9 => (buttons & 2) != 0,
        0 => foregroundOwned && (pointOwned || (buttons != 0 && captured)),
        1 or 8 or 3 or 10 => foregroundOwned && pointOwned,
        _ => false,
    };
}
