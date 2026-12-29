using System;
using System.Drawing;
using System.IO;
using Screenferry;

// No broker, HWNDs, capture, real clipboard or interactive session.
static void Check(bool condition, string scenario)
{
    if (!condition) throw new InvalidOperationException(scenario);
}

DesktopFitTests.Run();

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

var title = new System.Text.StringBuilder("Work");
WindowPolicy.PrefixTitle(title, 0, true);
Check(title.ToString() == "[Minimized] Work", "Current desktop minimized label missing");
WindowPolicy.PrefixTitle(title.Clear().Append("Work"), 2, true);
Check(title.ToString() == "[Desktop 2] [Minimized] Work", "Inactive minimized label broke desktop prefix");
WindowPolicy.PrefixTitle(title.Clear().Append("Work"), 2, false);
Check(title.ToString() == "[Desktop 2] Work", "Inactive normal window appears minimized");

foreach (int roles in new[] { 0, 1, 2, 3 })
{
    Check(WindowPolicy.DecodeMask((byte)('0' + roles), out var mask, out var restore)
        && mask == roles && !restore, "Ordinary or agent request gained restore authority");
    bool valid = WindowPolicy.DecodeMask((byte)('0' + roles + WindowPolicy.RestoreFlag), out mask, out restore);
    Check(valid == (roles != 0) && (!valid || (mask == roles && restore)),
        "Explicit restore widened input or admitted view-only");
}
foreach (byte invalid in new byte[] { 0, 3, (byte)'/', (byte)'8', (byte)'9', 255 })
    Check(!WindowPolicy.DecodeMask(invalid, out _, out _), "Malformed restore request accepted");

static void DenyRestore(ref WindowSelection selection, bool requested, string scenario)
{
    try { selection.TakeRestore(true, requested); }
    catch (UnauthorizedAccessException) { return; }
    throw new InvalidOperationException(scenario);
}

var minimized = new WindowSelection(true);
minimized.Listed(100);
Check(minimized.Retain(true) && !minimized.Expired(120099) && minimized.Expired(120100),
    "Minimized selection expired at the timer tick or outlived its listing");
DenyRestore(ref minimized, false, "A passive attach restored the window");
Check(minimized.TakeRestore(true, true), "First explicit minimized selection did not restore");
DenyRestore(ref minimized, true, "A failed first capture granted a second restore");
minimized.Presented();
minimized.Listed(200);
Check(!minimized.Expired(200000) && minimized.Retain(false) && !minimized.Retain(true),
    "Listing lost a live reconnect or retained its token after a later minimize");
DenyRestore(ref minimized, true, "Reconnect restored a subsequently minimized window");
var visible = new WindowSelection(false);
visible.Listed(100);
DenyRestore(ref visible, true, "A window minimized after listing was restored");
var reopened = new WindowSelection(true);
reopened.Listed(100);
Check(reopened.Retain(false) && !reopened.TakeRestore(false, true), "Manual restoration triggered another restore");
DenyRestore(ref reopened, true, "A manually reopened window was restored again");

var owner = (Pid: 42, ThreadId: 8u, Started: 1234L, App: "editor");
Check(WindowPolicy.MatchSelection(inactiveDesktop, inactiveDesktop, owner, owner, 17, 17) == WindowMatch.Verified,
    "Switching desktop revoked the same selected window");
Check(WindowPolicy.MatchSelection(inactiveDesktop, currentDesktop, owner, owner, 17, 17) == WindowMatch.Rejected,
    "A moved window inherited input on a different desktop");
Check(WindowPolicy.MatchSelection(Guid.Empty, inactiveDesktop, owner, owner, 17, 17) == WindowMatch.Rejected,
    "Unidentified current window gained an inactive desktop grant");
Check(WindowPolicy.MatchSelection(inactiveDesktop, Guid.Empty, owner, owner, 17, 17) == WindowMatch.AwaitDesktop,
    "Missing desktop during restore must pause, neither authorize nor disconnect");
Check(WindowPolicy.MatchSelection(Guid.Empty, Guid.Empty, owner, owner, 17, 17) == WindowMatch.Verified,
    "Current-only window failed on a system without desktop lookup");
foreach (var observed in new[] { inactiveDesktop, Guid.Empty })
{
    Check(WindowPolicy.MatchSelection(inactiveDesktop, observed, owner, owner, 17, 0) == WindowMatch.Rejected,
        "Recycled HWND retained the stream during restore");
    Check(WindowPolicy.MatchSelection(inactiveDesktop, observed, owner, null, 17, 17) == WindowMatch.Rejected,
        "Desktop transition bypassed owner protection");
    Check(WindowPolicy.MatchSelection(inactiveDesktop, observed, owner, (42, 8u, 5678L, "editor"), 17, 17) == WindowMatch.Rejected,
        "Replacement process retained a window during restore");
}
Check(WindowFit.Decode(2, 0x8140, 240, 2) == new WindowFit(320, 240), "Mouse-only fit lost minimum size");
Check(WindowFit.Decode(3, 0x9000, 2304, 2) == new WindowFit(4096, 2304), "Maximum fit lost width tag");
foreach (int role in new[] { 0, 1, 6 })
    Check(WindowFit.Decode(role, 0x8500, 720, 2) == null, "Fit accepted without an approved mouse role");
foreach (var (x, y, value) in new[] { (1280, 720, 2), (0x8500, 720, 0), (0x8500, 720, -1),
    (0x8501, 720, 2), (0x8500, 721, 2), (0x813e, 720, 2), (0x8500, 238, 2),
    (0x9402, 720, 2), (0x8500, 2306, 2), (1280, 0x82d0, 2), (0x8500, 0x8000, 2),
    (0x8500, 0x82d1, 2), (0x8500, 0x8902, 2), (0x8500, 0xc2d0, 2), (0x9402, 0x8900, 2) })
    Check(WindowFit.Decode(2, x, y, value) == null, "Malformed fit accepted");
Check(WindowFit.Decode(2, 0x9400, 1600, 2) == new WindowFit(5120, 1600)
    && WindowFit.Decode(2, 0x9400, 2160, 2) == new WindowFit(5120, 2160), "Wide fit rejected");
Check(WindowFit.Resizable(0x10cf0000, 0, "app", out bool plain) && !plain
    && !WindowFit.Resizable(0x10cb0000, 0, "app", out _)
    && !WindowFit.Resizable(0x18cf0000, 0, "app", out _) && !WindowFit.Resizable(0x50cf0000, 0, "app", out _),
    "Fit did not distinguish resizable top-level windows from fixed, disabled or child windows");
Check(WindowFit.Resizable(0x16020000, 0, "Horizon-Client", out bool session) && session
    && !WindowFit.Resizable(0x16020000, 0, "app", out _)
    && !WindowFit.Resizable(0x10cb0000, 0, "horizon-client", out _)
    && !WindowFit.Resizable(0x1e020000, 0, "horizon-client", out _)
    && !WindowFit.Resizable(0x56020000, 0, "horizon-client", out _),
    "Borderless Fit must be exclusive to the enabled top-level Horizon session");
foreach (int buttons in new[] { 1, 2, 3 })
    Check(!WindowFit.Resizable(0x10cf0000, buttons, "app", out _)
        && !WindowFit.Resizable(0x16020000, buttons, "horizon-client", out _), "Fit interrupted a drag");

var work = new Rectangle(-1920, 40, 1920, 1040);
var fit = new WindowFit(1280, 720);
Check(fit.Constrain(work) == fit, "Fit enlarged a smaller requested window");
Check(new WindowFit(4096, 2304).Constrain(work) == new WindowFit(1848, 1040),
    "Height cap distorted the frame or left pixels under the taskbar");
Check(new WindowFit(3840, 1080).Constrain(work) == new WindowFit(1920, 540),
    "Width cap lost ultrawide aspect");
Check(new WindowFit(320, 2304).Constrain(work) == new WindowFit(320, 1040),
    "Aspect cap shrank a narrow window below minimum");
Check(fit.Constrain(new Rectangle(0, 0, 1280, 200)) == null, "Unreachable work area accepted");
Check(fit.Fills(new Rectangle(0, 0, 1281, 721)) && !fit.Fills(work),
    "An odd trailing pixel required restoring a maximized window");
var visibleFrame = new Rectangle(-700, -30, 600, 400);
var outerFrame = new Rectangle(-707, -31, 615, 408);
Check(fit.Place(work, outerFrame, visibleFrame) == new Rectangle(-1287, 39, 1295, 728),
    "Invisible borders shifted the visible frame off its monitor or under the top taskbar");
Check(fit.Place(work, visibleFrame, outerFrame) == null, "Stale DWM frame used during restore");
var horizonWork = new Rectangle(0, 0, 3840, 2112);
var horizonFit = new WindowFit(1900, 1510);
var leftAligned = new Rectangle(0, 0, 1900, 1510);
Check(horizonFit.Place(horizonWork, leftAligned, leftAligned, session) == new Rectangle(970, 0, 1900, 1510),
    "Same-size Horizon fit left the monitor-centered toolbar outside the session");
var centered = new Rectangle(970, 0, 1900, 1510);
var bar = new Rectangle(1479, 0, 881, 40);
Check(WindowFit.Toolbar(centered, bar) && !WindowFit.Toolbar(leftAligned, bar)
    && !WindowFit.Toolbar(centered, bar with { Y = 60 })
    && !WindowFit.Toolbar(centered, bar with { Height = 480 })
    && !WindowFit.Toolbar(centered, bar with { X = 1100 }),
    "Only the contained top-center Horizon connection bar may overlay the desktop");
Check(horizonFit.Place(horizonWork, leftAligned, leftAligned) == leftAligned,
    "Ordinary same-size fit moved the window to Horizon's toolbar");
Check(fit.Place(work, visibleFrame, visibleFrame, session) == new Rectangle(-1600, 40, 1280, 720),
    "Horizon toolbar placement ignored the work area's origin");
var vdiWork = new Rectangle(0, 0, 2560, 1048);
foreach (string app in new[] { "WorkSpacesPersonal", "HORIZON-CLIENT" })
foreach (bool oversize in new[] { false, true })
{
    var desktop = new WindowFit(3816, 1510, oversize).Constrain(vdiWork, app);
    Check(desktop == new WindowFit(2560, 1012), "VDI fit enlarged the container beyond the interactive desktop");
    var placement = desktop!.Value.Place(vdiWork, new Rectangle(0, 0, 3816, 1510), new Rectangle(0, 0, 3816, 1510));
    Check(placement is { } area && vdiWork.Contains(area)
        && WindowPolicy.TargetPoint(area.Left, area.Top, area.Right, area.Bottom, 65535, 65535) == (2559, 1011),
        "VDI bottom-right click landed outside the work area after returning from Oversize");
    Check(new WindowFit(3816, 1554, oversize).Constrain(vdiWork, app) == new WindowFit(2560, 1042),
        "Unpinned VDI fit used the pinned aspect ratio");
    Check(new WindowFit(1280, 720, oversize).Constrain(vdiWork, app) == fit,
        "Smaller VDI viewer lost native sizing");
}
Check(new WindowFit(3816, 1510, true).Constrain(vdiWork, "Editor") == new WindowFit(3816, 1510, true),
    "Ordinary apps lost explicit Oversize");
var oversizedFit = new WindowFit(4096, 2304, Oversize: true);
Check(WindowFit.Decode(2, 0x9000, 0x8900, 2) == oversizedFit && WindowFit.Decode(1, 0x9000, 0x8900, 2) == null,
    "Oversize flag lost or granted to keyboard-only viewer");
Check(oversizedFit.Constrain(work) == oversizedFit && !oversizedFit.Fills(work)
    && oversizedFit.Place(work, outerFrame, visibleFrame) == new Rectangle(-1927, 39, 4111, 2312),
    "Oversize was capped, kept maximized, or lost the visible title bar on a negative-origin monitor");
var hugeWork = new Rectangle(0, 0, 5120, 2160);
foreach (bool oversize in new[] { false, true })
{
    foreach (var wide in new[] { new WindowFit(5120, 1600, oversize), new WindowFit(5120, 1080, oversize) })
        Check(wide.Constrain(hugeWork) == wide, "Fit shrank a wide frame inside the pixel budget");
    var budgeted = new WindowFit(5120, 2160, oversize).Constrain(hugeWork);
    Check(budgeted == new WindowFit(4704, 1984, oversize) && !budgeted!.Value.Fills(hugeWork),
        "Over-budget fit was not scaled proportionally");
    Check(new WindowFit(5120, 1842, oversize).Constrain(hugeWork) == new WindowFit(5114, 1840, oversize),
        "Fit budget ignored macroblock padding");
}
Check(new WindowFit(5120, 2304, Oversize: true).Constrain(work) == new WindowFit(4560, 2052, true),
    "Oversize bypassed the pixel budget");
Check(new WindowFit(2400, 720, Oversize: true).Place(work, new Rectangle(-800, 600, 800, 400),
    new Rectangle(-800, 600, 800, 400)) == new Rectangle(-1920, 360, 2400, 720),
    "Oversize width also pushed a reachable bottom edge off-screen");
Check(fit.Place(work, new Rectangle(-1600, 100, 800, 600), new Rectangle(-1600, 100, 800, 600))
    == new Rectangle(-1600, 100, 1280, 720), "Fit moved an already reachable origin");

foreach (int action in new[] { 0, 2, 4, 5, 9, 18 })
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

foreach (int mask in new[] { 1, 2, 3 })
    Check(WindowPolicy.ClaimRequest(mask, 0x4641, 0x5354, 3), "Interactive claim rejected");
Check(!WindowPolicy.ClaimRequest(0, 0x4641, 0x5354, 3)
    && !WindowPolicy.ClaimRequest(3, 0x4143, 0x5456, 3)
    && !WindowPolicy.ClaimRequest(3, 0x4641, 0x5354, 2)
    && !WindowPolicy.ClaimRequest(1, 0x4641, 0x5355, 3), "A non-claim armed fast input");
foreach (int action in new[] { 1, 8 })
{
    Check(WindowPolicy.AllowPointerRecord(2, action, 0, false, false)
        && WindowPolicy.AllowPointerRecord(3, action, 32767, true, true), "Allowed legacy or tagged press lost");
    Check(!WindowPolicy.AllowPointerRecord(3, action, 1, false, true)
        && !WindowPolicy.AllowPointerRecord(2, action, 1, true, false)
        && !WindowPolicy.AllowPointerRecord(1, action, 1, true, true)
        && !WindowPolicy.AllowPointerRecord(3, action, -1, true, true),
        "A tag bypassed FAST, active ownership, mouse permission or the tag range");
}
foreach (int action in new[] { 0, 2, 9 })
    Check(!WindowPolicy.AllowPointerRecord(3, action, 1, true, true), "A non-press accepted a tag");
Check(WindowPolicy.AllowPointerRecord(3, 3, -1, true, true)
    && WindowPolicy.AllowPointerRecord(2, 10, 1, true, true), "Receipt tags changed wheel dispatch");

var claimed = new InputRoute();
var recipient = new PolicySeat();
Check(!claimed.CanType(recipient), "Typing took control before a claim");
Check(claimed.Prepare(recipient, true, true), "Explicit keyboard claim failed");
for (int i = 0; i < 1000; ++i)
    Check(claimed.CanType(recipient), "Claimed keyboard lost its foreground recipient");
recipient.Focus = null;
Check(!claimed.CanType(recipient), "Typing followed focus into another app");
recipient.Focus = new InputFocus(10, 10, 1);
Check(!claimed.CanType(recipient), "Typing reused a grant across a desktop change");
claimed.Reset();
recipient.Focus = new InputFocus(10, 10, 0);
Check(!claimed.CanType(recipient), "Release left a keyboard grant behind");
Check(recipient.Activations == 1 && recipient.Validations == 1 && recipient.LiveChecks == 0,
    "Typing ran an expensive seat check or tried to reclaim Windows focus");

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
Check(WindowPolicy.OwnsWindow(10, 42, 11, 11, 42, false, verifiedToolbar: true),
    "Horizon bar verified by direct owner and capture bounds rejected as its own root owner");
Check(!WindowPolicy.OwnsWindow(10, 42, 11, 11, 43, true, verifiedToolbar: true)
    && !WindowPolicy.OwnsWindow(10, 42, 11, 12, 42, false, verifiedToolbar: true)
    && !WindowPolicy.OwnsWindow(10, 42, 11, 0, 42, false, verifiedToolbar: true),
    "Toolbar proof overrode a foreign process, different owner or missing ancestor");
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
WindowRegionsTests.Run(Check);
FrameArrivalTests.Run(Check);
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
