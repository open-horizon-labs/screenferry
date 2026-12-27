using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Windows.Automation;

namespace Screenferry;

internal sealed class Session(SecurityIdentifier user)
{
    private static readonly JsonSerializerOptions Json = new() { DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull };
    private static readonly TreeWalker Walker = TreeWalker.RawViewWalker;
    private const string Locked = "{\"error\":\"Windows desktop is not available\"}";
    private const string Invalid = "{\"error\":\"Invalid accessibility request\"}";
    private const string Stale = "{\"error\":\"Window or control unavailable, protected or stale\"}";
    // Owner and UIA runtime ID both repeat when a process reuses an HWND; this property does not.
    private static readonly string Marker = "Screenferry.Accessibility." + Guid.NewGuid().ToString("N");
    private static readonly object Marking = new();
    private readonly Dictionary<string, Window> windows = new();
    private readonly Dictionary<string, Control> controls = new();
    private readonly Queue<string> order = new();
    private readonly ScreenshotTicket screenshot = new();

    private sealed record Window(string Id, IntPtr Hwnd, (int Pid, uint ThreadId, long Started, string App) Owner,
        nint Cookie, AutomationElement Root, int[] RuntimeId);
    private sealed record Node(AutomationElement Native, int[] RuntimeId, ControlType Type, Node? Parent);
    private sealed record Control(Window Window, Node Node, AutomationPattern? Press, bool Writable);

    public string Reply(string request)
    {
        try
        {
            if (!Desktop.Unlocked())
                return Forget();
            using var document = JsonDocument.Parse(request);
            var args = document.RootElement;
            object reply = args.GetProperty("op").GetString() switch
            {
                "list_windows" => ListWindows(),
                "inspect_window" => Inspect(Resolve(args), args.GetProperty("limit").GetInt32()),
                "screenshot" => Visual(args, false),
                "click" => Visual(args, true),
                "press" => Act(args, false),
                "set_value" => Act(args, true),
                _ => throw new JsonException()
            };
            return Desktop.Unlocked() ? JsonSerializer.Serialize(reply, Json) : Forget();
        }
        catch (Exception e) when (e is JsonException or KeyNotFoundException or FormatException or OverflowException)
        {
            return Invalid;
        }
        catch (Exception e) when (Unavailable(e)) { return Stale; }
    }

    private string Forget()
    {
        windows.Clear();
        controls.Clear();
        order.Clear();
        screenshot.Clear();
        return Locked;
    }

    private static bool Unavailable(Exception e) => e is ElementNotAvailableException or ElementNotEnabledException
        or InvalidOperationException or ArgumentException or NotSupportedException or UnauthorizedAccessException
        or System.Security.SecurityException or ExternalException or Win32Exception or TimeoutException or System.IO.IOException;

    private static string Id() => Guid.NewGuid().ToString("N");

    private static string Short(string? text)
    {
        if (text == null) return "";
        if (text.Length <= 512)
            return text;
        return text[..(char.IsHighSurrogate(text[511]) ? 511 : 512)];
    }

    private object ListWindows()
    {
        var previous = windows.Values.ToDictionary(w => w.Hwnd);
        windows.Clear();
        var result = new List<object>();
        foreach (var hwnd in Desktop.Windows())
        {
            try
            {
                if (Desktop.Owner(hwnd, user) is not { } owner)
                    continue;
                var cookie = Pin(hwnd);
                if (cookie == 0)
                    continue;
                var native = AutomationElement.FromHandle(hwnd);
                var current = native.Current;
                if (current.IsPassword || current.ProcessId != owner.Pid || current.NativeWindowHandle != hwnd.ToInt32())
                    continue;
                var runtime = native.GetRuntimeId();
                var window = previous.TryGetValue(hwnd, out var old)
                    && WindowPolicy.SameWindow(old.Owner, owner, old.Cookie, cookie)
                    && old.RuntimeId.AsSpan().SequenceEqual(runtime) && Automation.Compare(old.Root, native)
                    ? old : new Window(Id(), hwnd, owner, cookie, native, runtime);
                result.Add(new { window_id = window.Id, name = Short(current.Name), app = Short(owner.App) });
                windows.Add(window.Id, window);
                if (result.Count == 512)
                    break;
            }
            catch (Exception e) when (Unavailable(e)) { } // A window closed or refused access.
        }
        return new { windows = result };
    }

    private Window Resolve(JsonElement args)
    {
        var window = windows[args.GetProperty("window_id").GetString()!];
        RequireLive(window);
        return window;
    }

    private void RequireLive(Window window)
    {
        if (!windows.ContainsKey(window.Id)
            || !WindowPolicy.SameWindow(window.Owner, Desktop.Owner(window.Hwnd, user),
                window.Cookie, WindowTarget.GetProp(window.Hwnd, Marker))
            || !Automation.Compare(AutomationElement.FromHandle(window.Hwnd), window.Root)
            || !window.RuntimeId.AsSpan().SequenceEqual(window.Root.GetRuntimeId()) || window.Root.Current.IsPassword)
            throw new ElementNotAvailableException();
    }

    private static nint Pin(IntPtr hwnd)
    {
        lock (Marking) // Every session shares one cookie per live window.
            return WindowPolicy.Pin(WindowTarget.GetProp(hwnd, Marker), RandomNumberGenerator.GetInt32(1, int.MaxValue),
                cookie => WindowTarget.SetProp(hwnd, Marker, cookie));
    }

    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();
    [DllImport("user32.dll")] private static extern nint WindowFromPoint(WindowInput.Point point);

    private object Visual(JsonElement args, bool click)
    {
        // PrintWindow, UIA hit-testing and screen coordinates must all use physical pixels.
        nint previous = WindowInput.SetThreadDpiAwarenessContext(-4);
        try
        {
            if (previous == 0) throw new InvalidOperationException();
            var window = Resolve(args);
            if (click) return Click(window, args);
            bool active = GetForegroundWindow() == window.Hwnd;
            var png = Capture.Window(window.Hwnd, out var bounds);
            RequireLive(window);
            if (Capture.Bounds(window.Hwnd) != bounds) throw new InvalidOperationException();
            var screenshot_id = screenshot.Issue(window.Id, bounds, active && GetForegroundWindow() == window.Hwnd);
            return new { png, screenshot_id };
        }
        catch
        {
            screenshot.Clear();
            throw;
        }
        finally
        {
            if (previous != 0) WindowInput.SetThreadDpiAwarenessContext(previous);
        }
    }

    private object Click(Window window, JsonElement args)
    {
        int x = args.GetProperty("x").GetInt32(), y = args.GetProperty("y").GetInt32();
        var bounds = screenshot.Take(args.GetProperty("screenshot_id").GetString()!, window.Id, x, y);
        var screen = new WindowInput.Point { X = checked(bounds.Left + x), Y = checked(bounds.Top + y) };
        nint hit = WindowFromPoint(screen);
        bool Inside() => hit != 0 && WindowInput.GetWindowThreadProcessId(hit, out int pid) != 0
            && WindowPolicy.CanAddress(window.Hwnd, window.Owner.Pid, Desktop.GetAncestor(hit, 2), pid, null);
        if (!Inside() || GetForegroundWindow() != window.Hwnd || Capture.Bounds(window.Hwnd) != bounds)
            throw new InvalidOperationException();
        var cookie = Pin(hit);
        if (cookie == 0) throw new InvalidOperationException();

        // A visual fallback must not bypass a protected or disabled UIA ancestor.
        var node = AutomationElement.FromPoint(new System.Windows.Point(screen.X, screen.Y));
        for (int depth = 0; ; depth++)
        {
            if (depth > 64 || node == null || !InWindow(window, node)
                || node.Current.IsPassword || !node.Current.IsEnabled)
                throw new ElementNotAvailableException();
            if (Automation.Compare(node, window.Root)) break;
            node = Walker.GetParent(node);
        }

        RequireLive(window);
        var client = screen;
        bool Pinned() => Inside() && WindowTarget.GetProp(hit, Marker) == cookie
            && WindowTarget.GetProp(window.Hwnd, Marker) == window.Cookie;
        if (!Desktop.Unlocked() || Capture.Bounds(window.Hwnd) != bounds
            || GetForegroundWindow() != window.Hwnd || WindowFromPoint(screen) != hit || !Pinned()
            || !WindowInput.ScreenToClient(hit, ref client) || !WindowInput.GetClientRect(hit, out var rect)
            || !WindowPolicy.InClient(client.X, client.Y, rect.Right, rect.Bottom))
            throw new InvalidOperationException();
        int packed = client.Pack();
        // Even a timeout can leave DOWN in flight. Release only the same pinned recipient.
        try { WindowInput.SendAddressed(hit, 0x201, 1, packed); }
        finally
        {
            if (!Pinned() || !Desktop.Unlocked()) throw new InvalidOperationException();
            WindowInput.SendAddressed(hit, 0x202, 0, packed);
        }
        return new { ok = true };
    }

    private static bool InWindow(Window window, AutomationElement element)
    {
        var info = element.Current;
        return info.ProcessId == window.Owner.Pid && (info.NativeWindowHandle == 0
            || Desktop.GetAncestor(info.NativeWindowHandle, 2) == window.Hwnd);
    }

    private object Inspect(Window window, int limit)
    {
        if (limit is < 1 or > 1000)
            throw new JsonException();
        var elements = new List<object>();
        bool Visit(AutomationElement native, Node? parent, int depth)
        {
            if (elements.Count == limit || depth > 64 || !InWindow(window, native))
                return false;
            var info = native.Current;
            var type = info.ControlType;
            var node = new Node(native, native.GetRuntimeId(), type, parent);
            var password = info.IsPassword;
            var enabled = !password && info.IsEnabled;
            var press = enabled ? PressPattern(native) : null;
            ValuePattern? pattern = !password && native.TryGetCurrentPattern(ValuePattern.Pattern, out var p)
                ? (ValuePattern)p : null;
            bool writable = enabled && pattern != null && !pattern.Current.IsReadOnly;
            var id = Id();
            var actions = new List<string>(2);
            if (press != null) actions.Add("press");
            if (writable) actions.Add("set_value");
            elements.Add(new
            {
                window_id = window.Id, element_id = id, role = Role(type), depth, enabled, actions,
                name = password ? "" : Short(info.Name), value = pattern == null ? null : Short(pattern.Current.Value)
            });
            if (actions.Count > 0)
            {
                if (order.Count == 4096)
                    controls.Remove(order.Dequeue());
                controls.Add(id, new Control(window, node, press, writable));
                order.Enqueue(id);
            }
            if (!password)
                for (var child = Walker.GetFirstChild(native); child != null; child = Walker.GetNextSibling(child))
                    if (!Visit(child, node, depth + 1))
                        return false;
            return true;
        }
        bool truncated = !Visit(window.Root, null, 0);
        RequireLive(window);
        return new { elements, truncated };
    }

    private static string Role(ControlType type) => type == ControlType.Edit ? "textbox"
        : type.ProgrammaticName["ControlType.".Length..].ToLowerInvariant();

    private static AutomationPattern? PressPattern(AutomationElement element)
    {
        if (element.TryGetCurrentPattern(InvokePattern.Pattern, out _)) return InvokePattern.Pattern;
        if (element.TryGetCurrentPattern(TogglePattern.Pattern, out _)) return TogglePattern.Pattern;
        if (element.TryGetCurrentPattern(SelectionItemPattern.Pattern, out _)) return SelectionItemPattern.Pattern;
        return null;
    }

    private object Act(JsonElement args, bool setValue)
    {
        var control = controls[args.GetProperty("element_id").GetString()!];
        RequireLive(control.Window);
        // Check every original ancestor, including formerly ordinary containers that
        // now contain protected data. Never locate a replacement by label or position.
        var current = control.Node.Native;
        for (Node? expected = control.Node; expected != null; expected = expected.Parent)
        {
            if (current == null || !Automation.Compare(current, expected.Native)
                || !expected.RuntimeId.AsSpan().SequenceEqual(current.GetRuntimeId())
                || !InWindow(control.Window, current) || current.Current.ControlType != expected.Type
                || current.Current.IsPassword || !current.Current.IsEnabled)
                throw new ElementNotAvailableException();
            if (expected.Parent != null)
                current = Walker.GetParent(current);
        }
        var target = control.Node.Native;
        var pattern = setValue ? control.Writable ? ValuePattern.Pattern : null : control.Press;
        if (pattern == null || !target.TryGetCurrentPattern(pattern, out var action)
            || !Desktop.Unlocked() || target.Current.IsPassword || !target.Current.IsEnabled)
            throw new ElementNotAvailableException();
        switch (action)
        {
            case InvokePattern invoke: invoke.Invoke(); break;
            case TogglePattern toggle: toggle.Toggle(); break;
            case SelectionItemPattern select: select.Select(); break;
            case ValuePattern value when !value.Current.IsReadOnly:
                var text = args.GetProperty("value").GetString();
                if (text == null || text.Contains('\0')) throw new JsonException();
                value.SetValue(text);
                break;
            default: throw new ElementNotAvailableException();
        }
        return new { ok = true };
    }
}
