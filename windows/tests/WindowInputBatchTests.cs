using System;
using System.Collections.Generic;
using System.Threading;
using Screenferry;

internal static class WindowInputBatchTests
{
    public static void Run(Action<bool, string> check)
    {
        var received = new List<byte>();
        using var wake = new AutoResetEvent(false);
        bool accepted = true;
        bool Consume(ReadOnlySpan<byte> record)
        {
            received.AddRange(record.ToArray());
            return accepted;
        }
        var batch = new WindowInputBatch(Consume, 3, wake);
        void Feed(ReadOnlySpan<byte> bytes, bool presented = true)
        {
            bytes.CopyTo(batch.Free.Span);
            batch.Advance(bytes.Length, presented, CancellationToken.None);
        }
        void Expect(ReadOnlySpan<byte> expected, string scenario)
        {
            check(received.ToArray().AsSpan().SequenceEqual(expected), scenario);
            received.Clear();
        }

        byte[] a = [0, 1, 2, 3, 4, 0, 0], b = [0, 5, 6, 7, 8, 0, 0];
        byte[] left = [1, 0, 8, 0, 9, 0, 0], up = [2, 0, 8, 0, 9, 0, 0];
        byte[] right = [8, 0, 8, 0, 9, 0, 0], rightUp = [9, 0, 8, 0, 9, 0, 0];
        byte[] release = [4, 0, 0, 0, 0, 0, 0];
        Feed([.. a, .. left.AsSpan(0, 3)], false);
        Feed(left.AsSpan(3, 1));
        Feed([.. left.AsSpan(4), .. a, .. b]);
        Expect(b, "Input starting before presentation leaked into the session");

        Feed([.. b, .. a, .. left, .. a]);
        Expect([.. a, .. left, .. a], "Click lost its preceding hover or held the last drag sample");
        Feed([.. a, .. b, .. right, .. up, .. a, .. b, .. rightUp.AsSpan(0, 6)]);
        Expect([.. a, .. b, .. right, .. up, .. a, .. b], "Drag collapsed across reads or overlapping holds");
        Feed(rightUp.AsSpan(6));
        Expect(rightUp, "Fragmented button up waited for more input");
        Feed([.. left, .. up.AsSpan(0, 6), 1, .. a, .. b, .. release, .. a, .. b]);
        Expect([.. left, .. up.AsSpan(0, 6), 1, .. a, .. b, .. release, .. b],
            "Malformed up ended a drag or focus loss kept it active");

        foreach (byte[] barrier in new byte[][] {
            [17, 0, 42, 0, 0, 0, 0], [18, 0, 42, 0, 0, 0, 0],
            [5, 0x85, 0, 2, 0xd0, 0, 2], [5, 0x90, 0, 0x89, 0, 0, 2],
            [3, 0, 0, 0, 0, 255, 255], [10, 0, 0, 0, 0, 0, 1], release,
            [0, 0, 0, 0, 0, 0, 1], [0, 0, 0, 0, 0, 1, 0], [255, 0, 0, 0, 0, 0, 0] })
        {
            Feed([.. a, .. b, .. barrier, .. b, .. a, .. b.AsSpan(0, 5)]);
            Expect([.. b, .. barrier, .. a], "Coalesced across a barrier or into a truncated record");
            Feed(b.AsSpan(5));
            Expect(b, "Fragmented pointer move lost");
        }

        byte[] probe = [5, 0x53, 0x46, 0x43, 0x4b, 0, 3];
        byte[] tagged = [1, 0, 8, 0, 9, 0, 1], last = [8, 0, 8, 0, 9, 0x7f, 0xff];
        foreach (int mask in new[] { 0, 1 })
        {
            batch = new WindowInputBatch(Consume, mask, wake);
            Feed([.. probe, .. tagged]);
            Expect([], "A mouse-disabled session dispatched a probe or tagged click");
            check(batch.TakeReceipt(true).IsEmpty && !wake.WaitOne(0), "Mouse-disabled session advertised SFCK");
        }

        batch = new WindowInputBatch(Consume, 2, wake);
        byte[] other = [5, 0x53, 0x46, 0x43, 0x4b, 0, 2];
        Feed([.. other, .. tagged, .. left, .. up]);
        Expect([.. other, .. left, .. up], "Legacy connection accepted an unnegotiated tag or lost a click");
        check(batch.TakeReceipt(true).IsEmpty, "Legacy click produced unsolicited feedback");
        Feed([.. left, .. probe.AsSpan(0, 3)], false);
        Feed(probe.AsSpan(3), false);
        check(wake.WaitOne(0) && batch.TakeReceipt(false).IsEmpty, "Probe lost or READY preceded the first frame");
        Feed([.. tagged, .. probe]);
        Expect([], "Probe took the seat or a tag was dispatched before READY");
        void Reply(byte high, byte low, string scenario)
        {
            check(batch.TakeReceipt(true).Span.SequenceEqual(
                (ReadOnlySpan<byte>)[0, 0, 0, 0, 0x53, 0x46, 0x43, 4, 0, 0, high, low]), scenario);
            check(batch.TakeReceipt(true).IsEmpty, "Receipt repeated without a new press");
        }
        Reply(0, 0, "READY was displaced by an early press");
        Feed([.. tagged, .. a, .. b, .. up]);
        Expect([.. tagged, .. a, .. b, .. up], "Tagged drag was coalesced or release waited for feedback");
        check(wake.WaitOne(0), "Accepted press could not wake a static surface");
        Reply(0, 2, "Accepted press did not return the originating tag");
        Feed([.. probe, .. left, .. up, 1, 0, 0, 0, 0, 0x80, 0]);
        Expect([.. left, .. up], "Duplicate probe changed input or negative tag dispatched");
        check(batch.TakeReceipt(true).IsEmpty, "Duplicate probe or untagged click produced feedback");
        Feed([.. tagged, .. up]);
        accepted = false;
        Feed([.. last, .. rightUp, .. release]);
        Expect([.. tagged, .. up, .. last, .. rightUp, .. release], "Blocked press delayed release");
        Reply(0xff, 0xff, "Latest blocked right click was lost or reported as accepted");

        using var end = new CancellationTokenSource();
        batch = new WindowInputBatch(record => { end.Cancel(); return Consume(record); }, 3, wake);
        byte[] queued = [.. left, .. a, .. up];
        queued.AsSpan().CopyTo(batch.Free.Span);
        try { batch.Advance(queued.Length, true, end.Token); }
        catch (OperationCanceledException) when (end.IsCancellationRequested) { }
        Expect(left, "Dispatched more buffered input after cancellation");
    }
}
