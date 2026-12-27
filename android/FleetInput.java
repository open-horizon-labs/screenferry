package dev.daylight.display;

import java.util.Arrays;
import java.nio.ByteBuffer;
import java.util.function.Consumer;

// Per-display SFI2 state, owned by the UI thread. No global Android input hooks.
final class FleetInput {
    static final int KEYBOARD = 1, MOUSE = 2;
    private final Consumer<byte[]> sink;
    private final int requested;
    private int granted, selected, buttons;
    private boolean focused;
    private volatile long generation;
    private final Keys keys;

    FleetInput(int requested, Consumer<byte[]> sink) {
        this.requested = requested & (KEYBOARD | MOUSE);
        this.sink = sink;
        keys = new Keys(sink);
    }

    private void record(int action, int x, int y, int value) {
        sink.accept(ByteBuffer.allocate(7).put((byte)action).putShort((short)x)
                .putShort((short)y).putShort((short)value).array());
    }
    int granted() { return granted; }
    boolean pointer() { return (selected & MOUSE) != 0; }
    long generation() { return generation; }
    void invalidateFrame() { generation++; }
    boolean canClick() { return pointer() && buttons == 0; }
    boolean click(int x, int y) {
        if (!canClick()) return false;
        // Queue down and up together so a later cancellation cannot split them.
        ByteBuffer pair = ByteBuffer.allocate(14);
        for (int action = 1; action <= 2; action++)
            pair.put((byte)action).putShort((short)x).putShort((short)y).putShort((short)0);
        sink.accept(pair.array());
        return true;
    }
    void offer(int roles) {
        if (granted != (requested & roles)) invalidateFrame();
        granted = requested & roles;
        select(focused ? granted : 0);
    }
    void focus(boolean active) {
        if (!active) invalidateFrame();
        focused = active;
        select(active ? granted : 0);
    }
    private void select(int mask) {
        if (selected == mask) return;
        // The host releases every held key and button on a selection change.
        selected = mask;
        keys.reset();
        buttons = 0;
        record(19, 0, 0, mask);
    }

    // Physical Android KeyEvent scan codes are Linux evdev codes. Translate
    // only the USB keyboard-page usages supported by both Linux and the VM.
    private static final short[] USB = {
          0, 41, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 45, 46, 42, 43,
         20, 26,  8, 21, 23, 28, 24, 12, 18, 19, 47, 48, 40,224,  4, 22,
          7,  9, 10, 11, 13, 14, 15, 51, 52, 53,225, 49, 29, 27,  6, 25,
          5, 17, 16, 54, 55, 56,229, 85,226, 44, 57, 58, 59, 60, 61, 62,
         63, 64, 65, 66, 67, 83, 71, 95, 96, 97, 86, 92, 93, 94, 87, 89,
         90, 91, 98, 99,  0,  0,100, 68, 69,  0,  0,  0,  0,  0,  0,  0,
         88,228, 84, 70,230,  0, 74, 82, 75, 80, 79, 77, 81, 78, 73, 76,
          0,  0,  0,  0,  0,103,  0, 72,  0,  0,  0,  0,  0,227,231,101
    };
    boolean key(int scan, boolean down, boolean repeat) {
        return (selected & KEYBOARD) != 0 && keys.key(scan, down, repeat);
    }
    // Standalone KEYBOARD1 has no display offer or selection packets.
    static final class Keys {
        private final Consumer<byte[]> sink;
        private final boolean[] held = new boolean[232];
        Keys(Consumer<byte[]> sink) { this.sink = sink; }
        void reset() { Arrays.fill(held, false); }
        boolean key(int scan, boolean down, boolean repeat) {
            if (scan < 0 || scan >= USB.length) return false;
            int usage = USB[scan];
            if (usage == 0) return false;
            if ((!down || !repeat) && held[usage] != down) {
                held[usage] = down;
                sink.accept(new byte[]{(byte)(down ? 17 : 18), 0, 0, 0, 0, 0, (byte)usage});
            }
            return true;
        }
    }
    void point(int action, int x, int y, int value) {
        if (!pointer()) return;
        if (action == 4) {
            if (buttons == 0) return;
            buttons = 0;
        } else if (action == 1 || action == 2 || action == 8 || action == 9) {
            int bit = action < 8 ? 1 : 2;
            boolean down = action == 1 || action == 8;
            if (((buttons & bit) != 0) == down) return;
            buttons ^= bit;
        } else if (action != 0 && action != 3 && action != 10) return;
        record(action, x, y, value);
    }
}
