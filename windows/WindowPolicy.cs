using System;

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

// Decisions over snapshots, independent of Win32 and the interactive desktop.
internal static class WindowPolicy
{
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
}
