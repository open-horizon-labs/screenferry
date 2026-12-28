using System;
using System.Runtime.InteropServices;
using static Screenferry.VideoCom;

namespace Screenferry;

internal static unsafe class VirtualDesktopSwitch
{
    // The shell reused this IID across a vtable change in 24H2. Restrict the
    // layout to recent builds; never probe slots or fall back to another IID.
    // https://github.com/Ciantic/VirtualDesktopAccessor/blob/ceb648849d/src/interfaces.rs#L488-L541
    public static bool TrySwitch(Guid id)
    {
        if (id == Guid.Empty || !OperatingSystem.IsWindows() ||
            Environment.OSVersion.Version.Build is not (26200 or 26300)) return false;
        if (CoInitializeEx(0, 0) < 0) return false; // MTA, before WGC initializes WinRT
        nint provider = 0, manager = 0, desktop = 0;
        try
        {
            Guid shell = new("C2F03A33-21F5-47FA-B4BB-156362A2F239");
            Guid serviceProvider = new("6D5140C1-7436-11CE-8034-00AA006009FA");
            const int LocalServer = 4;
            if (CoCreateInstance(&shell, 0, LocalServer, &serviceProvider, out provider) != 0 || provider == 0)
                return false;

            Guid service = new("C5E0CDCA-7B6E-41B2-9FC4-D93975CC467B");
            Guid managerIid = new("53F5CA0B-158F-4124-900C-057158060B27");
            var queryService = (delegate* unmanaged[Stdcall]<nint, Guid*, Guid*, nint*, int>)Method(provider, 3);
            if (queryService(provider, &service, &managerIid, &manager) != 0 || manager == 0) return false;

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
            Release(ref provider);
            CoUninitialize();
        }
    }

    [DllImport("ole32.dll")] private static extern int CoInitializeEx(nint reserved, int flags);
    [DllImport("ole32.dll")] private static extern void CoUninitialize();
    [DllImport("ole32.dll")] private static extern int CoCreateInstance(Guid* clsid, nint outer, int context, Guid* iid, out nint instance);
}
