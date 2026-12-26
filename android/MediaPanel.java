package dev.daylight.display;

import android.Manifest;
import android.app.AlertDialog;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.hardware.camera2.*;
import android.media.*;
import android.view.*;
import android.widget.*;
import java.io.IOException;
import java.util.*;

final class MediaPanel {
    static final int PERMISSION = 31;
    private final Viewer viewer;
    final AudioManager audio;
    final CameraManager cameras;
    private final Button join, mute;
    private final TextView status;
    private final LinearLayout bar;
    private MediaSession active, pending;
    private AlertDialog checking;
    private boolean approved;

    MediaPanel(Viewer viewer) {
        this.viewer = viewer;
        audio = viewer.getSystemService(AudioManager.class);
        cameras = viewer.getSystemService(CameraManager.class);
        join = button("Share media");
        join.setOnClickListener(v -> {
            if (!busy()) viewer.chooseTarget("Share media", "Linux media", "Windows audio", this::choose);
        });
        viewer.setup.addView(join);
        bar = new LinearLayout(viewer);
        bar.setGravity(Gravity.CENTER_VERTICAL);
        bar.setBackgroundColor(0xee181818);
        bar.setVisibility(View.GONE);
        status = new TextView(viewer);
        status.setTextColor(Color.WHITE);
        status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        status.setPadding(16, 0, 8, 0);
        bar.addView(status, new LinearLayout.LayoutParams(0, -2, 1));
        mute = button("Mute mic");
        mute.setOnClickListener(v -> {
            if (active == null) return;
            active.wire.mute(!active.wire.muted(), MediaSession.now());
            mute.setText(active.wire.muted() ? "Unmute" : "Mute mic");
            label(active);
        });
        bar.addView(mute);
        Button stop = button("Stop media");
        stop.setOnClickListener(v -> { if (active != null) active.stop(null); });
        bar.addView(stop);
        showOnViewer();
    }
    // A modal controller covers the viewer. Keep the real call controls
    // reachable there rather than duplicating or polling the mute state.
    void showInControls(LinearLayout controls) {
        if (active == null) return;
        viewer.layout.removeView(bar);
        status.setMaxLines(3);
        status.setEllipsize(android.text.TextUtils.TruncateAt.END);
        controls.addView(bar, -1, -2);
    }
    void restoreFromControls(LinearLayout controls) {
        if (bar.getParent() != controls) return;
        controls.removeView(bar);
        status.setMaxLines(Integer.MAX_VALUE);
        status.setEllipsize(null);
        showOnViewer();
    }
    private void showOnViewer() {
        viewer.layout.addView(bar, new FrameLayout.LayoutParams(-1, -2, Gravity.BOTTOM));
    }
    private Button button(String text) {
        Button b = new Button(viewer);
        b.setAllCaps(false);
        b.setText(text);
        return b;
    }
    private void notice(String message) { Toast.makeText(viewer, message, Toast.LENGTH_LONG).show(); }
    private void field(LinearLayout form, String name, View view) {
        TextView label = new TextView(viewer);
        label.setText(name);
        label.setLabelFor(view.getId());
        form.addView(label);
        form.addView(view, -1, -2);
    }
    private final class Choice<T> {
        final List<T> devices = new ArrayList<>();
        final ArrayAdapter<String> names = new ArrayAdapter<>(viewer, android.R.layout.simple_spinner_dropdown_item);
        final Spinner menu = new Spinner(viewer);
        Choice(LinearLayout form, String label) {
            add(null, "Off");
            menu.setId(View.generateViewId());
            menu.setAdapter(names);
            field(form, label, menu);
        }
        void add(T device, String label) { devices.add(device); names.add(label); }
        T selected() { return devices.get(menu.getSelectedItemPosition()); }
    }
    private Choice<AudioDeviceInfo> audioChoice(LinearLayout form, boolean input) {
        Choice<AudioDeviceInfo> choice = new Choice<>(form, input ? "Microphone" : "Speaker");
        int flag = input ? AudioManager.GET_DEVICES_INPUTS : AudioManager.GET_DEVICES_OUTPUTS;
        for (AudioDeviceInfo device : audio.getDevices(flag)) {
            String label;
            switch (device.getType()) {
                case AudioDeviceInfo.TYPE_BUILTIN_MIC: label = "Built-in microphone"; break;
                case AudioDeviceInfo.TYPE_BUILTIN_SPEAKER: label = "Built-in speaker"; break;
                case AudioDeviceInfo.TYPE_BUILTIN_EARPIECE: label = "Earpiece"; break;
                case AudioDeviceInfo.TYPE_USB_HEADSET:
                case AudioDeviceInfo.TYPE_USB_DEVICE:
                case AudioDeviceInfo.TYPE_WIRED_HEADPHONES:
                case AudioDeviceInfo.TYPE_WIRED_HEADSET:
                case AudioDeviceInfo.TYPE_BLUETOOTH_A2DP:
                case AudioDeviceInfo.TYPE_BLUETOOTH_SCO:
                case AudioDeviceInfo.TYPE_BLE_HEADSET:
                case AudioDeviceInfo.TYPE_BLE_SPEAKER: label = device.getProductName().toString(); break;
                default: continue;
            }
            choice.add(device, label + " · " + device.getId());
        }
        return choice;
    }
    private Choice<String> cameraChoice(LinearLayout form) {
        Choice<String> lens = new Choice<>(form, "Camera");
        try {
            for (String id : cameras.getCameraIdList()) {
                Integer facing = cameras.getCameraCharacteristics(id).get(CameraCharacteristics.LENS_FACING);
                String side = Objects.equals(facing, CameraCharacteristics.LENS_FACING_FRONT) ? "Front" :
                        Objects.equals(facing, CameraCharacteristics.LENS_FACING_BACK) ? "Back" : "External";
                lens.add(id, side + " · " + id);
            }
        } catch (CameraAccessException | SecurityException e) { notice("Camera list unavailable."); }
        return lens;
    }
    boolean busy() { return active != null || pending != null || checking != null; }
    private LinearLayout form() {
        LinearLayout form = new LinearLayout(viewer);
        form.setOrientation(LinearLayout.VERTICAL);
        int pad = Math.round(20 * viewer.getResources().getDisplayMetrics().density);
        form.setPadding(pad, 0, pad, 0);
        return form;
    }
    private ScrollView scroll(LinearLayout form) {
        ScrollView scroll = new ScrollView(viewer);
        scroll.addView(form);
        return scroll;
    }
    void choose(Tailnet route) {
        if (busy()) return;
        boolean windows = route.target.equals("windows");
        String title = windows ? "Windows audio" : "Linux media";
        // Query on a disposable connection. The media session gets its own
        // grant for the same fixed destination only after Start sharing.
        Tailnet probe = route.probe();
        AlertDialog progress = checking = viewer.showFleetDialog(new AlertDialog.Builder(viewer)
                .setTitle("Checking " + title)
                .setMessage(route.host + " · " + route.workspace)
                .setOnCancelListener(d -> {
                    if (checking == d) checking = null;
                    probe.cancel();
                }).setNegativeButton("Cancel", (d, which) -> d.cancel()));
        new Thread(() -> {
            Set<String> available;
            String failure = null;
            try (Tailnet request = probe) {
                available = request.mediaRoles();
            } catch (IOException | RuntimeException e) {
                available = null;
                failure = Tailnet.lookupAdvice(e, "Couldn’t check " + title + ". Check the computer and workspace.");
            }
            Set<String> roles = available;
            String reason = failure;
            viewer.runOnUiThread(() -> {
                if (checking != progress) return;
                checking = null;
                if (!progress.isShowing() || viewer.fleetDialog != progress || !viewer.resumed) return;
                progress.dismiss();
                if (roles == null) notice(reason);
                else if (roles.isEmpty()) notice(windows ? "No microphone or speaker is available on this Windows workspace."
                        : "No microphone, speaker or camera is available on this Linux workspace.");
                else devices(route, roles);
            });
        }, "Check media").start();
    }
    private void devices(Tailnet route, Set<String> roles) {
        boolean windows = route.target.equals("windows");
        LinearLayout form = form();
        TextView destination = new TextView(viewer);
        destination.setText(route.host + " · " + route.workspace);
        form.addView(destination);
        Choice<AudioDeviceInfo> mic = roles.contains("mic") ? audioChoice(form, true) : null;
        Choice<AudioDeviceInfo> speaker = roles.contains("speaker") ? audioChoice(form, false) : null;
        Choice<String> lens = roles.contains("camera") ? cameraChoice(form) : null;
        TextView note = new TextView(viewer);
        String destinationName = windows ? "Windows" : "Linux";
        note.setText((mic == null ? "" : "A selected microphone sends live audio to " + destinationName + ". ") +
                (lens == null ? "" : "A selected camera sends live video to " + destinationName + ". ") +
                "Disconnecting the display keeps sharing on. Leaving Screenferry stops sharing.");
        form.addView(note);
        AlertDialog dialog = viewer.showFleetDialog(new AlertDialog.Builder(viewer)
                .setView(scroll(form)).setTitle(windows ? "Windows media" : "Linux media")
                .setNegativeButton("Cancel", null).setPositiveButton("Start sharing", null));
        Button start = dialog.getButton(AlertDialog.BUTTON_POSITIVE);
        start.setEnabled(false);
        AdapterView.OnItemSelectedListener changed = new AdapterView.OnItemSelectedListener() {
            private void update() {
                start.setEnabled((mic != null && mic.menu.getSelectedItemPosition() > 0) ||
                        (speaker != null && speaker.menu.getSelectedItemPosition() > 0) ||
                        (lens != null && lens.menu.getSelectedItemPosition() > 0));
            }
            public void onItemSelected(AdapterView<?> parent, View view, int position, long id) { update(); }
            public void onNothingSelected(AdapterView<?> parent) { update(); }
        };
        if (mic != null) mic.menu.setOnItemSelectedListener(changed);
        if (speaker != null) speaker.menu.setOnItemSelectedListener(changed);
        if (lens != null) lens.menu.setOnItemSelectedListener(changed);
        start.setOnClickListener(v -> {
            if (busy() || !viewer.resumed) return;
            try {
                pending = new MediaSession(this, route, mic == null ? null : mic.selected(),
                        speaker == null ? null : speaker.selected(), lens == null ? null : lens.selected());
                viewer.getPreferences(Viewer.MODE_PRIVATE).edit()
                        .putString("fleetHost", route.host).putString("fleetWorkspace", route.workspace).apply();
            } catch (IllegalArgumentException invalid) { notice(invalid.getMessage()); return; }
            dialog.dismiss();
            List<String> required = new ArrayList<>();
            if (pending.mic != null && !allowed(Manifest.permission.RECORD_AUDIO)) required.add(Manifest.permission.RECORD_AUDIO);
            if (pending.camera != null && !allowed(Manifest.permission.CAMERA)) required.add(Manifest.permission.CAMERA);
            if (required.isEmpty()) permission(true);
            else viewer.requestPermissions(required.toArray(new String[0]), PERMISSION);
        });
    }
    private boolean allowed(String permission) {
        return viewer.checkSelfPermission(permission) == PackageManager.PERMISSION_GRANTED;
    }
    void permission(boolean completed) {
        if (pending == null) return;
        approved = completed && (pending.mic == null || allowed(Manifest.permission.RECORD_AUDIO))
                && (pending.camera == null || allowed(Manifest.permission.CAMERA));
        if (!approved) {
            pending = null;
            notice("Sharing not started. Allow access to the selected devices or leave them off.");
        } else resume();
    }
    void resume() {
        if (!viewer.resumed || !approved || pending == null) return;
        approved = false;
        active = pending;
        pending = null;
        join.setVisibility(View.GONE);
        bar.setVisibility(View.VISIBLE);
        bar.setKeepScreenOn(true);
        status.setText("Connecting to " + target(active));
        mute.setVisibility(View.GONE);
        active.start();
    }
    void pause() {
        if (checking != null) checking.cancel();
        if (active != null) active.stop(null);
    }
    private String target(MediaSession session) {
        Tailnet route = session.wire.route;
        return (route.target.equals("windows") ? "Windows" : "Linux") + " · " + route.host + " · " + route.workspace;
    }
    void stop() { pending = null; approved = false; pause(); }
    private void label(MediaSession session) {
        List<String> roles = new ArrayList<>();
        if (session.mic != null) roles.add(session.wire.muted() ? "Mic muted" : "Mic live");
        if (session.speaker != null) roles.add("Speaker");
        if (session.camera != null) roles.add("Camera live");
        status.setText(String.join(" · ", roles) + "\n" + target(session));
    }
    void live(MediaSession session) {
        if (active != session) return;
        label(session);
        mute.setText("Mute mic");
        mute.setVisibility(session.mic == null ? View.GONE : View.VISIBLE);
    }
    void finished(MediaSession session, String message) {
        if (active != session) return;
        active = null;
        join.setVisibility(View.VISIBLE);
        bar.setVisibility(View.GONE);
        bar.setKeepScreenOn(false);
        if (message != null && viewer.resumed) notice(message);
    }
}
