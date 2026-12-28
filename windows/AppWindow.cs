using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace Screenferry;

internal static class AppWindow
{
    public static bool Matches(StartApp app, nint hwnd, int pid, long started)
    {
        try
        {
            using var process = Process.GetProcessById(pid);
            if (process.StartTime.ToFileTimeUtc() != started) return false;
            // Some Start targets hand off to a different executable. Check the
            // explicit window identity first, then the packaged process identity.
            string? id = WindowId(hwnd);
            if (id == null && app.AppId != null)
            {
                var text = new StringBuilder(256);
                int length = text.Capacity;
                if (GetApplicationUserModelId(process.SafeHandle, ref length, text) == 0) id = text.ToString();
            }
            return WindowPolicy.SameApplication(app.AppId, app.Executable, id,
                app.Executable == null ? null : process.MainModule?.FileName);
        }
        catch (Exception e) when (e is InvalidOperationException or ArgumentException or Win32Exception or COMException)
        {
            return false; // Process disappeared or its identity was unavailable.
        }
    }

    private static string? WindowId(nint hwnd)
    {
        Guid iid = typeof(IPropertyStore).GUID;
        if (SHGetPropertyStoreForWindow(hwnd, ref iid, out var store) != 0) return null;
        try
        {
            PropertyKey key = new() { Format = new("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), Property = 5 };
            if (store.GetValue(ref key, out var value) != 0) return null;
            try { return value.Type == 31 ? Marshal.PtrToStringUni(value.Text) : null; } // VT_LPWSTR
            finally { PropVariantClear(ref value); }
        }
        finally { Marshal.ReleaseComObject(store); }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct PropertyKey { public Guid Format; public uint Property; }

    [StructLayout(LayoutKind.Explicit, Size = 24)]
    private struct PropVariant
    {
        [FieldOffset(0)] public ushort Type;
        [FieldOffset(8)] public nint Text;
    }

    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IPropertyStore
    {
        [PreserveSig] int GetCount(out uint count);
        [PreserveSig] int GetAt(uint index, out PropertyKey key);
        [PreserveSig] int GetValue(ref PropertyKey key, out PropVariant value);
    }

    [DllImport("shell32.dll")] private static extern int SHGetPropertyStoreForWindow(nint hwnd, ref Guid iid, out IPropertyStore store);
    [DllImport("ole32.dll")] private static extern int PropVariantClear(ref PropVariant value);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int GetApplicationUserModelId(SafeProcessHandle process, ref int length, StringBuilder id);
}
