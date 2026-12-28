using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;

namespace Screenferry;

internal sealed record StartApp(string Key, string Name, string? Executable, string? AppId)
{
    // Part of selection equality only. Never reconstruct a command from a shortcut.
    internal string? ShortcutArguments { get; init; }

    public void Launch() => StartCatalog.Launch(this);
}

internal static class StartCatalog
{
    // The interactive user's shell:AppsFolder, not a filesystem scan of program files.
    private static readonly Guid AppsFolder = new("1E87508D-89C2-42F0-8A7E-645A0F50CA58");
    private static readonly Guid EnumItems = new("94F60519-2850-4924-AA5A-D15E84868039");
    private static readonly PropertyKey AppUserModelId = new(new("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), 5);
    private static readonly PropertyKey TargetParsingPath = new(new("B9B4B3FC-2B51-4A42-B5D8-324146AFCF25"), 2);
    private static readonly PropertyKey LinkArguments = new(new("436F2667-14E2-4FEB-B30A-146C53B5B674"), 100);
    private static readonly HashSet<string> SystemHosts = new(StringComparer.OrdinalIgnoreCase)
    {
        "explorer.exe", "sihost.exe", "dwm.exe", "logonui.exe", "consent.exe",
        "applicationframehost.exe", "rundll32.exe"
    };

    public static IReadOnlyList<StartApp> Discover()
    {
        var apps = new Dictionary<string, StartApp?>(StringComparer.OrdinalIgnoreCase);
        SHGetKnownFolderItem(in AppsFolder, 0, 0, typeof(IShellItem2).GUID, out var folder);
        try
        {
            folder.BindToHandler(0, in EnumItems, typeof(IEnumShellItems).GUID, out var items);
            try
            {
                while (true)
                {
                    int hr = items.Next(1, out var item, out uint count);
                    Marshal.ThrowExceptionForHR(hr);
                    if (count == 0) break;
                    try
                    {
                        var app = Read((IShellItem2)item);
                        if (app == null) continue;
                        // A single shell key must never select two different actions.
                        if (!apps.TryAdd(app.Key, app) && apps[app.Key] != app) apps[app.Key] = null;
                    }
                    catch (Exception e) when (e is COMException or InvalidCastException or ArgumentException
                        or IOException or UnauthorizedAccessException)
                    {
                        // A broken registration must not disable the rest of Start.
                    }
                    finally { Marshal.ReleaseComObject(item); }
                }
            }
            finally { Marshal.ReleaseComObject(items); }
        }
        finally { Marshal.ReleaseComObject(folder); }
        return apps.Values.OfType<StartApp>().OrderBy(a => a.Name, StringComparer.CurrentCultureIgnoreCase)
            .ThenBy(a => a.Key, StringComparer.Ordinal).ToArray();
    }

    private static string? Property(IShellItem2 item, in PropertyKey key) =>
        item.GetString(in key, out string? text) == 0 && !string.IsNullOrEmpty(text) ? text : null;

    private static bool Infrastructure(string value) => value.Contains("Screenferry", StringComparison.OrdinalIgnoreCase)
        || value.Contains("ShellExperienceHost", StringComparison.OrdinalIgnoreCase)
        || value.Contains("StartMenuExperienceHost", StringComparison.OrdinalIgnoreCase)
        || value.Contains("CredentialUIBroker", StringComparison.OrdinalIgnoreCase)
        || value.Contains("CredentialManager", StringComparison.OrdinalIgnoreCase)
        || value.Contains("PinEntry", StringComparison.OrdinalIgnoreCase)
        || value.Contains("AskPass", StringComparison.OrdinalIgnoreCase);

    private static StartApp? Read(IShellItem2 item)
    {
        item.GetDisplayName(0x80018001, out string key); // SIGDN_PARENTRELATIVEPARSING
        item.GetDisplayName(0, out string name); // SIGDN_NORMALDISPLAY
        if (string.IsNullOrWhiteSpace(key) || key.Length > 32767 || key.Any(char.IsControl) || Infrastructure(key)
            || string.IsNullOrWhiteSpace(name) || name.Length > 256 || name.Any(char.IsControl)
            || Infrastructure(name)) return null;

        string? id = Property(item, in AppUserModelId);
        if (id != null && (string.IsNullOrWhiteSpace(id) || id.Length > 32767
            || id.Any(char.IsControl) || Infrastructure(id))) return null;
        // Packaged apps are identified by their AUMID, never by a shared host process.
        if (id != null && id.Contains('!'))
        {
            uint family = 0, application = 0;
            if (ParseApplicationUserModelId(id, ref family, 0, ref application, 0) == 122) // ERROR_INSUFFICIENT_BUFFER
                return new StartApp(key, name, null, id);
        }

        // AppsFolder provides System.Link.TargetParsingPath even for Win32 entries
        // without SFGAO_LINK. It is for window attribution, not for activation.
        string? target = Property(item, in TargetParsingPath);
        if (target == null || target.Length > 32767 || target.Any(char.IsControl)) return null;
        string path = Environment.ExpandEnvironmentVariables(target);
        if (!Path.IsPathFullyQualified(path) || !char.IsAsciiLetter(path[0])
            || !path.EndsWith(".exe", StringComparison.OrdinalIgnoreCase)) return null;
        path = Path.GetFullPath(path);
        string file = Path.GetFileName(path);
        if (Infrastructure(file) || SystemHosts.Contains(file) || !File.Exists(path)) return null;
        return new StartApp(key, name, path, id) { ShortcutArguments = Property(item, in LinkArguments) };
    }

    internal static void Launch(StartApp selection)
    {
        // Rebind inside AppsFolder and check the very item whose default verb we
        // invoke. No COM object or pointer crosses the listing/launch boundary.
        SHCreateItemInKnownFolder(in AppsFolder, 0, selection.Key, typeof(IShellItem2).GUID, out var item);
        try
        {
            if (Read(item) != selection) throw new UnauthorizedAccessException();
            SHGetIDListFromObject(item, out nint pidl);
            try
            {
                var info = new ShellExecuteInfo
                {
                    Size = Marshal.SizeOf<ShellExecuteInfo>(),
                    // INVOKEIDLIST already includes IDLIST (0x04); 0x01 requests a class name instead.
                    Mask = 0x0c | 0x100 | 0x400, // SEE_MASK_INVOKEIDLIST | NOASYNC | FLAG_NO_UI
                    IdList = pidl,
                    Show = 1 // SW_SHOWNORMAL
                };
                if (!ShellExecuteExW(ref info)) throw new Win32Exception(Marshal.GetLastPInvokeError());
            }
            finally { Marshal.FreeCoTaskMem(pidl); }
        }
        finally { Marshal.ReleaseComObject(item); }
    }

    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    private readonly record struct PropertyKey(Guid Format, uint Id);

    [StructLayout(LayoutKind.Sequential)]
    private struct ShellExecuteInfo
    {
        public int Size, Mask;
        public nint Window, Verb, File, Parameters, Directory;
        public int Show;
        public nint Instance, IdList, ClassName, ClassKey;
        public uint HotKey;
        public nint IconOrMonitor, Process;
    }

    [ComImport, Guid("70629033-E363-4A28-A567-0DB78006E6D7"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IEnumShellItems
    {
        [PreserveSig] int Next(uint requested, [MarshalAs(UnmanagedType.IUnknown)] out object item, out uint fetched);
    }

    [ComImport, Guid("7E9FB0D3-919F-4307-AB2E-9B1860310C93"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellItem2
    {
        void BindToHandler(nint context, in Guid handler, in Guid iid, out IEnumShellItems items);
        void GetParent();
        void GetDisplayName(uint type, [MarshalAs(UnmanagedType.LPWStr)] out string name);
        void GetAttributes();
        void Compare();
        // Unused vtable slots preceding IShellItem2::GetString in ShObjIdl_core.h.
        void GetPropertyStore();
        void GetPropertyStoreWithCreateObject();
        void GetPropertyStoreForKeys();
        void GetPropertyDescriptionList();
        void Update();
        void GetProperty();
        void GetCLSID();
        void GetFileTime();
        void GetInt32();
        [PreserveSig] int GetString(in PropertyKey key, [MarshalAs(UnmanagedType.LPWStr)] out string? value);
    }

    [DllImport("shell32.dll", PreserveSig = false)]
    private static extern void SHGetKnownFolderItem(in Guid folder, uint flags, nint token, in Guid iid, out IShellItem2 item);
    [DllImport("shell32.dll", PreserveSig = false, CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern void SHCreateItemInKnownFolder(in Guid folder, uint flags, string key, in Guid iid, out IShellItem2 item);
    [DllImport("shell32.dll", PreserveSig = false)]
    private static extern void SHGetIDListFromObject([MarshalAs(UnmanagedType.IUnknown)] object item, out nint pidl);
    [DllImport("shell32.dll", SetLastError = true, ExactSpelling = true)]
    private static extern bool ShellExecuteExW(ref ShellExecuteInfo info);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int ParseApplicationUserModelId(string id, ref uint familyLength, nint family, ref uint appLength, nint app);
}
