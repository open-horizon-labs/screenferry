using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Win32;
using static Screenferry.VideoCom;

namespace Screenferry;

// Observe OS bookkeeping only. In particular, never create an IAudioClient,
// video source or capture session just to find out whether one is in use.
internal static unsafe class MediaDemand
{
    public static void Serve(Stream pipe, Func<bool> unlocked, Func<int, bool> ownsSession)
    {
        // This mode accepts no payload. Notice a disconnected requester even
        // between heartbeats and keep the COM lifetime on this one MTA thread.
        using var end = new CancellationTokenSource();
        Task[] disconnect = [pipe.ReadAsync(new byte[1], end.Token).AsTask()];
        bool initialized = CoInitializeEx(0, 0) >= 0;
        try
        {
            var updates = new Updates();
            while (!disconnect[0].IsCompleted && unlocked())
            {
                var status = Encode(initialized ? Audio(ownsSession) : null, Camera());
                if (updates.Due(status, Environment.TickCount64) && !disconnect[0].IsCompleted)
                    pipe.WriteByte(status);
                if (Task.WaitAny(disconnect, 200) != -1) break;
            }
        }
        finally
        {
            if (initialized) CoUninitialize();
            end.Cancel();
            disconnect[0].GetAwaiter().GetResult();
        }
    }

    internal struct Updates
    {
        private byte last;
        private long heartbeat;

        public bool Due(byte status, long now)
        {
            if (status == last && now < heartbeat) return false;
            last = status;
            heartbeat = now + 1000;
            return true;
        }
    }

    internal static byte Encode(int? audio, bool? camera)
    {
        if (audio == null && camera == null) return (byte)'?';
        int basis = audio == null ? 'a' : camera == null ? 'A' : '0';
        return (byte)(basis + audio.GetValueOrDefault() + (camera == true ? 4 : 0));
    }

    private static int? Audio(Func<int, bool> ownsSession)
    {
        Guid enumerator = new("bcde0395-e52f-467c-8e3d-c4579291692e");
        Guid iid = new("a95664d2-9614-4f35-a746-de8db63617e6"); // IMMDeviceEnumerator
        if (CoCreateInstance(&enumerator, 0, 1, &iid, out var devices) != 0) return null;
        try
        {
            bool? capture = Active(devices, 1, ownsSession);
            if (capture == null) return null;
            bool? render = Active(devices, 0, ownsSession);
            if (render == null) return null;
            return (capture.Value ? 1 : 0) | (render.Value ? 2 : 0);
        }
        finally { Release(ref devices); }
    }

    private static bool? Active(nint devices, int flow, Func<int, bool> ownsSession)
    {
        nint endpoints = 0, device = 0, manager = 0, sessions = 0;
        try
        {
            // EnumAudioEndpoints(DEVICE_STATE_ACTIVE). No default-device or
            // first-match fallback if another route appears in the guest.
            const uint active = 1;
            uint count;
            if (((delegate* unmanaged[Stdcall]<nint, int, uint, nint*, int>)Method(devices, 3))(
                    devices, flow, active, &endpoints) != 0 ||
                ((delegate* unmanaged[Stdcall]<nint, uint*, int>)Method(endpoints, 3))(endpoints, &count) != 0 || count != 1 ||
                ((delegate* unmanaged[Stdcall]<nint, uint, nint*, int>)Method(endpoints, 4))(endpoints, 0, &device) != 0 ||
                !HighDefinitionAudio(device)) return null;

            // IMMDevice::Activate(IAudioSessionManager2) only exposes the
            // session directory. GetSessionEnumerator returns a fresh snapshot.
            Guid iid = new("77aa99a0-1bd6-484f-8bc7-2c654c9a9b6f");
            int total;
            if (((delegate* unmanaged[Stdcall]<nint, Guid*, int, nint, nint*, int>)Method(device, 3))(
                    device, &iid, 23, 0, &manager) != 0 ||
                ((delegate* unmanaged[Stdcall]<nint, nint*, int>)Method(manager, 5))(manager, &sessions) != 0 ||
                ((delegate* unmanaged[Stdcall]<nint, int*, int>)Method(sessions, 3))(sessions, &total) != 0) return null;

            bool? demand = false;
            for (int i = 0; i < total; i++)
            {
                nint session = 0, control = 0;
                try
                {
                    int state;
                    if (((delegate* unmanaged[Stdcall]<nint, int, nint*, int>)Method(sessions, 4))(sessions, i, &session) != 0 ||
                        ((delegate* unmanaged[Stdcall]<nint, int*, int>)Method(session, 3))(session, &state) != 0) return null;
                    if (state is 0 or 2) continue; // AudioSessionStateInactive / Expired
                    if (state != 1) return null;

                    // IAudioSessionControl2::GetProcessId. Only S_OK identifies
                    // one process; a shared or inaccessible owner isn't idle.
                    Guid controlId = new("bfb7ff88-7239-4fc9-8fa2-07c950be9c6d");
                    int pid;
                    if (((delegate* unmanaged[Stdcall]<nint, Guid*, nint*, int>)Method(session, 0))(
                            session, &controlId, &control) == 0 &&
                        ((delegate* unmanaged[Stdcall]<nint, int*, int>)Method(control, 14))(control, &pid) == 0 &&
                        pid > 0 && ownsSession(pid)) return true;
                    demand = null;
                }
                finally { Release(ref control); Release(ref session); }
            }
            return demand;
        }
        finally
        {
            Release(ref sessions);
            Release(ref manager);
            Release(ref device);
            Release(ref endpoints);
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct PropertyKey { public Guid Format; public uint Property; }

    [StructLayout(LayoutKind.Explicit, Size = 24)]
    private struct PropVariant
    {
        [FieldOffset(0)] public ushort Type;
        [FieldOffset(8)] public nint Text;
    }

    private static bool HighDefinitionAudio(nint device)
    {
        // PKEY_DeviceInterface_FriendlyName names the adapter, not the
        // user-renamable endpoint (Line In, Speakers) or a default role.
        PropertyKey key = new() { Format = new("026e516e-b814-414b-83cd-856d6fef4822"), Property = 2 };
        nint store = 0;
        PropVariant value = default;
        try
        {
            return ((delegate* unmanaged[Stdcall]<nint, int, nint*, int>)Method(device, 4))(device, 0, &store) == 0 &&
                ((delegate* unmanaged[Stdcall]<nint, PropertyKey*, PropVariant*, int>)Method(store, 5))(store, &key, &value) == 0 &&
                value.Type == 31 && value.Text != 0 && // VT_LPWSTR
                MemoryMarshal.CreateReadOnlySpanFromNullTerminated((char*)value.Text).Equals(
                    "High Definition Audio Device", StringComparison.OrdinalIgnoreCase);
        }
        finally { PropVariantClear(ref value); Release(ref store); }
    }

    private static bool? Camera()
    {
        // Present KSCATEGORY_VIDEO_CAMERA PnP interfaces, not installed devices
        // or capture profiles. An oversized MULTI_SZ is also indeterminate.
        Guid category = new("e5323777-f976-4f5b-9b55-b94699c46e44");
        Span<char> interfaces = stackalloc char[2048];
        fixed (char* names = interfaces)
            if (CM_Get_Device_Interface_ListW(&category, 0, names, interfaces.Length, 0) != 0 ||
                !SingleCamera(interfaces)) return null;

        const string path = @"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam";
        try
        {
            using var root = Registry.CurrentUser.OpenSubKey(path);
            if (root == null) return null;
            var history = new CameraHistory(DateTime.UtcNow.ToFileTimeUtc(), Environment.TickCount64);
            Scan(root, ref history, true);
            return history.Demand;
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException or System.Security.SecurityException)
        {
            return null;
        }
    }

    internal static bool SingleCamera(ReadOnlySpan<char> names)
    {
        int end = names.IndexOf('\0');
        return end > 0 && end + 1 < names.Length && names[end + 1] == '\0';
    }

    private static void Scan(RegistryKey root, ref CameraHistory history, bool packaged)
    {
        foreach (string name in root.GetSubKeyNames())
        {
            using var app = root.OpenSubKey(name);
            if (app == null) throw new IOException(); // Store changed during enumeration.
            if (packaged && name.Equals("NonPackaged", StringComparison.OrdinalIgnoreCase))
                Scan(app, ref history, false);
            else
                history.Add(app.GetValue("LastUsedTimeStart"), app.GetValue("LastUsedTimeStop"));
            if (history.Demand == true) return;
        }
    }

    internal struct CameraHistory(long now, long uptimeMs)
    {
        private bool active, completed, uncertain;
        public readonly bool? Demand => active ? true : completed && !uncertain ? false : null;

        public void Add(object? start, object? stop)
        {
            // Permission-only rows are common and don't establish that this
            // Windows installation tracks use. A stale open row from a prior
            // boot must not wake a physical camera.
            if (start is null or 0L && stop is null or 0L) return;
            if (start is long first && first > 0 && first <= now && stop is long last)
            {
                if (last == 0 && now - first <= uptimeMs * TimeSpan.TicksPerMillisecond) active = true;
                else if (last >= first && last <= now) completed = true;
                else uncertain = true;
            }
            else uncertain = true;
        }
    }

    [DllImport("ole32.dll")] private static extern int CoInitializeEx(nint reserved, int flags);
    [DllImport("ole32.dll")] private static extern void CoUninitialize();
    [DllImport("ole32.dll")] private static extern int CoCreateInstance(Guid* clsid, nint outer, int context, Guid* iid, out nint instance);
    [DllImport("ole32.dll")] private static extern int PropVariantClear(ref PropVariant value);
    [DllImport("cfgmgr32.dll", ExactSpelling = true)] private static extern int CM_Get_Device_Interface_ListW(Guid* category, nint id, char* list, int length, int flags);
}
