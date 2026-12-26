package dev.daylight.display;

import android.content.Context;
import android.content.res.Configuration;
import android.os.Handler;
import android.os.Looper;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewConfiguration;
import java.util.function.Consumer;

// One foreground mouse lease. The host, not this View, selects the input role.
final class PointPad extends View {
    private enum Gesture { IDLE, TAP, MOVE, DRAG, TWO_TAP, SCROLL, LAST_FINGER }
    private Gesture gesture = Gesture.IDLE;
    private final Handler timer = new Handler(Looper.getMainLooper());
    private final Consumer<byte[]> sink;
    private final float slopSquared, speed, wheelPixels;
    private float firstX, firstY, secondX, secondY, lastX, lastY;
    private int firstId;
    private float vertical, horizontal;

    // Same virtual surface as fleet_pointer._Pointer. Lifting to reposition
    // the finger never moves the cursor back to the center of the screen.
    private static final int WIDTH = 1920, HEIGHT = 1080;
    private double x = WIDTH / 2, y = HEIGHT / 2;

    PointPad(Context context, Consumer<byte[]> sink) {
        super(context);
        this.sink = sink;
        int slop = ViewConfiguration.get(context).getScaledTouchSlop();
        slopSquared = slop * slop;
        float density = getResources().getDisplayMetrics().density;
        speed = 3 / density;
        wheelPixels = 32 * density;
        setContentDescription("Remote touchpad");
        setClickable(true);
    }

    private void send(int action, int steps) {
        int nx = (int)Math.round(65535 * x / WIDTH);
        int ny = (int)Math.round(65535 * y / HEIGHT);
        sink.accept(new byte[]{(byte)action, (byte)(nx >> 8), (byte)nx, (byte)(ny >> 8),
                (byte)ny, (byte)(steps >> 8), (byte)steps});
    }

    private final Runnable hold = () -> {
        if (gesture == Gesture.TAP) {
            gesture = Gesture.DRAG;
            send(1, 0);
        }
    };

    private void cancel() {
        Gesture previous = gesture;
        gesture = Gesture.IDLE;
        if (previous == Gesture.TAP) timer.removeCallbacks(hold);
        if (previous == Gesture.DRAG) sink.accept(new byte[]{4, 0, 0, 0, 0, 0, 0});
    }

    @Override public void setEnabled(boolean enabled) {
        if (!enabled) cancel();
        super.setEnabled(enabled);
    }

    @Override public void onWindowFocusChanged(boolean focused) {
        if (!focused) cancel();
        super.onWindowFocusChanged(focused);
    }

    @Override protected void onConfigurationChanged(Configuration config) {
        cancel();
        super.onConfigurationChanged(config);
    }

    @Override protected void onSizeChanged(int w, int h, int oldW, int oldH) {
        cancel();
        super.onSizeChanged(w, h, oldW, oldH);
    }

    @Override protected void onDetachedFromWindow() {
        cancel();
        super.onDetachedFromWindow();
    }

    @Override public boolean performClick() {
        if (!isEnabled() || gesture != Gesture.IDLE) return false;
        send(1, 0);
        send(2, 0);
        super.performClick();
        return true;
    }

    // Check each contact, not just the centroid: a pinch isn't a tap.
    private boolean moved(MotionEvent e, int index, float startX, float startY) {
        for (int h = 0; h < e.getHistorySize(); h++) {
            float dx = e.getHistoricalX(index, h) - startX;
            float dy = e.getHistoricalY(index, h) - startY;
            if (dx * dx + dy * dy > slopSquared) return true;
        }
        float dx = e.getX(index) - startX, dy = e.getY(index) - startY;
        return dx * dx + dy * dy > slopSquared;
    }

    private void point(MotionEvent e) {
        if (gesture == Gesture.TAP) {
            if (!moved(e, 0, firstX, firstY)) return;
            timer.removeCallbacks(hold);
            gesture = Gesture.MOVE;
        }
        double nextX = Math.max(0, Math.min(WIDTH, x + (e.getX() - lastX) * speed));
        double nextY = Math.max(0, Math.min(HEIGHT, y + (e.getY() - lastY) * speed));
        lastX = e.getX();
        lastY = e.getY();
        if (x == nextX && y == nextY) return;
        x = nextX;
        y = nextY;
        send(0, 0);
    }

    private void secondFinger(MotionEvent e) {
        int second = e.getActionIndex();
        boolean tap = gesture == Gesture.TAP && !moved(e, 1 - second, firstX, firstY);
        cancel();
        gesture = tap ? Gesture.TWO_TAP : Gesture.SCROLL;
        secondX = e.getX(second);
        secondY = e.getY(second);
        lastX = (e.getX(1 - second) + secondX) / 2;
        lastY = (e.getY(1 - second) + secondY) / 2;
        vertical = horizontal = 0;
    }

    private float wheel(int action, float amount) {
        int steps = (int)amount;
        if (steps != 0) send(action, Math.max(-16, Math.min(16, steps)));
        return amount - steps;
    }

    private void twoFingers(MotionEvent e) {
        int first = e.findPointerIndex(firstId);
        if (first < 0) {
            cancel();
            return;
        }
        if (gesture == Gesture.TWO_TAP && (moved(e, first, firstX, firstY)
                || moved(e, 1 - first, secondX, secondY))) gesture = Gesture.SCROLL;
        if (gesture == Gesture.SCROLL) {
            float cx = (e.getX(0) + e.getX(1)) / 2;
            float cy = (e.getY(0) + e.getY(1)) / 2;
            vertical = wheel(3, vertical + (lastY - cy) / wheelPixels);
            horizontal = wheel(10, horizontal + (lastX - cx) / wheelPixels);
            lastX = cx;
            lastY = cy;
        }
        if (e.getActionMasked() == MotionEvent.ACTION_POINTER_UP) {
            // Don't commit a secondary click until the other finger also lifts.
            if (e.getActionIndex() == first) {
                firstX = secondX;
                firstY = secondY;
            }
            gesture = gesture == Gesture.TWO_TAP ? Gesture.LAST_FINGER : Gesture.IDLE;
        }
    }

    @Override public boolean onTouchEvent(MotionEvent e) {
        if (!isEnabled()) return false;
        int action = e.getActionMasked(), count = e.getPointerCount();
        if (action == MotionEvent.ACTION_CANCEL || (e.getFlags() & MotionEvent.FLAG_CANCELED) != 0) {
            cancel();
        } else if (action == MotionEvent.ACTION_DOWN) {
            cancel();
            if (getParent() != null) getParent().requestDisallowInterceptTouchEvent(true);
            gesture = Gesture.TAP;
            firstId = e.getPointerId(0);
            firstX = lastX = e.getX();
            firstY = lastY = e.getY();
            timer.postDelayed(hold, ViewConfiguration.getLongPressTimeout());
        } else if (gesture == Gesture.IDLE) {
            // Ignore the rest of a canceled sequence until a fresh down.
            return true;
        } else if (gesture == Gesture.TWO_TAP || gesture == Gesture.SCROLL) {
            if (count == 2 && (action == MotionEvent.ACTION_MOVE || action == MotionEvent.ACTION_POINTER_UP))
                twoFingers(e);
            else cancel();
        } else if (gesture == Gesture.LAST_FINGER) {
            if (count != 1 || moved(e, 0, firstX, firstY)) cancel();
            else if (action == MotionEvent.ACTION_UP) {
                gesture = Gesture.IDLE;
                if (e.getEventTime() - e.getDownTime() < ViewConfiguration.getLongPressTimeout()) {
                    send(8, 0);
                    send(9, 0);
                }
            }
        } else if (action == MotionEvent.ACTION_POINTER_DOWN && count == 2) {
            secondFinger(e);
        } else if (count == 1 && (action == MotionEvent.ACTION_MOVE || action == MotionEvent.ACTION_UP)) {
            point(e);
            if (action == MotionEvent.ACTION_UP) {
                Gesture previous = gesture;
                if (previous == Gesture.TAP) timer.removeCallbacks(hold);
                gesture = Gesture.IDLE;
                if (previous == Gesture.TAP) performClick();
                else if (previous == Gesture.DRAG) send(2, 0);
            }
        } else cancel();
        return true;
    }
}
