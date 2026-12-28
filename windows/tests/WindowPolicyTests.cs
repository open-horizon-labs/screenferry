using System;
using System.IO;
using Screenferry;

// No broker, HWNDs, capture, real clipboard or interactive session.
static void Check(bool condition, string scenario)
{
    if (!condition) throw new InvalidOperationException(scenario);
}

const string launcher = @"C:\Apps\Editor\start.exe";
Check(WindowPolicy.SameApplication("editor", launcher, null, @"C:\apps\Editor\START.exe"), "Win32 image mismatch");
Check(WindowPolicy.SameApplication("editor", launcher, "editor", @"C:\Apps\Editor\bin\view.exe"), "Launcher handoff lost");
Check(!WindowPolicy.SameApplication("editor", launcher, "editor", @"C:\Apps\EditorOther\view.exe"), "False folder prefix");
Check(!WindowPolicy.SameApplication("editor", launcher, "other", launcher), "Conflicting identity reused shared executable");
Check(!WindowPolicy.SameApplication("editor", launcher, null, @"D:\Editor\start.exe"), "Matched only the executable name");
Check(WindowPolicy.SameApplication("pack!app", null, "pack!app", null), "Packaged identity lost");
Check(!WindowPolicy.SameApplication("pack!app", null, "pack!other", null), "Selected another packaged app");
Check(!WindowPolicy.SameApplication(null, null, null, null), "Missing identities matched");

static byte[] PackDesktops(params Guid[] ids)
{
    var packed = new byte[ids.Length * 16];
    for (int i = 0; i < ids.Length; i++)
        ids[i].TryWriteBytes(packed.AsSpan(i * 16, 16));
    return packed;
}

var currentDesktop = new Guid("01234567-89ab-cdef-0123-456789abcdef");
var inactiveDesktop = new Guid("abcdef01-2345-6789-abcd-ef0123456789");
var otherDesktop = new Guid("89012345-6789-abcd-ef01-23456789abcd");
var unlistedDesktop = new Guid("789abcde-f012-3456-789a-bcdef0123456");
var desktopIds = PackDesktops(otherDesktop, inactiveDesktop, currentDesktop);
Check(WindowPolicy.InactiveDesktop(2, false, inactiveDesktop, currentDesktop, desktopIds),
    "Shell-cloaked window on a different listed desktop rejected");
Check(WindowPolicy.InactiveDesktop(2, false, otherDesktop, inactiveDesktop, desktopIds),
    "Inactive desktop check depended on the order of listed desktops");
foreach (int cloak in new[] { 0, 1, 3, 4, 5, 6, 7, 8, 10, -1 })
    Check(!WindowPolicy.InactiveDesktop(cloak, false, inactiveDesktop, currentDesktop, desktopIds),
        $"Non-shell-only cloak {cloak} accepted");
Check(!WindowPolicy.InactiveDesktop(2, true, inactiveDesktop, currentDesktop, desktopIds),
    "Window reported on the current desktop accepted as inactive");
Check(!WindowPolicy.InactiveDesktop(2, false, currentDesktop, currentDesktop, desktopIds),
    "Identical desktop IDs accepted as inactive");
Check(!WindowPolicy.InactiveDesktop(2, false, unlistedDesktop, currentDesktop, desktopIds),
    "Unlisted window desktop accepted");
Check(!WindowPolicy.InactiveDesktop(2, false, inactiveDesktop, unlistedDesktop, desktopIds),
    "Unlisted current desktop accepted");
Check(!WindowPolicy.InactiveDesktop(2, false, Guid.Empty, currentDesktop,
    PackDesktops(Guid.Empty, currentDesktop)), "Unknown window desktop accepted");
Check(!WindowPolicy.InactiveDesktop(2, false, inactiveDesktop, Guid.Empty,
    PackDesktops(inactiveDesktop, Guid.Empty)), "Unknown current desktop accepted");
Check(!WindowPolicy.InactiveDesktop(2, false, inactiveDesktop, currentDesktop, ReadOnlySpan<byte>.Empty),
    "Missing desktop list accepted");
Check(!WindowPolicy.InactiveDesktop(2, false, inactiveDesktop, currentDesktop, PackDesktops(inactiveDesktop)),
    "Single-desktop list accepted");
Check(!WindowPolicy.InactiveDesktop(2, false, inactiveDesktop, currentDesktop,
    desktopIds.AsSpan(0, desktopIds.Length - 1)), "Partial desktop entry accepted");
Check(!WindowPolicy.InactiveDesktop(2, false, inactiveDesktop, currentDesktop,
    PackDesktops(inactiveDesktop, currentDesktop, Guid.Empty)), "Trailing empty desktop ID accepted");
Check(!WindowPolicy.InactiveDesktop(2, false, inactiveDesktop, currentDesktop,
    PackDesktops(inactiveDesktop, currentDesktop, otherDesktop, otherDesktop)), "Duplicate unrelated desktop ID accepted");

var oversizedIds = new Guid[257];
oversizedIds[0] = inactiveDesktop;
oversizedIds[1] = currentDesktop;
for (int i = 2; i < oversizedIds.Length; i++)
    oversizedIds[i] = new Guid(i, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
Check(!WindowPolicy.InactiveDesktop(2, false, inactiveDesktop, currentDesktop, PackDesktops(oversizedIds)),
    "Oversized desktop list accepted");

var owner = (Pid: 42, ThreadId: 8u, Started: 1234L, App: "editor");
Check(WindowPolicy.SameSelection(inactiveDesktop, inactiveDesktop, owner, owner, 17, 17),
    "Switching desktop revoked the same selected window");
Check(!WindowPolicy.SameSelection(inactiveDesktop, currentDesktop, owner, owner, 17, 17),
    "A moved window inherited input on a different desktop");
Check(!WindowPolicy.SameSelection(Guid.Empty, inactiveDesktop, owner, owner, 17, 17),
    "Unidentified current window gained an inactive desktop grant");
Check(!WindowPolicy.SameSelection(inactiveDesktop, Guid.Empty, owner, owner, 17, 17),
    "Lost desktop identity accepted");
Check(!WindowPolicy.SameSelection(inactiveDesktop, inactiveDesktop, owner, owner, 17, 0),
    "Recycled HWND on same desktop retained the stream");
Check(!WindowPolicy.SameSelection(inactiveDesktop, inactiveDesktop, owner, null, 17, 17),
    "Desktop identity bypassed owner protection");
foreach (int action in new[] { 0, 2, 4, 9, 18 })
    Check(!WindowPolicy.TakesPointerFocus(action, 0), "Passive input switched desktops");
foreach (int action in new[] { 1, 8 })
    Check(WindowPolicy.TakesPointerFocus(action, 0), "First click did not activate desktop");
foreach (int action in new[] { 3, 10 })
    Check(!WindowPolicy.TakesPointerFocus(action, 0) && WindowPolicy.TakesPointerFocus(action, -1)
        && WindowPolicy.TakesPointerFocus(action, 1), "Scroll focus did not require actual movement");
Check(WindowPolicy.SameWindow(owner, owner, 17, 17), "Original selection rejected");
Check(!WindowPolicy.SameWindow(owner, null, 17, 17), "Owner lookup failed");
Check(!WindowPolicy.SameWindow(owner, owner, 17, 0), "HWND reused on the same thread");
Check(!WindowPolicy.SameWindow(owner, owner, 17, 19), "New selection replaced the marker");
Check(!WindowPolicy.SameWindow(owner, owner with { Started = 1235 }, 17, 17), "PID reused by the same app");
Check(!WindowPolicy.SameWindow(owner, owner with { Pid = 43 }, 17, 17), "Process changed during listing");
Check(!WindowPolicy.SameWindow(owner, owner with { ThreadId = 9 }, 17, 17), "Window thread changed");

Check(WindowPolicy.PinnedOwner(owner, true, true, 42, 8, 17, 17), "Live selection rejected");
Check(!WindowPolicy.PinnedOwner(owner, true, false, 42, 8, 17, 17), "Exited process followed by PID reuse accepted");
Check(!WindowPolicy.PinnedOwner(owner, false, true, 42, 8, 17, 17), "Revoked connection with an intact marker accepted");
Check(!WindowPolicy.PinnedOwner(owner, true, true, 43, 8, 17, 17), "New owner under the same HWND accepted");
Check(!WindowPolicy.PinnedOwner(owner, true, true, 42, 9, 17, 17), "Reparented thread accepted");
Check(!WindowPolicy.PinnedOwner(owner, true, true, 42, 8, 17, 0), "Lost HWND property accepted");
Check(!WindowPolicy.PinnedOwner(owner, true, true, 42, 8, 17, 19), "New HWND property revived old input");

// Count expensive acquisitions, not wall-clock time on the host running the test.
var seat = new PolicySeat();
var route = new InputRoute();
bool Route(bool deliberate, bool keyboard) => route.Prepare(seat, deliberate, keyboard)
    && route.CanDispatch(seat, keyboard);
Check(Route(false, false) && seat.Activations == 0, "Already foreground hover activated the target");
for (int i = 0; i < 1000; i++)
    Check(Route(i % 3 != 0, i % 3 == 1), "Lost a steady-state key, click or move");
Check(seat.Validations == 1 && seat.Activations == 0 && seat.LiveChecks == 1001,
    "Steady-state input repeated full authorization or stopped checking the live attachment");

seat.Focus = new InputFocus(10, 12, 0);
Check(Route(true, true) && seat.Validations == 2, "New renderer focus reused previous authorization");
seat.Focus = new InputFocus(10, 12, 1);
Check(Route(true, false) && seat.Validations == 3, "Desktop transition was not reauthorized");
seat.Focus = new InputFocus(11, 12, 1);
seat.Allowed = false;
Check(!Route(true, true), "Foreground transition bypassed failed full authorization");
seat.Allowed = true;
Check(Route(true, true), "Could not reacquire after a rejected transition");
int activations = seat.Activations;
seat.Focus = null;
Check(!Route(false, false) && seat.Activations == activations, "Hover stole another window's focus");
Check(!Route(true, true), "Activation alone authorized a foreign keyboard focus");
seat.Focus = new InputFocus(10, 12, 1);
Check(route.Prepare(seat, true, true), "Could not prepare a foreground key");
seat.Focus = new InputFocus(10, 13, 1);
Check(!route.CanDispatch(seat, true), "Focus moved between authorization and dispatch");
Check(route.Prepare(seat, true, false), "Could not prepare a click");
seat.Unlocked = false;
Check(!route.CanDispatch(seat, false), "Input crossed onto the lock or secure desktop");
seat.Unlocked = true;
seat.Allowed = false;
Check(!Route(true, false), "Unlock reused the pre-lock authorization");
seat.Allowed = true;
Check(route.Prepare(seat, true, true), "Could not prepare a key before revocation");
seat.Alive = false;
Check(!route.CanDispatch(seat, true), "Lost process or connection during dispatch was ignored");
seat.Alive = true;
Check(Route(true, false), "Could not reacquire after a process denial");
route.Reset();
seat.Allowed = false;
Check(!Route(true, true), "A released seat retained the prior proof");

Check(WindowPolicy.CanAddress(10, 42, 10, 42, null), "Fresh in-window hit rejected");
Check(WindowPolicy.CanAddress(10, 42, 10, 42, 1), "Original held control rejected");
Check(!WindowPolicy.CanAddress(10, 42, 10, 42, 0), "Cached control replaced under the same root");
Check(!WindowPolicy.CanAddress(10, 42, 11, 42, 1), "Held control moved to another window");
Check(!WindowPolicy.CanAddress(10, 42, 10, 43, null), "Foreign process embedded in the selected root");
Check(!WindowPolicy.CanAddress(10, 42, 0, 42, null), "Missing ancestor");

Check(WindowPolicy.InClient(0, 0, 640, 480) && WindowPolicy.InClient(639, 479, 640, 480), "Client corners rejected");
Check(!WindowPolicy.InClient(40, -1, 640, 480), "Drag over caption");
Check(!WindowPolicy.InClient(640, 20, 640, 480) && !WindowPolicy.InClient(10, 480, 640, 480), "Drag beyond client edge");

Check(WindowPolicy.OwnsWindow(10, 42, 10, 10, 42, false), "Selected window rejected");
Check(WindowPolicy.OwnsWindow(10, 42, 11, 10, 42, false), "Owned popup rejected");
Check(!WindowPolicy.OwnsWindow(10, 42, 11, 11, 42, false), "Sibling session accepted");
Check(!WindowPolicy.OwnsWindow(10, 42, 10, 10, 43, false), "Foreign child accepted");
Check(!WindowPolicy.OwnsWindow(10, 42, 11, 10, 43, true), "Renderer outside selected root accepted");
Check(WindowPolicy.OwnsWindow(10, 42, 10, 10, 43, true), "Embedded renderer rejected");
Check(!WindowPolicy.OwnsWindow(10, 42, 0, 0, 42, false), "Null HWND accepted");
const string folder = @"C:\Program Files", client = folder + @"\Client\client.exe", renderer = folder + @"\Client\protocol.exe";
Check(WindowPolicy.Renderer(42, 42, 100, 110, folder, client, renderer), "Same-installation child rejected");
Check(!WindowPolicy.Renderer(42, 43, 100, 110, folder, client, renderer), "Unrelated process accepted");
Check(!WindowPolicy.Renderer(42, 42, 100, 99, folder, client, renderer), "Stale parent PID accepted");
Check(!WindowPolicy.Renderer(42, 42, 100, 110, folder, client, folder + @"\Other\protocol.exe"), "Foreign installation accepted");
Check(!WindowPolicy.Renderer(42, 42, 100, 110, folder, @"C:\Temp\client.exe", @"C:\Temp\protocol.exe"), "User-writable pair accepted");
Check(WindowPolicy.TargetPoint(100, 50, 900, 550, 0, 0) == (100, 50), "Top-left window corner mis-mapped");
Check(WindowPolicy.TargetPoint(100, 50, 900, 550, 65535, 65535) == (899, 549), "Bottom-right window corner mis-mapped");
Check(WindowPolicy.NormalizeDesktop(-1280, -1280, 2560) == 12, "Virtual desktop left edge mis-normalized");
Check(WindowPolicy.NormalizeDesktop(1279, -1280, 2560) == 65523, "Virtual desktop right edge mis-normalized");
Check(!WindowPolicy.AllowPointer(0, 0, false, true), "Unfocused bare hover allowed");
Check(!WindowPolicy.AllowPointer(0, 0, true, false), "Occluded hover allowed");
Check(WindowPolicy.AllowPointer(0, 0, true, true), "Focused unoccluded hover blocked");
Check(WindowPolicy.AllowPointer(0, 1, true, false, true), "Captured drag across child edge blocked");
Check(!WindowPolicy.AllowPointer(0, 1, true, false), "Lost capture allowed drag onto another app");
Check(!WindowPolicy.AllowPointer(1, 1, true, false, true), "Capture authorized an occluded click");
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
WindowInputBatchTests.Run(Check);

sealed class PolicySeat : IInputSeat
{
    public InputFocus? Focus = new InputFocus(10, 10, 0);
    public bool Allowed = true, Unlocked = true, Alive = true;
    public int Activations, Validations, LiveChecks;

    public bool Activate() { Activations++; return Unlocked; }
    public InputFocus? Observe(bool keyboard, bool acquiring) => Focus;
    public bool Validate() { Validations++; return Allowed; }
    public bool Live() { LiveChecks++; return Alive && Unlocked; }
}
