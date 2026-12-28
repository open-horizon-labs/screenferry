using System;
using System.Threading;

namespace Screenferry;

// One byte-mode pipe read per batch. Only an incomplete record survives a read;
// never hold a complete move (or a release) waiting for another event.
internal sealed class WindowInputBatch(Action<ReadOnlySpan<byte>> consume)
{
    public const int RecordSize = 7;
    private readonly byte[] buffer = new byte[64 * RecordSize];
    private int pending, buttons;
    private bool discardHead;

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
        if (presented)
        {
            for (int offset = discardHead ? RecordSize : 0; offset < complete; offset += RecordSize)
            {
                token.ThrowIfCancellationRequested();
                ReadOnlySpan<byte> remaining = buffer.AsSpan(offset, complete - offset);
                if (Superseded(remaining, buttons)) continue;
                var record = remaining[..RecordSize];

                // Consume remains the authority on validity and injection. A down
                // may have been denied, but never assume a drag ended early.
                consume(record);
                buttons = record switch
                {
                    [1, _, _, _, _, 0, 0] => buttons | 1,
                    [8, _, _, _, _, 0, 0] => buttons | 2,
                    [2, _, _, _, _, 0, 0] => buttons & ~1,
                    [9, _, _, _, _, 0, 0] => buttons & ~2,
                    [4, 0, 0, 0, 0, 0, 0] => 0,
                    _ => buttons
                };
            }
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
