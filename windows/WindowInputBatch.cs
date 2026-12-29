using System;
using System.Buffers.Binary;
using System.Threading;

namespace Screenferry;

// One byte-mode pipe read per batch. Only an incomplete record survives a read;
// never hold a complete move (or a release) waiting for another event.
internal sealed class WindowInputBatch(Func<ReadOnlySpan<byte>, bool> consume, int mask, AutoResetEvent wake)
{
    public const int RecordSize = 7;
    private readonly byte[] buffer = new byte[64 * RecordSize];
    private int pending, buttons;
    private bool discardHead, subscribed;

    // The input reader publishes only a tag and outcome, never writes the pipe.
    // Hold READY until the frame writer takes it; thereafter only the latest
    // press matters. A static capture must wake for both kinds of reply.
    private const int Empty = -1, Ready = 0;
    private int receipt = Empty;
    private byte[]? reply;

    private void Publish(int payload)
    {
        if (Interlocked.Exchange(ref receipt, payload) == Empty) wake.Set();
    }

    public ReadOnlyMemory<byte> TakeReceipt(bool presented)
    {
        if (!presented || Volatile.Read(ref receipt) == Empty) return default;
        int payload = Interlocked.Exchange(ref receipt, Empty);
        reply ??= new byte[12];
        BinaryPrimitives.WriteUInt64BigEndian(reply.AsSpan(4), 0x5346430400000000UL | (uint)payload);
        return reply;
    }

    public Memory<byte> Free => buffer.AsMemory(pending);

    public void Advance(int count, bool presented, CancellationToken token)
    {
        pending += count;
        if (pending < RecordSize)
        {
            discardHead |= !presented;
            return;
        }

        int complete = pending - pending % RecordSize;
        for (int offset = 0; offset < complete; offset += RecordSize)
        {
            token.ThrowIfCancellationRequested();
            ReadOnlySpan<byte> remaining = buffer.AsSpan(offset, complete - offset);
            var record = remaining[..RecordSize];
            // SFCK is a capability, not a claim. It may precede presentation;
            // no actual input (even a partial record) gets that exception.
            if (record is [5, 0x53, 0x46, 0x43, 0x4b, 0, 3])
            {
                if (!subscribed && mask is 2 or 3)
                {
                    subscribed = true;
                    Publish(Ready);
                }
                continue;
            }
            if (!presented || (discardHead && offset == 0) || Superseded(remaining, buttons)) continue;

            int tag = record[0] is 1 or 8 ? BinaryPrimitives.ReadInt16BigEndian(record[5..]) : 0;
            if (tag != 0 && (tag < 0 || !subscribed || Volatile.Read(ref receipt) == Ready)) continue;
            bool accepted = consume(record);
            if (tag != 0) Publish((tag << 1) | (accepted ? 0 : 1));

            // A down may have been denied, but never assume a drag ended early.
            buttons = record switch
            {
                [1, ..] => buttons | 1,
                [8, ..] => buttons | 2,
                [2, _, _, _, _, 0, 0] => buttons & ~1,
                [9, _, _, _, _, 0, 0] => buttons & ~2,
                [4, 0, 0, 0, 0, 0, 0] => 0,
                _ => buttons
            };
        }

        pending -= complete;
        discardHead = pending != 0 && !presented;
        if (pending != 0) buffer.AsSpan(complete, pending).CopyTo(buffer);
    }

    internal static bool Superseded(ReadOnlySpan<byte> records, int buttons) =>
        buttons == 0 && records.Length >= 2 * RecordSize
        && Move(records[..RecordSize]) && Move(records.Slice(RecordSize, RecordSize));

    private static bool Move(ReadOnlySpan<byte> record) => record is [0, _, _, _, _, 0, 0];
}
