package dev.daylight.display;

import android.app.AlertDialog;
import android.graphics.Color;
import android.view.*;
import android.widget.*;
import java.io.IOException;
import java.util.List;

// One dialog, one source, one live display attachment. Never owns the
// display or media connections, even if they use this same computer.
final class ControlPanel {
    private final Viewer viewer;
    private final Tailnet route;
    private final AlertDialog dialog;
    private final LinearLayout content, choices;
    private final ScrollView scroll;
    private final TextView message;
    private final Button cancel;
    private InputWire wire;
    private InputDevice keyboard;
    private final android.util.SparseArray<Button> keyboards = new android.util.SparseArray<>();
    private PointPad pad;
    private boolean connecting, live;

    ControlPanel(Viewer viewer, Tailnet route) {
        this.viewer = viewer;
        this.route = route;
        content = new LinearLayout(viewer);
        content.setOrientation(LinearLayout.VERTICAL);
        int gap = dp(20);
        viewer.media.showInControls(content);
        scroll = new ScrollView(viewer);
        LinearLayout body = new LinearLayout(viewer);
        body.setOrientation(LinearLayout.VERTICAL);
        body.setPadding(gap, 0, gap, 0);
        TextView destination = new TextView(viewer);
        destination.setText((route.target.equals("windows") ? "Windows" : "Linux") + " · " + route.host + " · " + route.workspace);
        destination.setSingleLine();
        destination.setEllipsize(android.text.TextUtils.TruncateAt.MIDDLE);
        body.addView(destination);
        message = new TextView(viewer);
        message.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        message.setPadding(0, dp(8), 0, dp(8));
        body.addView(message);
        choices = new LinearLayout(viewer);
        choices.setOrientation(LinearLayout.VERTICAL);
        body.addView(choices);
        scroll.addView(body);
        content.addView(scroll);
        dialog = viewer.showFleetDialog(new AlertDialog.Builder(viewer).setTitle("Control another screen")
                .setView(content).setNegativeButton("Cancel", null), this::release);
        cancel = dialog.getButton(AlertDialog.BUTTON_NEGATIVE);
        cancel.setOnClickListener(v -> stop());
        dialog.setOnCancelListener(d -> release());
        dialog.getWindow().getDecorView().getViewTreeObserver().addOnWindowFocusChangeListener(focus -> {
            if (!focus && connecting) stop();
        });
        message.setText("Choose an input on this device. Nothing is shared until you select a screen.");
        choice("Use as touchpad", () -> discover(null));
        for (int id : InputDevice.getDeviceIds()) {
            InputDevice device = InputDevice.getDevice(id);
            if (device != null && !device.isVirtual() && device.supportsSource(InputDevice.SOURCE_KEYBOARD)
                    && device.getKeyboardType() == InputDevice.KEYBOARD_TYPE_ALPHABETIC) {
                keyboards.put(id, choice("Keyboard: " + device.getName(), () -> discover(device)));
            }
        }
        if (keyboards.size() == 0) {
            TextView hint = new TextView(viewer);
            hint.setText("To type, connect a hardware keyboard and reopen this panel.");
            choices.addView(hint);
        }
    }

    private int dp(int value) { return Math.round(value * viewer.getResources().getDisplayMetrics().density); }
    private Button choice(String text, Runnable action) {
        Button b = new Button(viewer);
        b.setAllCaps(false);
        b.setText(text);
        b.setOnClickListener(view -> action.run());
        choices.addView(b, -1, -2);
        return b;
    }
    private boolean focused() {
        return viewer.resumed && dialog.isShowing() && dialog.getWindow().getDecorView().hasWindowFocus();
    }
    private void discover(InputDevice source) {
        if (wire != null || !focused()) return;
        if (source != null && keyboards.get(source.getId()) == null) return;
        keyboards.clear();
        keyboard = source;
        choices.removeAllViews();
        message.setText("Looking for connected screens…");
        InputWire request = wire = new InputWire(route, source != null, android.os.SystemClock::elapsedRealtimeNanos);
        new Thread(() -> {
            try {
                List<InputWire.Screen> screens = request.screens();
                viewer.runOnUiThread(() -> {
                    if (wire != request || !dialog.isShowing()) return;
                    if (screens.isEmpty()) {
                        failed(request, "No screens are accepting this input. Connect a display and try again.");
                        return;
                    }
                    message.setText("Select a screen to start. On an Android display, press Back to see its ID. Switching away stops control.");
                    for (InputWire.Screen screen : screens) {
                        String label = screen.device + (screen.head < 0 ? "" : " · Head " + screen.head);
                        choice((source == null ? "Point at " : "Type on ") + label, () -> connect(screen, label));
                    }
                });
            } catch (IOException e) {
                String reason = Tailnet.lookupAdvice(e, "Couldn’t list screens. Check the workspace and connection.");
                viewer.runOnUiThread(() -> failed(request, reason));
            }
        }, "List fleet screens").start();
    }
    private void connect(InputWire.Screen screen, String label) {
        if (wire == null || connecting || !focused()) return;
        connecting = true;
        choices.removeAllViews();
        message.setText("Connecting to " + label + "… Input is still local.");
        InputWire request = wire;
        new Thread(() -> {
            try {
                request.run(screen, () -> viewer.runOnUiThread(() -> {
                    if (wire != request) return;
                    if (focused()) activate(label);
                    else stop();
                }));
            } catch (IOException lost) {
                // EOF, stale selection and missing acknowledgments all end control.
            } finally {
                viewer.runOnUiThread(() -> failed(request, "Control ended. Select the screen again to reconnect."));
            }
        }, "Control fleet screen").start();
    }
    private void activate(String label) {
        live = true;
        content.setKeepScreenOn(true);
        cancel.setText("Stop control");
        if (keyboard == null) {
            dialog.setTitle("Touchpad · " + label);
            scroll.setVisibility(View.GONE);
            // Instructions must not consume the touch area in a short split window.
            FrameLayout surface = new FrameLayout(viewer);
            pad = new PointPad(viewer, this::send);
            pad.setBackgroundColor(Color.rgb(52, 61, 69));
            surface.addView(pad, -1, -1);
            TextView hint = new TextView(viewer);
            hint.setPadding(dp(12), dp(8), dp(12), dp(8));
            hint.setTextColor(Color.WHITE);
            hint.setText("Slide to move. Tap to click. Hold and drag. Use two fingers to scroll or tap for right-click.");
            surface.addView(hint, -1, -2);
            content.addView(surface, -1, -1);
        } else {
            dialog.setTitle("Typing on " + label);
            message.setText(keyboard.getName() + " is active. Press Esc or leave this panel to stop.");
            FleetInput.Keys keys = new FleetInput.Keys(this::send);
            dialog.setOnKeyListener((d, code, event) -> {
                if (!live || !focused() || event.getDeviceId() != keyboard.getId()
                        || !event.isFromSource(InputDevice.SOURCE_KEYBOARD)) return false;
                if (code == KeyEvent.KEYCODE_ESCAPE) { stop(); return true; }
                int action = event.getAction();
                return (action == KeyEvent.ACTION_DOWN || action == KeyEvent.ACTION_UP)
                        && keys.key(event.getScanCode(), action == KeyEvent.ACTION_DOWN, event.getRepeatCount() != 0);
            });
        }
    }
    private void send(byte[] record) {
        if (live && (!focused() || !wire.send(record))) stop();
    }
    void deviceChanged(int id) {
        if (keyboard != null && id == keyboard.getId()) stop();
        // A replacement can reuse the old Android device ID. Never let a
        // button that predates the change select it.
        Button stale = keyboards.get(id);
        if (stale != null) {
            keyboards.remove(id);
            stale.setEnabled(false);
            stale.setText("Keyboard changed. Reopen to choose again.");
        }
    }
    private void failed(InputWire request, String reason) {
        if (wire != request) return;
        stop();
        Toast.makeText(viewer, reason, Toast.LENGTH_LONG).show();
    }
    private void release() {
        live = connecting = false;
        if (pad != null) pad.setEnabled(false);
        if (wire != null) wire.close();
        wire = null;
        viewer.media.restoreFromControls(content);
        if (viewer.controller == this) viewer.controller = null;
    }
    void stop() {
        release();
        dialog.dismiss();
    }
}
