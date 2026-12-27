package dev.daylight.display;

import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;
import android.view.InputDevice;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewConfiguration;
import java.io.IOException;
import java.io.OutputStream;
import java.nio.ByteBuffer;

// A second finger claims the gesture before a tap commits. A one-finger
// drag always presses at the original contact point, including a slider thumb.
final class TouchInput implements View.OnTouchListener {
    private final HandlerThread writer = new HandlerThread("USB touch");
    private final Handler queue;
    private final Object pendingInput = new Object();
    private volatile OutputStream channel;
    private float startX, startY, lastCenter, wheel;
    private boolean dragging, scrolling, tracking;
    private FleetInput fleet;
    private float vertical, horizontal;

    private final Runnable toggleOverlays;
    private boolean overlayTap;
    private float secondX, secondY;

    TouchInput(Runnable toggleOverlays) {
        this.toggleOverlays = toggleOverlays;
        writer.start();
        queue = new Handler(writer.getLooper());
    }
    void invalidateFrame() { if (fleet != null) fleet.invalidateFrame(); }
    ViewerWire.Frame frame(int width, int height) {
        return fleet == null ? null : new ViewerWire.Frame(width, height, fleet, !tracking);
    }
    boolean matches(ViewerWire.Frame frame) { return frame.matches(fleet); }
    boolean click(int x, int y) { return !tracking && fleet.click(x, y); }
    void attach(OutputStream out) {
        channel = out;
        fleet = null;
        resetGesture();
    }
    private void resetGesture() {
        tracking = dragging = scrolling = false;
        vertical = horizontal = 0;
    }
    void ready(OutputStream out, int requested) {
        attach(out);
        fleet = new FleetInput(requested, bytes -> {
            // A focus or permission change retires unsent input, even on
            // immediate refocus. Never cancel the host's release (19/0),
            // display feedback, or an unrelated local transport message.
            if (bytes[0] == 19) {
                queue.removeCallbacksAndMessages(pendingInput);
                if (bytes[6] == 0) {
                    write(out, bytes, null);
                    return;
                }
            }
            FleetInput click = bytes.length == 14 ? fleet : null;
            long queued = SystemClock.elapsedRealtime(), epoch = click == null ? 0 : click.generation();
            queue.postDelayed(() -> {
                if (channel != out || (click != null && click.generation() != epoch)) return;
                // A stale up cannot just be dropped: end the old connection
                // so the host releases held keys and buttons on disconnect.
                if (SystemClock.elapsedRealtime() - queued >= 3000) {
                    try { out.close(); } catch (IOException ignored) {}
                    return;
                }
                send(out, bytes, null);
            }, pendingInput, 0);
        });
        write(out, new byte[]{'R'}, null);
    }
    void offer(int mask) {
        if (fleet == null) return;
        int old = fleet.granted();
        fleet.offer(mask);
        if (fleet.granted() != old) resetGesture();
    }
    int granted() { return fleet == null ? 0 : fleet.granted(); }
    void focus(boolean active) {
        if (fleet == null) return;
        if (!active) resetGesture();
        fleet.focus(active);
    }
    boolean key(KeyEvent event) {
        if (fleet == null || !event.isFromSource(InputDevice.SOURCE_KEYBOARD)) return false;
        int action = event.getAction();
        if (action != KeyEvent.ACTION_DOWN && action != KeyEvent.ACTION_UP) return false;
        InputDevice device = event.getDevice();
        if (device == null || device.isVirtual() || device.getKeyboardType() != InputDevice.KEYBOARD_TYPE_ALPHABETIC)
            return false;
        return fleet.key(event.getScanCode(), action == KeyEvent.ACTION_DOWN, event.getRepeatCount() > 0);
    }
    void close() { attach(null); writer.quit(); }

    private void send(int kind, float x, float y, int steps, View view) {
        OutputStream out = channel;
        if (out == null || (fleet != null && !fleet.pointer())) return;
        int nx = Math.round(65535 * Math.max(0f, Math.min(1f, x / view.getWidth())));
        int ny = Math.round(65535 * Math.max(0f, Math.min(1f, y / view.getHeight())));
        if (fleet != null) fleet.point(kind, nx, ny, steps);
        else record(kind, nx, ny, steps, null);
    }

    // Touch, resize and variable-length catalog requests share one ordered writer.
    boolean record(int kind, int x, int y, int value, byte[] payload) {
        OutputStream out = channel;
        if (out == null) return false;
        byte[] msg = ByteBuffer.allocate(7).put((byte)kind).putShort((short)x)
                .putShort((short)y).putShort((short)value).array();
        return write(out, msg, payload);
    }
    boolean write(OutputStream out, byte[] msg, byte[] payload) {
        return queue.post(() -> {
            if (channel == out) send(out, msg, payload);
        });
    }
    private static void send(OutputStream out, byte[] msg, byte[] payload) {
        try {
            out.write(msg);
            if (payload != null) out.write(payload);
        } catch (IOException e) {
            try { out.close(); } catch (IOException ignored) {}
        }
    }

    void requestResolution(int percent, View view) {
        send(5, 0, 0, percent, view);
    }

    boolean mouse(View v, MotionEvent e) {
        if (fleet == null || !fleet.pointer() || !e.isFromSource(InputDevice.SOURCE_MOUSE)) return false;
        float x = e.getX(), y = e.getY();
        switch (e.getActionMasked()) {
            case MotionEvent.ACTION_DOWN:
            case MotionEvent.ACTION_BUTTON_PRESS:
            case MotionEvent.ACTION_BUTTON_RELEASE:
            case MotionEvent.ACTION_UP:
                // Android can report the same click as both touch and generic motion.
                int buttons = e.getButtonState();
                send((buttons & MotionEvent.BUTTON_PRIMARY) != 0 ? 1 : 2, x, y, 0, v);
                send((buttons & MotionEvent.BUTTON_SECONDARY) != 0 ? 8 : 9, x, y, 0, v);
                break;
            case MotionEvent.ACTION_CANCEL:
                send(4, x, y, 0, v);
                break;
            case MotionEvent.ACTION_HOVER_MOVE:
            case MotionEvent.ACTION_MOVE:
                send(0, x, y, 0, v);
                break;
            case MotionEvent.ACTION_SCROLL:
                vertical -= e.getAxisValue(MotionEvent.AXIS_VSCROLL);
                horizontal += e.getAxisValue(MotionEvent.AXIS_HSCROLL);
                if ((int)vertical != 0) send(3, x, y, (int)vertical, v);
                if ((int)horizontal != 0) send(10, x, y, (int)horizontal, v);
                vertical -= (int)vertical;
                horizontal -= (int)horizontal;
                break;
            default:
                return false;
        }
        return true;
    }
    public boolean onTouch(View v, MotionEvent e) {
        if (channel == null) return false;
        if (fleet != null && e.isFromSource(InputDevice.SOURCE_MOUSE)) return mouse(v, e);
        float x = e.getX(), y = e.getY();
        int action = e.getActionMasked();
        int slop = ViewConfiguration.get(v.getContext()).getScaledTouchSlop();
        if (scrolling && e.getPointerCount() == 2 &&
                (Math.hypot(x-startX,y-startY) > slop ||
                 Math.hypot(e.getX(1)-secondX,e.getY(1)-secondY) > slop)) overlayTap = false;
        if (action == MotionEvent.ACTION_DOWN) {
            startX = x; startY = y;
            dragging = scrolling = overlayTap = false;
            tracking = true;
        } else if (!tracking) {
            return true;
        } else if (action == MotionEvent.ACTION_POINTER_DOWN && e.getPointerCount() == 2) {
            overlayTap = !scrolling && !dragging && Math.hypot(x-startX,y-startY) <= slop;
            secondX = e.getX(1); secondY = e.getY(1);
            if (dragging) send(4, x, y, 0, v);
            dragging = false;
            scrolling = true;
            lastCenter = (y + e.getY(1)) / 2;
            wheel = 0;
        } else if (action == MotionEvent.ACTION_POINTER_DOWN) {
            overlayTap = false;
        } else if (action == MotionEvent.ACTION_MOVE && scrolling && e.getPointerCount() == 2) {
            float center = (y + e.getY(1)) / 2;
            wheel += (lastCenter - center) / (32 * v.getResources().getDisplayMetrics().density);
            lastCenter = center;
            int steps = (int)wheel;
            if (steps != 0) {
                wheel -= steps;
                send(3, startX, startY, steps, v);
            }
        } else if (action == MotionEvent.ACTION_MOVE && !scrolling) {
            if (!dragging && Math.hypot(x-startX, y-startY) > ViewConfiguration.get(v.getContext()).getScaledTouchSlop()) {
                send(1, startX, startY, 0, v);
                dragging = true;
            }
            if (dragging) send(0, x, y, 0, v);
        } else if (action == MotionEvent.ACTION_UP) {
            if (!scrolling) {
                if (!dragging) send(1, startX, startY, 0, v);
                send(2, x, y, 0, v);
            }
            if (scrolling && overlayTap &&
                    e.getEventTime()-e.getDownTime() < ViewConfiguration.getLongPressTimeout()) {
                toggleOverlays.run();
            }
            tracking = false;
        } else if (action == MotionEvent.ACTION_CANCEL) {
            send(4, x, y, 0, v);
            tracking = false;
        }
        return true;
    }
}
