using System;
using System.Collections.Generic;
using System.Threading;
using Screenferry;

internal static class WindowInputBatchTests
{
    public static void Run(Action<bool, string> check)
    {
        var received = new List<byte>();
        var batch = new WindowInputBatch(record => received.AddRange(record.ToArray()));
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

        using var end = new CancellationTokenSource();
        batch = new WindowInputBatch(record => { received.AddRange(record.ToArray()); end.Cancel(); });
        byte[] queued = [.. left, .. a, .. up];
        queued.AsSpan().CopyTo(batch.Free.Span);
        try { batch.Advance(queued.Length, true, end.Token); }
        catch (OperationCanceledException) when (end.IsCancellationRequested) { }
        Expect(left, "Dispatched more buffered input after cancellation");
    }
}
