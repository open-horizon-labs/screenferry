package dev.daylight.display;

import android.os.Handler;
import android.os.HandlerThread;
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
    private volatile OutputStream channel;
    private float startX, startY, lastCenter, wheel;
    private boolean dragging, scrolling, tracking;

    private final Runnable toggleOverlays;
    private boolean overlayTap;
    private float secondX, secondY;

    TouchInput(Runnable toggleOverlays) {
        this.toggleOverlays = toggleOverlays;
        writer.start();
        queue = new Handler(writer.getLooper());
    }
    void attach(OutputStream out) {
        channel = out;
        tracking = dragging = scrolling = false;
    }
    void close() { attach(null); writer.quit(); }

    private void send(int kind, float x, float y, int steps, View view) {
        OutputStream out = channel;
        if (out == null) return;
        int nx = Math.round(65535 * Math.max(0f, Math.min(1f, x / view.getWidth())));
        int ny = Math.round(65535 * Math.max(0f, Math.min(1f, y / view.getHeight())));
        byte[] msg = ByteBuffer.allocate(7).put((byte)kind).putShort((short)nx)
                .putShort((short)ny).putShort((short)steps).array();
        queue.post(() -> {
            if (channel != out) return;
            try { out.write(msg); } catch (IOException ignored) { /* session teardown */ }
        });
    }

    void requestResolution(int percent, View view) {
        send(5, 0, 0, percent, view);
    }

    public boolean onTouch(View v, MotionEvent e) {
        if (channel == null) return false;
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
