package dev.daylight.display;

import java.io.DataInput;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.function.Consumer;

// Decoder callbacks and network reads run on different threads. Keep only a
// fixed window of samples; delayed or dropped frames must not grow the queue.
final class FrameFeedback {
    private static final long OFFER = 0x5346460100L;
    private final Consumer<byte[]> send;
    private volatile boolean active;

    FrameFeedback(Consumer<byte[]> send) { this.send = send; }

    boolean packet(long pts, int length, DataInput in) throws IOException {
        if (pts == OFFER && length == 0) {
            if (!active) {
                reply(12, 0, 0);
                active = true;
            }
            return true;
        }
        if (pts != 4 || length == 0) return false;
        if (!active || length != 4) throw new IOException("Unexpected ping");
        reply(12, in.readInt(), 0);
        return true;
    }
    private void reply(int action, long token, int us) {
        send.accept(ByteBuffer.allocate(7).put((byte)action).putInt((int)token).putShort((short)us).array());
    }
    private static final int MASK = 63;
    private final long[] tags = new long[MASK + 1], starts = new long[MASK + 1];
    private final int[] decode = new int[MASK + 1];
    private int next;

    synchronized void queued(long pts, long now) {
        if (!active) return;
        int slot = next++ & MASK;
        tags[slot] = pts;
        starts[slot] = now;
        decode[slot] = -1;
    }
    private int find(long pts) {
        for (int i = 1; i <= tags.length; i++) {
            int slot = (next - i) & MASK;
            if (tags[slot] == pts) return slot;
        }
        return -1;
    }
    synchronized void decoded(long pts, long now) {
        if (!active) return;
        int slot = find(pts);
        if (slot >= 0) decode[slot] = (int)Math.min(65535L, (now - starts[slot]) / 1000L);
    }
    synchronized void rendered(long pts) {
        if (!active) return;
        int slot = find(pts);
        if (slot < 0 || decode[slot] < 0) return;
        reply(13, pts, decode[slot]);
        decode[slot] = -1;
    }
}
