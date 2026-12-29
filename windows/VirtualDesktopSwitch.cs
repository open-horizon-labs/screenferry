using System;
using System.Runtime.InteropServices;
using static Screenferry.VideoCom;

namespace Screenferry;

internal static unsafe class VirtualDesktopSwitch
{
    // The shell reused this IID across a vtable change in 24H2. Restrict the
    // layout to recent builds; never probe slots or fall back to another IID.
    // https://github.com/Ciantic/VirtualDesktopAccessor/blob/ceb648849d/src/interfaces.rs#L488-L541
    private static bool InitializeShell() => OperatingSystem.IsWindows() &&
        Environment.OSVersion.Version.Build is 26200 or 26300 && CoInitializeEx(0, 0) >= 0;

    private static nint Service(Guid service, Guid iid)
    {
        Guid shell = new("C2F03A33-21F5-47FA-B4BB-156362A2F239");
        Guid serviceProvider = new("6D5140C1-7436-11CE-8034-00AA006009FA");
        const int LocalServer = 4;
        if (CoCreateInstance(&shell, 0, LocalServer, &serviceProvider, out var provider) != 0 || provider == 0)
            return 0;
        try
        {
            nint result = 0;
            var query = (delegate* unmanaged[Stdcall]<nint, Guid*, Guid*, nint*, int>)Method(provider, 3);
            return query(provider, &service, &iid, &result) == 0 ? result : 0;
        }
        finally { Release(ref provider); }
    }

    // Search can keep foreground ownership even after the requested desktop
    // is current. Ask the shell to select the exact app view, not a process,
    // title, taskbar group or a simulated click. SwitchTo is asynchronous.
    // https://github.com/Ciantic/VirtualDesktopAccessor/blob/ceb648849d/src/interfaces.rs#L261-L278
    // https://github.com/Ciantic/VirtualDesktopAccessor/blob/ceb648849d/src/interfaces.rs#L377-L393
    public static bool TryActivate(nint hwnd, IInputSeat seat)
    {
        if (!seat.Live() || !InitializeShell()) return false;
        nint collection = 0, view = 0;
        try
        {
            Guid iid = new("1841C6D7-4F9D-42C0-AF41-8747538F10E5");
            collection = Service(iid, iid);
            if (collection == 0) return false;
            var getView = (delegate* unmanaged[Stdcall]<nint, nint, nint*, int>)Method(collection, 6);
            if (getView(collection, hwnd, &view) != 0 || view == 0) return false;
            var thumbnail = (delegate* unmanaged[Stdcall]<nint, nint*, int>)Method(view, 9);
            nint actual = 0;
            if (thumbnail(view, &actual) != 0 || actual != hwnd || !seat.Live()) return false;
            var switchTo = (delegate* unmanaged[Stdcall]<nint, int>)Method(view, 7);
            return switchTo(view) == 0;
        }
        finally
        {
            Release(ref view);
            Release(ref collection);
            CoUninitialize();
        }
    }

    public static bool TrySwitch(Guid id)
    {
        if (id == Guid.Empty || !InitializeShell()) return false;
        nint manager = 0, desktop = 0;
        try
        {
            manager = Service(new("C5E0CDCA-7B6E-41B2-9FC4-D93975CC467B"), new("53F5CA0B-158F-4124-900C-057158060B27"));
            if (manager == 0) return false;

            var findDesktop = (delegate* unmanaged[Stdcall]<nint, Guid*, nint*, int>)Method(manager, 14);
            if (findDesktop(manager, &id, &desktop) != 0 || desktop == 0) return false;
            var getId = (delegate* unmanaged[Stdcall]<nint, Guid*, int>)Method(desktop, 4);
            Guid actual = default;
            if (getId(desktop, &actual) != 0 || actual != id) return false;

            // Slot 10 also moves the foreground window. Only request the switch;
            // the caller must still verify the target window after the transition.
            var switchDesktop = (delegate* unmanaged[Stdcall]<nint, nint, int>)Method(manager, 9);
            return switchDesktop(manager, desktop) == 0;
        }
        finally
        {
            Release(ref desktop);
            Release(ref manager);
            CoUninitialize();
        }
    }

    [DllImport("ole32.dll")] private static extern int CoInitializeEx(nint reserved, int flags);
    [DllImport("ole32.dll")] private static extern void CoUninitialize();
    [DllImport("ole32.dll")] private static extern int CoCreateInstance(Guid* clsid, nint outer, int context, Guid* iid, out nint instance);
}
