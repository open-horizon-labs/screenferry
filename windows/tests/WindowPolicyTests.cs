using System;
using System.IO;
using Screenferry;

// No broker, HWNDs, capture, real clipboard or interactive session.
static void Check(bool condition, string scenario)
{
    if (!condition) throw new InvalidOperationException(scenario);
}

var owner = (Pid: 42, ThreadId: 8u, Started: 1234L, App: "editor");
Check(WindowPolicy.SameWindow(owner, owner, 17, 17), "Original selection rejected");
Check(!WindowPolicy.SameWindow(owner, null, 17, 17), "Owner lookup failed");
Check(!WindowPolicy.SameWindow(owner, owner, 17, 0), "HWND reused on the same thread");
Check(!WindowPolicy.SameWindow(owner, owner, 17, 19), "New selection replaced the marker");
Check(!WindowPolicy.SameWindow(owner, owner with { Started = 1235 }, 17, 17), "PID reused by the same app");
Check(!WindowPolicy.SameWindow(owner, owner with { Pid = 43 }, 17, 17), "Process changed during listing");
Check(!WindowPolicy.SameWindow(owner, owner with { ThreadId = 9 }, 17, 17), "Window thread changed");

Check(WindowPolicy.CanAddress(10, 42, 10, 42, null), "Fresh in-window hit rejected");
Check(WindowPolicy.CanAddress(10, 42, 10, 42, 1), "Original held control rejected");
Check(!WindowPolicy.CanAddress(10, 42, 10, 42, 0), "Cached control replaced under the same root");
Check(!WindowPolicy.CanAddress(10, 42, 11, 42, 1), "Held control moved to another window");
Check(!WindowPolicy.CanAddress(10, 42, 10, 43, null), "Foreign process embedded in the selected root");
Check(!WindowPolicy.CanAddress(10, 42, 0, 42, null), "Missing ancestor");

Check(WindowPolicy.InClient(0, 0, 640, 480) && WindowPolicy.InClient(639, 479, 640, 480), "Client corners rejected");
Check(!WindowPolicy.InClient(40, -1, 640, 480), "Drag over caption");
Check(!WindowPolicy.InClient(640, 20, 640, 480) && !WindowPolicy.InClient(10, 480, 640, 480), "Drag beyond client edge");

Check(WindowPolicy.OwnsWindow(42, 10, 42), "Target PID window rejected");
Check(!WindowPolicy.OwnsWindow(42, 10, 43), "Foreign PID window accepted");
Check(!WindowPolicy.OwnsWindow(42, 0, 42), "Null HWND accepted");
Check(WindowPolicy.TargetPoint(100, 50, 900, 550, 0, 0) == (100, 50), "Top-left window corner mis-mapped");
Check(WindowPolicy.TargetPoint(100, 50, 900, 550, 65535, 65535) == (899, 549), "Bottom-right window corner mis-mapped");
Check(WindowPolicy.NormalizeDesktop(-1280, -1280, 2560) == 12, "Virtual desktop left edge mis-normalized");
Check(WindowPolicy.NormalizeDesktop(1279, -1280, 2560) == 65523, "Virtual desktop right edge mis-normalized");
Check(!WindowPolicy.AllowPointer(0, 0, false, true), "Unfocused bare hover allowed");
Check(!WindowPolicy.AllowPointer(0, 0, true, false), "Occluded hover allowed");
Check(WindowPolicy.AllowPointer(0, 0, true, true), "Focused unoccluded hover blocked");
Check(WindowPolicy.AllowPointer(0, 1, true, false), "Active drag across child edge blocked");
Check(!WindowPolicy.AllowPointer(1, 0, true, false), "Click onto foreign occluding window allowed");
Check(!WindowPolicy.AllowPointer(1, 0, false, true), "Click without foreground ownership allowed");
Check(WindowPolicy.AllowPointer(1, 0, true, true), "Valid click blocked");
Check(WindowPolicy.AllowPointer(2, 1, false, false), "Held button release blocked after focus loss");
Check(!WindowPolicy.AllowPointer(2, 0, true, true), "Stray button release allowed");

var shot = new ScreenshotTicket();
var bounds = new System.Drawing.Rectangle(-800, 90, 640, 480);
void Reject(string token, string window, int x, int y)
{
    try { shot.Take(token, window, x, y); }
    catch (InvalidOperationException) { return; }
    throw new Exception("Unsafe screenshot click accepted");
}
string id = shot.Issue("a", bounds, true);
Check(shot.Take(id, "a", 639, 479) == bounds, "Lost physical screenshot geometry");
Reject(id, "a", 0, 0);
Reject(shot.Issue("a", bounds, false), "a", 0, 0);
Reject(shot.Issue("a", bounds, true), "b", 0, 0);
Reject(shot.Issue("a", bounds, true), "a", 640, 0);
Reject(shot.Issue("a", bounds, true), "a", 0, -1);
id = shot.Issue("a", bounds, true);
string newer = shot.Issue("a", bounds, true);
Reject(id, "a", 0, 0);
Reject(newer, "a", 0, 0);

// A fake property store: destroying the window drops the property with it.
nint property = 0;
bool Mark(nint value) { property = value; return true; }
var first = WindowPolicy.Pin(property, 17, Mark);
Check(first == 17 && WindowPolicy.Pin(property, 18, Mark) == first, "Second session revoked the first selection");
property = 0; // The same process and thread recycle the HWND.
Check(!WindowPolicy.SameWindow(owner, owner, first, property), "Old handle acted on a recycled HWND");
Check(!WindowPolicy.SameWindow(owner, owner, first, WindowPolicy.Pin(property, 19, Mark)),
    "Relisting revived the old handle");
Check(WindowPolicy.Pin(0, 20, _ => false) == 0, "Unmarkable window was pinned");

// A peer that dies mid-frame must not have its partial request dispatched.
var requests = new StringReader("{\"op\":\"list_windows\"}\n{\"op\":\"press\"}");
Check(RequestLine.Read(requests) == "{\"op\":\"list_windows\"}", "Complete request lost");
Check(RequestLine.Read(requests) == null, "Unterminated request dispatched at EOF");
try
{
    RequestLine.Read(new StringReader(new string('x', 65537) + "\n"));
    Check(false, "Oversized request accepted");
}
catch (IOException) { }
Console.WriteLine("Window policy checks passed.");

ClipboardPolicyTests.Run(Check);
WindowNv12Tests.Run(Check);
