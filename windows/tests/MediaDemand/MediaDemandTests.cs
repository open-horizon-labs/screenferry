using System;
using Screenferry;

static void Check(bool valid, string message)
{
    if (!valid) throw new InvalidOperationException(message);
}

Check(MediaDemand.Encode(null, null) == '?', "No observers must not mean all idle");
Check(MediaDemand.Encode(null, true) == 'e' && MediaDemand.Encode(null, false) == 'a',
    "Camera-only reports must not claim audio is idle");
Check(MediaDemand.Encode(0, null) == 'A' && MediaDemand.Encode(3, null) == 'D',
    "Audio-only reports must not claim camera is idle");
Check(MediaDemand.Encode(0, false) == '0' && MediaDemand.Encode(1, true) == '5' &&
    MediaDemand.Encode(2, false) == '2' && MediaDemand.Encode(3, true) == '7', "Role mask changed");

var updates = new MediaDemand.Updates();
Check(updates.Due((byte)'0', 0) && !updates.Due((byte)'0', 200) && updates.Due((byte)'A', 400) &&
    !updates.Due((byte)'A', 1200) && updates.Due((byte)'A', 1400) && updates.Due((byte)'0', 1401),
    "Idle, loss and recovery must send immediately, unchanged samples only on the heartbeat");

Check(!MediaDemand.SingleCamera("\0\0") && !MediaDemand.SingleCamera("one\0two\0\0") &&
    !MediaDemand.SingleCamera("partial\0") && MediaDemand.SingleCamera("one\0\0"),
    "Use cannot be attributed to a missing or ambiguous camera");

const long now = 10 * TimeSpan.TicksPerSecond;
var history = new MediaDemand.CameraHistory(now, 1000);
history.Add(null, null);
history.Add(0L, 0L);
Check(history.Demand == null, "Consent alone is not usage history");
history.Add(1L, 2L);
Check(history.Demand == false, "A completed use establishes idle");
history.Add(3L, 0L);
Check(history.Demand == null, "An open record from a prior boot must not activate the camera");
history.Add(now - 1, 0L);
Check(history.Demand == true, "A current camera consumer must win over other apps' stale history");

foreach (var stop in new object?[] { null, "0", now - 2, now + 1 })
{
    var damaged = new MediaDemand.CameraHistory(now, 1000);
    damaged.Add(1L, 2L);
    damaged.Add(now - 1, stop);
    Check(damaged.Demand == null, "An invalid stop marker must not count as valid idle or active");
}
