using System;
using System.Runtime.InteropServices;

namespace Screenferry;

// The broker also builds offline, without projections for the Windows SDK. Only
// use these ABI calls on the MTA capture thread. Every returned interface is owned.
internal static unsafe class VideoCom
{
    public static void* Method(nint instance, int slot) => (*(void***)instance)[slot];
    public static void Check(int status) => Marshal.ThrowExceptionForHR(status);

    public static nint Query(nint instance, Guid iid)
    {
        nint result;
        Check(((delegate* unmanaged[Stdcall]<nint, Guid*, nint*, int>)Method(instance, 0))(instance, &iid, &result));
        return result;
    }

    public static void Release(ref nint instance)
    {
        if (instance == 0) return;
        ((delegate* unmanaged[Stdcall]<nint, uint>)Method(instance, 2))(instance);
        instance = 0;
    }

    public static void Close(ref nint instance)
    {
        if (instance == 0) return;
        // Windows.Foundation.IClosable, including a borrowed frame from the pool.
        nint closable = Query(instance, new("30d5a829-7fa4-4026-83bb-d75bae4ea99e"));
        ((delegate* unmanaged[Stdcall]<nint, int>)Method(closable, 6))(closable);
        Release(ref closable);
        Release(ref instance);
    }
}
