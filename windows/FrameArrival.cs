using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.Marshalling;
using System.Threading;
using static Screenferry.VideoCom;

namespace Screenferry;

// WinRT TypedEventHandler<Direct3D11CaptureFramePool, Object> derives from
// IUnknown, not IInspectable. The sender and arguments are borrowed.
[GeneratedComInterface, Guid("cf226866-ad8d-55c5-904c-917ac198f324")]
internal partial interface IFrameArrived
{
    void Invoke(nint sender, nint args);
}

[GeneratedComInterface, Guid("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90")]
internal partial interface IAgileObject { }

// The free-threaded pool can retain a callback past removal. Its COM reference
// keeps this handler alive, but only the capture thread ever touches the pool.
[GeneratedComClass]
internal sealed unsafe partial class FrameArrival : IFrameArrived, IAgileObject, IDisposable
{
    private readonly Lock gate = new();
    private readonly AutoResetEvent wake;
    private readonly long token;
    private nint pool;
    private int pending;

    public FrameArrival(nint pool, AutoResetEvent wake)
    {
        this.pool = pool;
        this.wake = wake;
        void* handler = ComInterfaceMarshaller<IFrameArrived>.ConvertToUnmanaged(this);
        try
        {
            long registration;
            VideoCom.Check(((delegate* unmanaged[Stdcall]<nint, void*, long*, int>)Method(pool, 8))(
                pool, handler, &registration));
            token = registration;
        }
        finally { ComInterfaceMarshaller<IFrameArrived>.Free(handler); }
    }

    void IFrameArrived.Invoke(nint sender, nint args)
    {
        lock (gate)
        {
            if (pool == 0) return;
            if (pending == 0) wake.Set();
            pending = Math.Min(2, pending + 1);
        }
    }

    // Only a single arrival is eligible for frame-local damage hints. Each
    // pool keeps its own count even when both use the same wake event.
    public int Take()
    {
        lock (gate)
        {
            int count = pending;
            pending = 0;
            return count;
        }
    }

    public void Dispose()
    {
        nint source;
        lock (gate)
        {
            source = pool;
            if (source == 0) return;
            pool = 0;
            pending = 0;
        }
        // Never hold the callback lock while WGC may be draining callbacks.
        ((delegate* unmanaged[Stdcall]<nint, long, int>)Method(source, 9))(source, token);
    }
}
