using System;
using System.IO;
using System.Runtime.InteropServices;
using Microsoft.Win32;

namespace Screenferry;

// A number is only for display. The GUID stays fixed as desktops change order
// or become current. An unidentifiable visible window is current-only.
internal readonly record struct VirtualDesktop(Guid Id, int Number)
{
    public const int ShellCloak = 2;
    private const string Desktops = @"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops";

    public bool Inactive => Number != 0;

    // Reuse the COM proxy on its own apartment, never the desktop answer.
    [ThreadStatic] private static IVirtualDesktopManager? manager;

    public static bool TryVisible(nint hwnd, out VirtualDesktop location)
    {
        // Preserve current-only sharing on systems without the COM service.
        bool known = Location(hwnd, out var id, out bool current);
        location = known ? new(id, 0) : default;
        return !known || current;
    }

    public static bool TryInactive(nint hwnd, int cloak, out VirtualDesktop destination)
    {
        destination = default;
        if (cloak != ShellCloak || !Location(hwnd, out var id, out bool current)) return false;
        try
        {
            using var key = Registry.CurrentUser.OpenSubKey(Desktops);
            if (key?.GetValue("CurrentVirtualDesktop") is not byte[] { Length: 16 } active
                || key.GetValue("VirtualDesktopIDs") is not byte[] ids
                || !WindowPolicy.InactiveDesktop(cloak, current, id, new Guid(active), ids)) return false;
            destination = new VirtualDesktop(id, MemoryMarshal.Cast<byte, Guid>(ids.AsSpan()).IndexOf(id) + 1);
            return true;
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException or System.Security.SecurityException)
        {
            return false;
        }
    }

    private static bool Location(nint hwnd, out Guid id, out bool current)
    {
        id = default;
        current = false;
        try
        {
            manager ??= (IVirtualDesktopManager)new Manager();
            if (manager.IsWindowOnCurrentVirtualDesktop(hwnd, out current) == 0
                && manager.GetWindowDesktopId(hwnd, out id) == 0) return true;
        }
        catch (Exception e) when (e is COMException or InvalidCastException or UnauthorizedAccessException)
        {
            // Explorer may have restarted. Reconnect on the next observation.
        }
        manager = null;
        return false;
    }

    [ComImport, Guid("AA509086-5CA9-4C25-8F95-589D3C07B48A")]
    private class Manager { }

    [ComImport, Guid("A5CD92FF-29BE-454C-8D04-D82879FB3F1B"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IVirtualDesktopManager
    {
        [PreserveSig] int IsWindowOnCurrentVirtualDesktop(nint hwnd, [MarshalAs(UnmanagedType.Bool)] out bool current);
        [PreserveSig] int GetWindowDesktopId(nint hwnd, out Guid desktop);
    }
}
