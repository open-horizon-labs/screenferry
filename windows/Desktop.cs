using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace Screenferry;

internal static class Desktop
{
    private static readonly int SessionId = Process.GetCurrentProcess().SessionId;

    public static void RequireInteractive()
    {
        using var identity = WindowsIdentity.GetCurrent();
        if (!Environment.UserInteractive || SessionId == 0 || identity.IsSystem || Elevated(identity.AccessToken)
            || !Named(GetProcessWindowStation(), "WinSta0") || !Unlocked())
            throw new UnauthorizedAccessException();
    }

    public static bool Unlocked()
    {
        const int wtsConnectState = 8, wtsActive = 0;
        if (!WTSQuerySessionInformation(0, SessionId, wtsConnectState, out var state, out var size))
            return false;
        try
        {
            if (size < sizeof(int) || Marshal.ReadInt32(state) != wtsActive)
                return false;
        }
        finally { WTSFreeMemory(state); }

        // A connected session can still be locked, showing a secure prompt, or on another desktop.
        const int desktopReadObjects = 1;
        var input = OpenInputDesktop(0, false, desktopReadObjects);
        if (input == 0)
            return false;
        try { return Named(input, "Default") && Named(GetThreadDesktop(GetCurrentThreadId()), "Default"); }
        finally { CloseDesktop(input); }
    }

    // UOI_IO asks whether this exact desktop receives input, not merely
    // whether it can be opened. A disconnected session can still open Default.
    // The console ID is a kernel read; retain the WTS check for remote sessions.
    internal static unsafe bool InputReady()
    {
        const int userObjectIo = 6;
        var desktop = GetThreadDesktop(GetCurrentThreadId());
        int receiving = 0;
        return Named(desktop, "Default")
            && GetUserObjectInformation(desktop, userObjectIo, &receiving, sizeof(int), out _) && receiving != 0
            && (WTSGetActiveConsoleSessionId() == SessionId || Unlocked());
    }

    private static unsafe bool Named(IntPtr handle, string expected)
    {
        const int userObjectName = 2;
        char* buffer = stackalloc char[128];
        return handle != 0 && GetUserObjectInformation(handle, userObjectName, buffer, 256, out int bytes)
            && bytes == (expected.Length + 1) * sizeof(char)
            && new ReadOnlySpan<char>(buffer, expected.Length).Equals(expected, StringComparison.OrdinalIgnoreCase);
    }

    // Explorer's current ID can invalidate a prior COM proof, never grant
    // access to a new desktop. Unknown IDs require full validation instead.
    internal static Guid CurrentVirtualDesktop()
    {
        const string desktops = @"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops";
        const int binary = 8;
        int size = 16;
        return RegGetValue(unchecked((int)0x80000001), desktops, "CurrentVirtualDesktop", binary, 0,
            out var id, ref size) == 0 && size == 16 ? id : Guid.Empty;
    }

    public static List<IntPtr> Windows()
    {
        var result = new List<IntPtr>();
        if (!EnumWindows((hwnd, _) => { result.Add(hwnd); return true; }, 0))
            throw new InvalidOperationException();
        return result;
    }

    // Check the real HWND, not an app-supplied UIA ProcessId or window title. A process
    // must belong to this desktop user and must not have an elevated access token.
    public static (int Pid, uint ThreadId, long Started, string App)? Owner(IntPtr hwnd, SecurityIdentifier user) =>
        Owner(hwnd, user, false, out _, out _);

    // App inventory and HWND-only capture may use a verified inactive desktop.
    // Accessibility still requires an uncloaked HWND. Input requires activation.
    public static (int Pid, uint ThreadId, long Started, string App)? AppCandidate(
        IntPtr hwnd, SecurityIdentifier user, out VirtualDesktop destination) =>
        Owner(hwnd, user, true, out destination, out _);

    public static (int Pid, uint ThreadId, long Started, string App)? AppCandidate(
        IntPtr hwnd, SecurityIdentifier user, out VirtualDesktop destination, out bool transitioning) =>
        Owner(hwnd, user, true, out destination, out transitioning);

    private static (int Pid, uint ThreadId, long Started, string App)? Owner(
        IntPtr hwnd, SecurityIdentifier user, bool appWindow, out VirtualDesktop destination, out bool transitioning)
    {
        destination = default;
        transitioning = false;
        const int root = 2, cloaked = 14, queryLimitedInformation = 0x1000;
        var threadId = GetWindowThreadProcessId(hwnd, out var pid);
        if (threadId == 0 || pid == Environment.ProcessId || GetAncestor(hwnd, root) != hwnd)
            return null;
        // WorkSpaces briefly clears WS_VISIBLE on its existing top-level HWND
        // during maximize/restore. Never authorize a hidden window. Let the
        // bound stream distinguish this snapshot from a destroyed target.
        if (!IsWindowVisible(hwnd))
        {
            transitioning = appWindow;
            return null;
        }
        if (IsHungAppWindow(hwnd)
            || DwmGetWindowAttribute(hwnd, cloaked, out var hidden, sizeof(int)) != 0
            || (hidden != 0 && (!appWindow || hidden != VirtualDesktop.ShellCloak)))
            return null;
        using var handle = OpenProcess(queryLimitedInformation, false, pid);
        if (!SameUser(handle, user)) return null;
        // Process looks up the PID again. Bind its metadata to the process whose
        // token we checked, and reject a change of window owner during the lookup.
        if (!GetProcessTimes(handle, out long started, out _, out _, out _)) return null;
        using var process = Process.GetProcessById(pid);
        if (process.SessionId != SessionId || process.StartTime.ToFileTimeUtc() != started)
            return null;
        string app = process.ProcessName;
        if (appWindow)
        {
            transitioning = hidden == 0 ? !VirtualDesktop.TryVisible(hwnd, out destination)
                : !VirtualDesktop.TryInactive(hwnd, hidden, out destination);
            if (transitioning) return null;
        }
        if (GetWindowThreadProcessId(hwnd, out var currentPid) != threadId || currentPid != pid)
            return null;
        return (pid, threadId, started, app);
    }

    private static bool SameUser(SafeProcessHandle handle, SecurityIdentifier user)
    {
        const int query = 8;
        if (handle.IsInvalid || !OpenProcessToken(handle, query, out var token)) return false;
        using (token)
        using (var identity = new WindowsIdentity(token.DangerousGetHandle()))
            return identity.User is { } owner && user.Equals(owner) && !Elevated(token);
    }

    internal static bool Alive(SafeProcessHandle process) =>
        WaitForSingleObject(process, 0) == 258; // WAIT_TIMEOUT, never WAIT_FAILED

    // Pin the process object, not a PID lookup. A UAC elevation starts a
    // different process. Full capture and transition checks still query tokens.
    internal static SafeProcessHandle PinOwner(int pid, long started, SecurityIdentifier user)
    {
        const int queryLimitedInformation = 0x1000, synchronize = 0x100000;
        var process = OpenProcess(queryLimitedInformation | synchronize, false, pid);
        bool retain = false;
        try
        {
            if (!SameUser(process, user) || !GetProcessTimes(process, out long created, out _, out _, out _)
                || created != started || !ProcessIdToSessionId(pid, out int session) || session != SessionId
                || !Alive(process)) throw new UnauthorizedAccessException();
            retain = true;
            return process;
        }
        finally { if (!retain) process.Dispose(); }
    }

    internal static bool Uncloaked(nint hwnd) => VisibleOn(hwnd, default);

    internal static bool VisibleOn(nint hwnd, VirtualDesktop verified) =>
        IsWindowVisible(hwnd) && !IsHungAppWindow(hwnd)
        && DwmGetWindowAttribute(hwnd, 14, out int cloak, sizeof(int)) == 0
        && cloak == (verified.Inactive ? VirtualDesktop.ShellCloak : 0);

    // Keep a handle to the original process so PID reuse cannot inherit a grant.
    internal static SafeProcessHandle? OpenRenderer(int pid, SecurityIdentifier user, int targetPid, long targetStart)
    {
        const int queryLimitedInformation = 0x1000, synchronize = 0x100000;
        var child = OpenProcess(queryLimitedInformation | synchronize, false, pid);
        bool retain = false;
        try
        {
            if (!SameUser(child, user) || !ProcessIdToSessionId(pid, out int session) || session != SessionId
                || !GetProcessTimes(child, out long started, out _, out _, out _)
                || NtQueryInformationProcess(child, 0, out var info, Marshal.SizeOf<ProcessBasicInformation>(), out _) != 0
                || info.Parent != targetPid) return null;
            using var parent = OpenProcess(queryLimitedInformation, false, targetPid);
            if (parent.IsInvalid || !GetProcessTimes(parent, out long original, out _, out _, out _)
                || original != targetStart) return null;
            var path = new StringBuilder(1024);
            int length = path.Capacity;
            if (!QueryFullProcessImageName(parent, 0, path, ref length)) return null;
            string image = path.ToString();
            length = path.Capacity;
            if (!QueryFullProcessImageName(child, 0, path, ref length)
                || !WindowPolicy.Renderer(targetPid, info.Parent, original, started,
                    Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), image, path.ToString())) return null;
            retain = true;
            return child;
        }
        finally { if (!retain) child.Dispose(); }
    }

    [StructLayout(LayoutKind.Sequential)] private struct ProcessBasicInformation
    {
        public nint Reserved, Peb, Reserved2, Reserved3, Pid, Parent;
    }
    [DllImport("ntdll.dll")] private static extern int NtQueryInformationProcess(SafeProcessHandle process, int type, out ProcessBasicInformation info, int size, out int written);
    [DllImport("kernel32.dll")] private static extern bool ProcessIdToSessionId(int pid, out int session);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] private static extern bool QueryFullProcessImageName(SafeProcessHandle process, int flags, StringBuilder name, ref int size);

    private static bool Elevated(SafeAccessTokenHandle token)
    {
        const int tokenElevation = 20;
        return !GetTokenInformation(token, tokenElevation, out var elevated, sizeof(int), out _) || elevated != 0;
    }

    private delegate bool EnumWindowProc(IntPtr hwnd, IntPtr param);
    [DllImport("user32.dll")] private static extern bool EnumWindows(EnumWindowProc callback, IntPtr param);
    [DllImport("user32.dll")] private static extern IntPtr GetProcessWindowStation();
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] private static extern IntPtr GetThreadDesktop(uint thread);
    [DllImport("user32.dll")] private static extern IntPtr OpenInputDesktop(int flags, bool inherit, int access);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern unsafe bool GetUserObjectInformation(IntPtr handle, int index, void* value, int size, out int needed);
    [DllImport("kernel32.dll")] private static extern uint WTSGetActiveConsoleSessionId();
    [DllImport("kernel32.dll")] private static extern uint WaitForSingleObject(SafeProcessHandle handle, uint milliseconds);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode)] private static extern int RegGetValue(nint key, string path, string name, int flags, nint type, out Guid value, ref int size);
    [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode)] private static extern bool WTSQuerySessionInformation(IntPtr server, int session, int infoClass, out IntPtr value, out int size);
    [DllImport("wtsapi32.dll")] private static extern void WTSFreeMemory(IntPtr memory);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out int pid);
    [DllImport("user32.dll")] internal static extern IntPtr GetAncestor(IntPtr hwnd, int flags);
    [DllImport("user32.dll")] internal static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern bool IsHungAppWindow(IntPtr hwnd);
    [DllImport("dwmapi.dll")] private static extern int DwmGetWindowAttribute(IntPtr hwnd, int attribute, out int value, int size);
    [DllImport("kernel32.dll")] private static extern SafeProcessHandle OpenProcess(int access, bool inheritHandle, int pid);
    [DllImport("kernel32.dll")] private static extern bool GetProcessTimes(SafeProcessHandle process, out long created, out long exited, out long kernel, out long user);
    [DllImport("advapi32.dll")] private static extern bool OpenProcessToken(SafeProcessHandle process, int access, out SafeAccessTokenHandle token);
    [DllImport("advapi32.dll")] private static extern bool GetTokenInformation(SafeAccessTokenHandle token, int infoClass, out int value, int size, out int needed);
}
