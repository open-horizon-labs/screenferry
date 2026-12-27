package dev.daylight.display;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.Typeface;
import android.media.*;
import android.net.*;
import android.os.*;
import android.util.Log;
import android.view.*;
import android.widget.*;
import java.io.*;
import java.nio.ByteBuffer;
import java.net.InetAddress;
import java.util.List;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.LinkedBlockingQueue;

public class Viewer extends Activity implements SurfaceHolder.Callback {
    static final String NAME = "daylight.display.v1";
    FrameLayout layout;
    SurfaceView screen;
    TextView status, parked;
    AppPicker apps;
    Button disconnect;
    int videoWidth, videoHeight;
    volatile int windowWidth, windowHeight;
    LinearLayout setup, routes;
    Button usb, wifi, resume;
    boolean streaming, overlaysHidden;
    Button resolutionButton;
    int resolutionPercent, pendingPercent;
    LinearLayout switching;
    TextView switchLabel;
    final Runnable switchTimeout = () -> {
        clearSwitch();
        screen.setKeepScreenOn(streaming);
        updateOverlays();
        if (streaming) Toast.makeText(this, "Resolution unchanged", Toast.LENGTH_SHORT).show();
        else showStatus("Couldn’t resume the display", "Select a computer to reconnect.");
    };
    ComputerPicker picker;
    LinearLayout computers;
    final String tabletName = Build.MODEL.equals("DC_1") ? "DC-1" : Build.MODEL.replace('_', ' ');
    Session session;
    Tailnet fleet;
    MediaPanel media;
    ControlPanel controller;
    GuestWindowPanel windowPanel;
    Button tailnet;
    volatile android.app.AlertDialog fleetDialog;
    TouchInput touch;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().getDecorView().setSystemUiVisibility(5894);
        layout = new FrameLayout(this);
        layout.addOnLayoutChangeListener((v, l, t, r, b, ol, ot, or, ob) -> {
            if (windowWidth != r - l || windowHeight != b - t) touch.invalidateFrame();
            windowWidth = r - l;
            windowHeight = b - t;
            fitVideo();
            if (apps != null) apps.resize();
            scheduleResize();
        });
        screen = new SurfaceView(this);
        overlaysHidden = getPreferences(MODE_PRIVATE).getBoolean("hideStreamOverlays", false);
        touch = new TouchInput(this::toggleOverlays);
        screen.setOnTouchListener(touch);
        screen.setOnGenericMotionListener(touch::mouse);
        screen.getHolder().addCallback(this);
        layout.addView(screen);
        parked = new TextView(this);
        parked.setGravity(Gravity.CENTER);
        parked.setBackgroundColor(Color.rgb(245, 245, 240));
        parked.setTextColor(Color.rgb(28, 28, 28));
        parked.setTextSize(19);
        parked.setVisibility(View.GONE);
        parked.setOnClickListener(v -> { if (apps != null) apps.show(); });
        layout.addView(parked, -1, -1);
        resolutionButton = new Button(this);
        resolutionButton.setAllCaps(false);
        resolutionButton.setVisibility(View.GONE);
        resolutionButton.setOnClickListener(v -> {
            if (fleet != null) onBackPressed();
            else if (apps != null) apps.show();
            else showDisplayMenu();
        });
        layout.addView(resolutionButton, new FrameLayout.LayoutParams(-2, -2, Gravity.TOP | Gravity.END));
        setup = new LinearLayout(this);
        setup.setOrientation(LinearLayout.VERTICAL);
        setup.setGravity(Gravity.CENTER);
        setup.setBackgroundColor(Color.rgb(245, 245, 240));
        int pad = (int)(18 * getResources().getDisplayMetrics().density);
        setup.setPadding(pad, pad, pad, pad);
        status = new TextView(this);
        status.setTextColor(Color.rgb(28, 28, 28));
        status.setTextSize(19);
        status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        status.setGravity(Gravity.CENTER);
        setup.addView(status);
        LinearLayout computers = new LinearLayout(this);
        computers.setPadding(0, pad, 0, 0);
        computers.setOrientation(LinearLayout.VERTICAL);
        setup.addView(computers);
        this.computers = computers;
        routes = new LinearLayout(this);
        routes.setGravity(Gravity.CENTER);
        routes.setPadding(0,pad,0,0);
        usb = new Button(this);
        usb.setAllCaps(false);
        usb.setText("USB setup");
        usb.setOnClickListener(v -> route(false));
        wifi = new Button(this);
        wifi.setAllCaps(false);
        wifi.setText("Wi-Fi setup");
        wifi.setOnClickListener(v -> route(true));
        routes.addView(usb);
        routes.addView(wifi);
        setup.addView(routes);
        tailnet = new Button(this);
        tailnet.setAllCaps(false);
        tailnet.setText("Connect over Tailscale");
        tailnet.setOnClickListener(v -> chooseFleet(null));
        setup.addView(tailnet);
        resume = new Button(this);
        resume.setAllCaps(false);
        resume.setText("Return to display");
        resume.setOnClickListener(v -> returnToDisplay());
        resume.setVisibility(View.GONE);
        setup.addView(resume);
        disconnect = new Button(this);
        disconnect.setAllCaps(false);
        disconnect.setText("Disconnect");
        disconnect.setVisibility(View.GONE);
        disconnect.setOnClickListener(v -> {
            if (fleet != null) {
                disconnect.setEnabled(false);
                touch.attach(null);
                session.cancelFleet();
            } else if (apps != null && touch.record(5, 0, 0, 0, null)) {
                disconnect.setEnabled(false);
                showStatus("Disconnecting", "Returning windows to the computer…");
            }
        });
        setup.addView(disconnect);
        ScrollView help = new ScrollView(this);
        help.setFillViewport(true);
        FrameLayout stage = new FrameLayout(this);
        stage.setBackgroundColor(Color.rgb(245, 245, 240));
        int panel = Math.min(getResources().getDisplayMetrics().widthPixels,
                Math.round(520 * getResources().getDisplayMetrics().density));
        stage.addView(setup, new FrameLayout.LayoutParams(panel, -2, Gravity.CENTER));
        stage.addOnLayoutChangeListener((v, l, t, r, b, ol, ot, or, ob) -> {
            ViewGroup.LayoutParams p = setup.getLayoutParams();
            int width = Math.min(panel, r - l);
            if (p.width != width) { p.width = width; setup.setLayoutParams(p); }
        });
        help.addView(stage);
        help.setBackgroundColor(Color.TRANSPARENT);
        layout.addView(help);
        onboarding = help;
        // Keep the message near the resolution control, clear of a folding display’s hinge.
        switching = new LinearLayout(this);
        switching.setBackgroundColor(0xcc101417);
        switching.setClickable(true);
        switching.setVisibility(View.GONE);
        LinearLayout row = new LinearLayout(this);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setPadding(pad, pad, pad, pad);
        row.addView(new ProgressBar(this), pad * 2, pad * 2);
        switchLabel = new TextView(this);
        switchLabel.setTextColor(Color.WHITE);
        switchLabel.setTextSize(18);
        switchLabel.setPadding(pad, 0, 0, 0);
        switchLabel.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        row.addView(switchLabel);
        switching.setGravity(Gravity.TOP | Gravity.END);
        switching.addView(row, -2, -2);
        layout.addView(switching, -1, -1);
        media = new MediaPanel(this);
        Button control = new Button(this);
        control.setAllCaps(false);
        control.setText("Control another screen");
        control.setOnClickListener(v -> chooseTarget("Control another screen", "Linux", "Windows", this::controlScreen));
        setup.addView(control);
        showStatus("Choose a computer", "Open a workspace on this tablet. While sharing, tap with two fingers to show or hide overlays. Android Back opens display controls.");
        setContentView(layout);
        // A recreated activity must not replay a dismissed or confirmed launch.
        if (state == null) receiveWorkspace(getIntent());
    }
    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        receiveWorkspace(intent);
    }
    // Use Android's default DNS network (including the VPN), not a pool of
    // blocking getaddrinfo calls that can outlive every cancelled attempt.
    private static Runnable lookup(String host, CompletableFuture<List<InetAddress>> answer) {
        CancellationSignal signal = new CancellationSignal();
        DnsResolver.getInstance().query(null, host, DnsResolver.TYPE_A, DnsResolver.FLAG_EMPTY,
                Runnable::run, signal, new DnsResolver.Callback<List<InetAddress>>() {
                    public void onAnswer(List<InetAddress> addresses, int rcode) {
                        answer.complete(rcode == 0 ? addresses : java.util.Collections.emptyList());
                    }
                    public void onError(DnsResolver.DnsException error) {
                        answer.completeExceptionally(error);
                    }
                });
        return signal::cancel;
    }

    synchronized void receiveWorkspace(Intent intent) {
        if ((intent.getFlags() & Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) != 0) return;
        Tailnet suggestion = Tailnet.workspaceLink(intent.getAction(), intent.getDataString(), Viewer::lookup);
        if (suggestion == null) return;
        if (displayBusy() || media.busy() || fleetDialog != null) {
            Toast.makeText(this, "Finish the current session or request first.", Toast.LENGTH_SHORT).show();
            return;
        }
        chooseFleet(suggestion);
    }
    boolean displayBusy() {
        if (streaming || fleet != null || apps != null || pendingPercent != 0 ||
                (session != null && session.client != null)) return true;
        if (picker != null) {
            for (ComputerPicker.Link link : picker.connected.values())
                if (link.pending || link.active) return true;
        }
        return false;
    }
    @Override public void onStart() {
        super.onStart();
        picker = new ComputerPicker(this, computers);
        picker.render();
        picker.start();
        getSystemService(android.hardware.input.InputManager.class).registerInputDeviceListener(inputDevices, null);
    }
    @Override public void onStop() {
        media.stop();
        getSystemService(android.hardware.input.InputManager.class).unregisterInputDeviceListener(inputDevices);
        picker.close();
        screen.setKeepScreenOn(false);
        super.onStop();
    }
    boolean resumed;
    final android.hardware.input.InputManager.InputDeviceListener inputDevices =
            new android.hardware.input.InputManager.InputDeviceListener() {
        public void onInputDeviceAdded(int id) {}
        public void onInputDeviceChanged(int id) {
            if (controller != null) controller.deviceChanged(id);
        }
        public void onInputDeviceRemoved(int id) {
            if (controller != null) controller.deviceChanged(id);
            // An unplugged keyboard or mouse may never send its final up events.
            touch.focus(false);
            updateInputFocus();
        }
    };
    void updateInputFocus() {
        touch.focus(resumed && hasWindowFocus() && streaming && onboarding.getVisibility() != View.VISIBLE);
    }
    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        if (focused) updateInputFocus();
        else touch.focus(false);
    }
    @Override public void onResume() {
        super.onResume();
        resumed = true;
        media.resume();
        updateInputFocus();
    }
    @Override public void onPause() {
        resumed = false;
        if (controller != null) controller.stop();
        if (windowPanel != null) windowPanel.dismiss();
        media.pause();
        touch.focus(false);
        super.onPause();
    }
    @Override public void onRequestPermissionsResult(int request, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(request, permissions, results);
        if (request == MediaPanel.PERMISSION) media.permission(results.length > 0);
    }
    @Override public boolean dispatchKeyEvent(KeyEvent event) {
        return (fleet != null && touch.key(event)) || super.dispatchKeyEvent(event);
    }
    void returnToDisplay() {
        onboarding.setVisibility(View.GONE);
        updateInputFocus();
    }
    ScrollView onboarding;
    AlertDialog showFleetDialog(AlertDialog.Builder builder) {
        return showFleetDialog(builder, null);
    }
    AlertDialog showFleetDialog(AlertDialog.Builder builder, Runnable closed) {
        AlertDialog dialog = fleetDialog = builder.create();
        // A previous chooser can finish dismissing after the next one opens.
        dialog.setOnDismissListener(d -> {
            if (fleetDialog == d) fleetDialog = null;
            if (closed != null) closed.run();
        });
        dialog.show();
        return dialog;
    }
    private final class WorkspaceForm extends LinearLayout {
        final EditText host = new EditText(Viewer.this), workspace = new EditText(Viewer.this);
        WorkspaceForm(Tailnet suggestion) {
            super(Viewer.this);
            android.content.SharedPreferences prefs = getPreferences(MODE_PRIVATE);
            setOrientation(VERTICAL);
            int pad = Math.round(20 * getResources().getDisplayMetrics().density);
            setPadding(pad, 0, pad, 0);
            for (EditText field : new EditText[]{host, workspace}) {
                field.setId(View.generateViewId());
                field.setSingleLine();
                field.setInputType(android.text.InputType.TYPE_CLASS_TEXT | android.text.InputType.TYPE_TEXT_VARIATION_URI);
                TextView label = new TextView(Viewer.this);
                label.setText(field == host ? "Tailscale computer" : "Workspace");
                label.setLabelFor(field.getId());
                addView(label);
                addView(field);
            }
            host.setHint("machine.tailnet.ts.net");
            host.setText(suggestion == null ? prefs.getString("fleetHost", "") : suggestion.host);
            workspace.setText(suggestion == null ? prefs.getString("fleetWorkspace", "personal") : suggestion.workspace);
        }
        void windowChoice(String platform, String target) {
            Button button = new Button(Viewer.this);
            button.setAllCaps(false);
            button.setText("Choose a " + platform + " app window");
            button.setOnClickListener(v -> {
                AlertDialog dialog = fleetDialog;
                if (!resumed || dialog == null || !dialog.isShowing() || displayBusy()) return;
                String computer = host.getText().toString(), name = workspace.getText().toString();
                try {
                    Tailnet route = GuestWindows.route(computer, name, target, Viewer::lookup);
                    dialog.dismiss();
                    windowPanel = new GuestWindowPanel(Viewer.this, platform, route, link -> openDisplay(link, false));
                } catch (IllegalArgumentException e) {
                    Toast.makeText(Viewer.this, e.getMessage(), Toast.LENGTH_LONG).show();
                }
            });
            addView(button);
        }
        void submit(AlertDialog dialog, boolean windows, boolean keyboard, boolean pointer,
                    java.util.function.Consumer<Tailnet> selected) {
            if (!dialog.isShowing() || dialog != fleetDialog) return;
            Tailnet route;
            try {
                route = new Tailnet(host.getText().toString(), workspace.getText().toString(), windows, keyboard, pointer, Viewer::lookup);
            } catch (IllegalArgumentException e) {
                Toast.makeText(Viewer.this, e.getMessage(), Toast.LENGTH_LONG).show();
                return;
            }
            dialog.dismiss();
            selected.accept(route);
        }
    }
    void chooseTarget(String title, String linux, String windows, java.util.function.Consumer<Tailnet> selected) {
        WorkspaceForm form = new WorkspaceForm(null);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(form);
        AlertDialog dialog = showFleetDialog(new AlertDialog.Builder(this).setTitle(title).setView(scroll)
                .setNegativeButton("Cancel", null).setPositiveButton(linux, null).setNeutralButton(windows, null));
        for (int id : new int[]{AlertDialog.BUTTON_POSITIVE, AlertDialog.BUTTON_NEUTRAL}) {
            dialog.getButton(id).setOnClickListener(v ->
                    form.submit(dialog, id == AlertDialog.BUTTON_NEUTRAL, false, false, selected));
        }
    }
    private void controlScreen(Tailnet route) {
        controller = new ControlPanel(this, route);
    }
    void chooseFleet(Tailnet suggestion) {
        WorkspaceForm form = new WorkspaceForm(suggestion);
        boolean windows = suggestion != null && suggestion.target.equals("windows");
        Button control = null;
        if (suggestion != null) {
            control = new Button(this);
            control.setText("Control another screen");
            control.setAllCaps(false);
            form.addView(control);
        }
        if (suggestion == null || windows) {
            form.windowChoice("Windows", "windows");
            if (suggestion == null) form.windowChoice("Mac", "macos");
        }
        TextView label = new TextView(this);
        label.setText("For a full display:");
        form.addView(label);
        CheckBox keyboard = new CheckBox(this);
        keyboard.setText("Use a hardware keyboard");
        form.addView(keyboard);
        CheckBox pointer = new CheckBox(this);
        pointer.setText("Use touch or a mouse as the pointer");
        form.addView(pointer);
        CheckBox resume = windows ? null : new CheckBox(this);
        if (resume != null) {
            resume.setText("Resume a disconnected workspace if this screen is empty (Open Linux only)");
            resume.setSaveEnabled(false);
            form.addView(resume);
            android.text.TextWatcher clearResume = new android.text.TextWatcher() {
                public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
                public void onTextChanged(CharSequence s, int start, int before, int count) {}
                public void afterTextChanged(android.text.Editable s) { resume.setChecked(false); }
            };
            form.host.addTextChangedListener(clearResume);
            form.workspace.addTextChangedListener(clearResume);
        }
        ScrollView scroll = new ScrollView(this);
        scroll.addView(form);
        AlertDialog dialog = showFleetDialog(new AlertDialog.Builder(this)
                .setTitle("Connect over Tailscale").setView(scroll)
                .setPositiveButton(windows ? "Open Windows" : "Open Linux", null)
                .setNegativeButton("Cancel", null)
                .setNeutralButton(suggestion == null ? "Open Windows" : windows ? "Check audio" : "Media only", null));
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v ->
                form.submit(dialog, windows, keyboard.isChecked(), pointer.isChecked(),
                        link -> openDisplay(link, resume != null && resume.isChecked())));
        Button alternate = dialog.getButton(AlertDialog.BUTTON_NEUTRAL);
        if (control == null) {
            alternate.setOnClickListener(v ->
                    form.submit(dialog, true, keyboard.isChecked(), pointer.isChecked(), link -> openDisplay(link, false)));
        } else {
            // Display input checkboxes never preselect a standalone input or media role.
            control.setOnClickListener(v -> form.submit(dialog, windows, false, false, this::controlScreen));
            alternate.setOnClickListener(v -> form.submit(dialog, windows, false, false, media::choose));
        }
    }
    private void openDisplay(Tailnet link, boolean resume) {
        if (session == null || displayBusy() || !session.startFleet(link, resume)) {
            Toast.makeText(this, "Display busy. Try again when the tablet is ready.", Toast.LENGTH_SHORT).show();
            return;
        }
        getPreferences(MODE_PRIVATE).edit().putString("fleetHost", link.host)
                .putString("fleetWorkspace", link.workspace).apply();
    }
    void toggleOverlays() {
        if (!streaming) return;
        overlaysHidden = !overlaysHidden;
        getPreferences(MODE_PRIVATE).edit().putBoolean("hideStreamOverlays", overlaysHidden).apply();
        updateOverlays();
    }
    void updateOverlays() {
        resolutionButton.setText(fleet != null ? (fleet.isWindow() ? "Window controls" : "Display controls") : apps != null ? "Apps" :
                "Resolution · " + (resolutionPercent == 100 ? "Native" : resolutionPercent + "%"));
        resolutionButton.setVisibility(streaming && (!overlaysHidden || parked.isShown()) ? View.VISIBLE : View.GONE);
        disconnect.setVisibility(apps == null && fleet == null ? View.GONE : View.VISIBLE);
        disconnect.setText(fleet != null && !streaming ? "Cancel" : "Disconnect");
    }
    void resetApps() {
        if (apps != null) apps.close();
        apps = null;
        disconnect.setEnabled(true);
        parked.setVisibility(View.GONE);
        layout.removeCallbacks(resize);
    }
    void fitVideo() {
        if (videoWidth == 0 || windowWidth <= 0 || windowHeight <= 0) return;
        double fit = Math.min((double)windowWidth / videoWidth, (double)windowHeight / videoHeight);
        int width = (int)Math.round(videoWidth * fit), height = (int)Math.round(videoHeight * fit);
        ViewGroup.LayoutParams p = screen.getLayoutParams();
        if (p.width != width || p.height != height)
            screen.setLayoutParams(new FrameLayout.LayoutParams(width, height, Gravity.CENTER));
    }
    final Runnable resize = () -> {
        if (!streaming || pendingPercent != 0 || windowWidth < 320 || windowHeight < 240) return;
        int[] size = preferredSize(windowWidth, windowHeight);
        if (size != null) touch.record(5, size[0], size[1], 2, null);
    };
    void scheduleResize() {
        layout.removeCallbacks(resize);
        if (streaming) layout.postDelayed(resize, 250);
    }
    void clearSwitch() {
        switching.removeCallbacks(switchTimeout);
        pendingPercent = 0;
        switching.setVisibility(View.GONE);
    }
    void beginSwitch(int percent) {
        if (pendingPercent != 0) return;
        pendingPercent = percent;
        onboarding.setVisibility(View.GONE);
        switching.setVisibility(View.VISIBLE);
        switchLabel.setText(percent == 100 ? "Switching to native resolution…" : "Switching to " + percent + "%…");
        switching.postDelayed(switchTimeout, 20000);
    }
    void showDisplayMenu() {
        PopupMenu menu = new PopupMenu(this, resolutionButton);
        for (int percent : new int[]{100, 75, 50})
            menu.getMenu().add(1, percent, 0, percent == 100 ? "Native" : percent + "%");
        menu.getMenu().setGroupCheckable(1, true, true);
        menu.getMenu().findItem(resolutionPercent).setChecked(true);
        menu.getMenu().add(0, 1, 1, "Hide overlays");
        menu.setOnMenuItemClickListener(item -> {
            if (item.getItemId() == 1) toggleOverlays();
            else if (streaming && pendingPercent == 0 && item.getItemId() != resolutionPercent) {
                beginSwitch(item.getItemId());
                touch.requestResolution(item.getItemId(), screen);
            }
            return true;
        });
        menu.show();
    }
    @Override public void onBackPressed() {
        if (streaming) {
            if (onboarding.getVisibility() == View.VISIBLE) returnToDisplay();
            else if (fleet != null) {
                int grants = touch.granted();
                String input = grants == 0 ? "View only" : grants == FleetInput.KEYBOARD ? "Hardware keyboard" :
                        grants == FleetInput.MOUSE ? "Touch or mouse" : "Hardware keyboard and pointer";
                showFleetControls(fleet, input + " · Input pauses while these controls are open.");
            }
            else showStatus("Display controls", "Tap with two fingers to show or hide overlays. Drag with two fingers to scroll.");
        } else super.onBackPressed();
    }
    private void showFleetControls(Tailnet display, String input) {
        if (display.isWindow()) {
            showStatus("App window · " + display.host, input);
            return;
        }
        showStatus(display.host, input);
        // Match the ID on a second device without opening another display
        // or exposing the private DATA ticket.
        new Thread(() -> {
            try (Tailnet query = display.probe();
                 java.net.Socket peer = query.channel(query.resolve(),
                         (javax.net.ssl.SSLSocketFactory)javax.net.ssl.SSLSocketFactory.getDefault(), "ID", "")) {
                String reply = Tailnet.reply(peer);
                if (!reply.matches("ID [a-f0-9]{16}")) return;
                runOnUiThread(() -> {
                    if (fleet == display && streaming && onboarding.getVisibility() == View.VISIBLE)
                        showStatus(display.host, "Screen " + reply + "\n" + input);
                });
            } catch (IOException ignored) {
                // Display controls remain usable if the separate lookup fails.
            }
        }, "Identify fleet display").start();
    }
    void wirelessSettings() {
        showStatus("Pair over Wi-Fi", "Open Wireless debugging and tap Pair device with pairing code. On your computer choose Find Wi-Fi tablet and enter the code. Then return here.");
        try { startActivity(new android.content.Intent(android.provider.Settings.ACTION_APPLICATION_DEVELOPMENT_SETTINGS)); }
        catch (android.content.ActivityNotFoundException ignored) {}
    }
    void route(boolean wireless) {
        String instructions = wireless
            ? "On this tablet, open Developer options → Wireless debugging.\nTap Pair device with pairing code. On the computer choose Find Wi-Fi tablet and enter the code."
            : "Connect a USB data cable. Enable USB debugging in Developer options, then allow this computer.\nSelect " + tabletName + " in Screenferry on the computer.";
        showStatus(wireless ? "Connect over Wi-Fi" : "Connect by USB", instructions);
    }
    void showStatus(String title, String detail) {
        if (pendingPercent != 0) return;
        android.text.SpannableString text = new android.text.SpannableString(title + "\n\n" + detail);
        text.setSpan(new android.text.style.StyleSpan(Typeface.BOLD), 0, title.length(), 0);
        text.setSpan(new android.text.style.RelativeSizeSpan(1.5f), 0, title.length(), 0);
        routes.setVisibility(streaming || fleet != null ? View.GONE : View.VISIBLE);
        tailnet.setVisibility(routes.getVisibility());
        status.setText(text);
        onboarding.setVisibility(View.VISIBLE);
        touch.focus(false);
    }
    @Override public void onDestroy() {
        if (fleetDialog != null) fleetDialog.dismiss();
        touch.close();
        super.onDestroy();
    }
    public void surfaceCreated(SurfaceHolder holder) {
        session = new Session(holder.getSurface());
        session.start();
    }
    public void surfaceChanged(SurfaceHolder h, int f, int w, int height) {
        touch.invalidateFrame();
    }
    public void surfaceDestroyed(SurfaceHolder h) {
        clearSwitch();
        resetApps();
        touch.attach(null);
        if (session != null) session.shutdown();
        session = null;
        fleet = null;
        screen.setKeepScreenOn(false);
        streaming = false;
        resume.setVisibility(View.GONE);
        updateOverlays();
        showStatus("Choose a computer", "Select a computer to start sharing.");
    }

    static MediaCodecInfo decoderFor(int width,int height) {
        for (MediaCodecInfo info : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
            if (info.isEncoder() || !info.isHardwareAccelerated()) continue;
            for (String type : info.getSupportedTypes())
                if (type.equals("video/avc") && info.getCapabilitiesForType(type)
                        .getVideoCapabilities().isSizeSupported(width,height)) return info;
        }
        return null;
    }

    static int[] preferredSize(int width, int height) {
        int w = width & ~1, h = height & ~1;
        while (w >= 320 && h >= 240) {
            if (decoderFor(w, h) != null) return new int[]{w, h};
            w = (w * 3 / 4) & ~1;
            h = (height * w / width) & ~1;
        }
        return null;
    }

    // One report per tailnet attempt. The codec callback can close DATA while
    // the reader is blocked: keep the original failure, not the resulting EOF.
    static final class DisplayReport {
        enum Stage {
            CONNECT("Couldn't connect."), HEADER("Couldn't open the display."),
            FIRST_FRAME("No picture appeared."), STREAM("Display interrupted.");

            final String title;
            Stage(String title) { this.title = title; }
        }
        enum Cause {
            DECLINED("The computer declined the request. Check the workspace and selected controls."),
            HOST("The computer couldn't start the display. Check its display service."),
            HANDSHAKE("Display setup failed. Check the computer’s Screenferry version."),
            VERIFY("Secure setup failed. Check the computer’s Tailscale name and certificate."),
            ADDRESS(Tailnet.ADDRESS),
            DNS_TIMEOUT(Tailnet.DNS_TIMEOUT),
            TIMEOUT("The computer didn't respond in time. Reconnect in Tailscale and check the display service."),
            NETWORK("Open Tailscale and reconnect on this device. Check that the computer is online in Tailscale."),
            EOF("The display connection closed unexpectedly. Check the computer and reconnect."),
            ENDED("The computer ended the display."),
            FORMAT("Invalid display stream. Check for Screenferry updates on both devices."),
            NO_DECODER("This tablet needs a hardware H.264 decoder to show the desktop."),
            SIZE("This tablet can't decode that screen size. Try a smaller display."),
            STALL("The tablet’s video decoder stopped responding. Reconnect to restart it."),
            DECODER("The tablet’s video decoder failed. Close other video apps and reconnect."),
            OTHER("Reconnect to try again.");

            final String advice;
            Cause(String advice) { this.advice = advice; }
        }

        volatile Stage stage = Stage.CONNECT;
        private String message, diagnostic;
        private boolean lostSocket;

        boolean canRecover(Tailnet link, long sinceRecovery, boolean cancelled) {
            return !cancelled && lostSocket && !link.isWindow() && link.input == 0 && link.target.equals("windows")
                    && sinceRecovery >= 15000;
        }

        static boolean replaced(int before, int after) {
            return before > 0 && after > 0 && before != after;
        }

        private static Cause classify(Exception error) {
            String text = error.getMessage();
            if (error instanceof java.net.ProtocolException) {
                if ("The computer declined this workspace or selection.".equals(text)) return Cause.DECLINED;
                if ("The computer couldn't start the display.".equals(text)) return Cause.HOST;
                return Cause.HANDSHAKE;
            }
            if (error instanceof java.net.UnknownHostException) return Cause.ADDRESS;
            if (error instanceof Tailnet.LookupTimeout) return Cause.DNS_TIMEOUT;
            if (error instanceof java.net.SocketTimeoutException) return Cause.TIMEOUT;
            if (error instanceof javax.net.ssl.SSLPeerUnverifiedException ||
                    error instanceof javax.net.ssl.SSLHandshakeException) return Cause.VERIFY;
            if (error instanceof EOFException) return Cause.EOF;
            if (error instanceof MediaCodec.CodecException) return Cause.DECODER;
            if (!(error instanceof IOException)) return Cause.OTHER;
            if (error.getClass() != IOException.class) return Cause.NETWORK;
            // Only match fixed local errors. Never echo exception or peer text.
            if ("Decoder timed out".equals(text)) return Cause.STALL;
            if ("Decoder stopped".equals(text)) return Cause.DECODER;
            if ("No hardware AVC decoder".equals(text)) return Cause.NO_DECODER;
            if ("Unsupported stream dimensions".equals(text)) return Cause.SIZE;
            if ("Unknown stream".equals(text) || "Invalid frame length".equals(text) ||
                    "Unexpected app picker".equals(text) || "Unexpected ping".equals(text)) return Cause.FORMAT;
            return Cause.NETWORK;
        }

        synchronized void fail(Exception error) {
            if (diagnostic == null) fail(classify(error), error);
        }

        synchronized void fail(Cause cause, Exception error) {
            if (diagnostic != null) return;
            Stage at = stage;
            lostSocket = at == Stage.STREAM && cause == Cause.NETWORK && error instanceof java.net.SocketException;
            message = cause == Cause.ENDED ? cause.advice : at.title + " " + cause.advice;
            String type = error.getClass().getSimpleName();
            diagnostic = "Tailnet display stage=" + at + " cause=" + cause + " type=" + type.substring(0, Math.min(48, type.length()));
            if (error instanceof MediaCodec.CodecException)
                diagnostic += " code=" + ((MediaCodec.CodecException)error).getErrorCode();
        }

        String diagnostic(boolean cancelled) { return cancelled ? null : diagnostic; }
        String message(boolean cancelled) {
            return cancelled || message == null ? "Display disconnected." : message;
        }
    }

    interface Timeout { void set(int ms) throws IOException; }

    // SO_TIMEOUT alone starts over for every fragment, even within one DCS6
    // record. Check buffered reads too: the tablet can sleep with data queued.
    static final class DisplayInput extends FilterInputStream {
        private final Timeout timeout;
        private final java.util.function.LongSupplier clock;
        private long deadline, lastRead;
        private int configured;

        DisplayInput(InputStream stream, Timeout timeout, java.util.function.LongSupplier clock) {
            super(new BufferedInputStream(stream));
            this.timeout = timeout;
            this.clock = clock;
            lastRead = clock.getAsLong();
            next(20000);
        }

        void next(int budget) {
            // Time spent off-thread since the last byte counts against the next record.
            deadline = lastRead + budget;
        }

        private long check() throws java.net.SocketTimeoutException {
            long now = clock.getAsLong();
            if (now >= deadline) throw new java.net.SocketTimeoutException();
            return now;
        }

        private void prepare() throws IOException {
            int remaining = (int)(deadline - check());
            if (remaining != configured) {
                timeout.set(remaining);
                configured = remaining;
            }
        }

        @Override public int read() throws IOException {
            prepare();
            int value = in.read();
            lastRead = check();
            return value;
        }

        @Override public int read(byte[] bytes, int offset, int length) throws IOException {
            prepare();
            int count = in.read(bytes, offset, length);
            lastRead = check();
            return count;
        }
    }

    class Session extends Thread {
        final Surface surface;
        volatile boolean stopped;
        volatile Closeable client;
        volatile boolean cancelled;
        final LocalListener listener = new LocalListener(NAME);
        long lastRecovery = -15000;
        Session(Surface s) { surface = s; }
        void message(String text) {
            runOnUiThread(() -> { if (session != this || fleet != null) return;
                if (!text.isEmpty()) resetApps();
                streaming = text.isEmpty();
                screen.setKeepScreenOn(streaming || pendingPercent != 0);
                updateOverlays();
                picker.render();
                resume.setVisibility(streaming ? View.VISIBLE : View.GONE);
                if (streaming) onboarding.setVisibility(View.GONE);
                else showStatus("Choose a computer", text); });
        }
        synchronized boolean startFleet(Tailnet link, boolean resume) {
            if (stopped || client != null) return false;
            client = fleet = link;
            cancelled = false;
            picker.render();
            updateOverlays();
            showStatus("Connecting", link.isWindow() ? "Opening the selected app window…" :
                    "Opening " + (link.target.equals("linux") ? "Linux" : "Windows") + " over Tailscale…");
            new Thread(() -> {
                DisplayReport report = new DisplayReport();
                InetAddress local = null;
                int tunnel = 0;
                try (Tailnet lease = link) {
                    java.net.Socket video = lease.connect(resume);
                    if (!link.isWindow() && link.input == 0 && link.target.equals("windows")) {
                        local = video.getLocalAddress();
                        tunnel = tunnelIndex(local);
                    }
                    report.stage = DisplayReport.Stage.HEADER;
                    decode(link, video.getInputStream(), video.getOutputStream(), video::setSoTimeout, report);
                } catch (Exception e) {
                    report.fail(e);
                }
                // Android may replace several tun devices in one route refresh.
                // Hold this display slot, never the failed socket, as it settles.
                boolean changed = tunnel > 0 && report.canRecover(link,
                        SystemClock.elapsedRealtime() - lastRecovery, cancelled)
                        && awaitTunnel(link) && DisplayReport.replaced(tunnel, tunnelIndex(local));
                runOnUiThread(() -> finishFleet(link, report, changed));
            }, "Tailscale display").start();
            return true;
        }
        private int tunnelIndex(InetAddress address) {
            if (address == null || !Tailnet.tailnetAddress(address)) return 0;
            try {
                java.net.NetworkInterface net = java.net.NetworkInterface.getByInetAddress(address);
                return net == null ? 0 : net.getIndex();
            } catch (java.net.SocketException | SecurityException unavailable) {
                return 0;
            }
        }
        private synchronized boolean awaitTunnel(Tailnet link) {
            if (cancelled || stopped) return false;
            runOnUiThread(() -> {
                if (session != this || fleet != link || cancelled) return;
                touch.attach(null);
                streaming = false;
                resume.setVisibility(View.GONE);
                updateOverlays();
                showStatus("Display interrupted", "Checking the Tailscale connection…");
            });
            long until = SystemClock.elapsedRealtime() + 1800;
            try {
                while (!cancelled && !stopped) {
                    long left = until - SystemClock.elapsedRealtime();
                    if (left <= 0) return true;
                    wait(left);
                }
            } catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
            }
            return false;
        }
        private synchronized void finishFleet(Tailnet link, DisplayReport report, boolean changed) {
            if (session != this || fleet != link) return;
            touch.attach(null);
            client = null;
            fleet = null;
            String diagnostic = report.diagnostic(cancelled);
            if (diagnostic != null) Log.i("DaylightDisplay", diagnostic);
            if (changed && !cancelled && !stopped && hasWindowFocus() && surface.isValid()) {
                // Fresh CONTROL, proof and authorization. No resume, input or media.
                lastRecovery = SystemClock.elapsedRealtime();
                if (startFleet(link.probe(), false)) {
                    showStatus("Reconnecting", "Tailscale changed. Reopening Windows view only…");
                    return;
                }
            }
            message(link.isWindow() && !cancelled && report.stage == DisplayReport.Stage.HEADER
                    ? "The window is unavailable. Refresh the list and choose an open window."
                    : report.message(cancelled));
        }
        synchronized void cancelFleet() {
            cancelled = true;
            notifyAll();
            fleet.cancel();
        }
        synchronized void shutdown() {
            stopped = true;
            if (client instanceof Tailnet) cancelFleet();
            else if (client != null) try { client.close(); } catch (IOException ignored) {}
            try { listener.close(); } catch (IOException e) { Log.w("DaylightDisplay", "Close display listener", e); }
        }
        public void run() {
            try (LocalListener server = listener) {
                while (!stopped) {
                    // A failed bind or accept ends this listener, not just one stream.
                    LocalSocket incoming = server.accept();
                    try (LocalSocket socket = incoming) {
                        if (!LocalListener.permits(socket.getPeerCredentials().getUid())) continue;
                        synchronized (this) {
                            if (stopped) return;
                            // Reserve the display atomically with respect to a workspace handoff.
                            synchronized (Viewer.this) {
                                if (client != null || fleetDialog != null) continue;
                                client = socket;
                            }
                        }
                        decode(socket, socket.getInputStream(), socket.getOutputStream(), socket::setSoTimeout, null);
                    } catch (Exception e) {
                        if (!stopped) {
                            Log.i("DaylightDisplay", "Stream ended", e);
                            if ("Unsupported stream dimensions".equals(e.getMessage()))
                                message("This screen size exceeds the tablet’s decoder. On your computer, choose A separate workspace.");
                            else if ("Unknown stream".equals(e.getMessage()))
                                message("Update Screenferry on this tablet and the computer, then reconnect.");
                            else if ("No hardware AVC decoder".equals(e.getMessage()))
                                message("This tablet needs a hardware H.264 decoder to show the desktop.");
                            else message("Select a computer below or start sharing from the desktop tray.");
                        }
                    } finally {
                        if (client instanceof LocalSocket) {
                            client = null;
                            runOnUiThread(() -> { if (session == this && fleet == null) touch.attach(null); });
                        }
                    }
                }
            } catch (IOException e) { if (!stopped) message(e.toString()); }
        }
        void decode(Closeable socket, InputStream stream, OutputStream output, Timeout timeout, DisplayReport report) throws Exception {
            int[] size = preferredSize(windowWidth, windowHeight);
            if (size == null) throw new IOException("No hardware AVC decoder");
            DataOutputStream control = new DataOutputStream(output);
            DisplayInput remote = report == null ? null : new DisplayInput(stream, timeout, SystemClock::elapsedRealtime);
            DataInputStream input = new DataInputStream(remote == null ? new BufferedInputStream(stream) : remote);
            if (remote == null) timeout.set(20000);
            control.write(ByteBuffer.allocate(5).put((byte)6).putShort((short)size[0]).putShort((short)size[1]).array());
            if (input.readInt() != 0x44435336) throw new IOException("Unknown stream");
            int width=input.readUnsignedShort(), height=input.readUnsignedShort();
            int percent=input.readUnsignedByte();
            if (percent!=50 && percent!=75 && percent!=100) throw new IOException("Unknown stream");
            MediaCodecInfo choice=decoderFor(width,height);
            control.writeByte(choice == null ? 'N' : 'Y');
            if (choice == null) throw new IOException("Unsupported stream dimensions");
            if (report != null) report.stage = DisplayReport.Stage.FIRST_FRAME;
            Connection connection = new Connection(socket, control, percent, report);
            byte[] transfer = new byte[32768];
            boolean receiving = false;
            Decoder decoder = null;
            try {
                connection.geometry(width, height);
                while (!stopped) {
                    if (remote != null) remote.next(receiving ? 10000 : 20000);
                    int length = input.readInt();
                    long pts = input.readLong();
                    if (!receiving) {
                        if (remote != null) remote.next(10000);
                        else timeout.set(10000);
                        receiving = true;
                    }
                    if (connection.remote && connection.acknowledged && connection.feedback.packet(pts, length, input)) continue;
                    if (length == 0) {
                        if (pts == 1) {
                            EOFException end = new EOFException();
                            if (report != null) report.fail(DisplayReport.Cause.ENDED, end);
                            throw end;
                        }
                        if (connection.remote && (pts & ~7L) == 0x5346490200L) {
                            connection.ui(() -> { if (connection.acknowledged) touch.offer((int)pts & 7); });
                        } else if (pts == 6 || pts == 7) {
                            if (connection.remote) throw new IOException("Unexpected app picker");
                            if (pts == 7 && decoder != null) { decoder.close(); decoder = null; }
                            connection.availability(pts == 7);
                        } else if ((pts >>> 48) != 0) {
                            // The broker changes encoder size at a keyframe boundary.
                            // Recreate only the decoder; retain the socket and selection.
                            width = (int)(pts >>> 16) & 65535;
                            height = (int)pts & 65535;
                            choice = decoderFor(width, height);
                            if (choice == null) throw new IOException("Unsupported stream dimensions");
                            if (decoder != null) { decoder.close(); decoder = null; }
                            connection.geometry(width, height);
                        }
                        continue;
                    }
                    if (length < 0 || length > 8 * 1024 * 1024) throw new IOException("Invalid frame length");
                    if (connection.remote && pts == 6) throw new IOException("Unexpected app picker");
                    if (pts == 6 && connection.canPick) {
                        if (length > 2 * 1024 * 1024) throw new IOException("Invalid app list");
                        byte[] bytes = new byte[length];
                        input.readFully(bytes);
                        org.json.JSONObject state = AppPicker.parse(bytes);
                        connection.ui(() -> { if (apps != null) apps.apply(state); });
                        continue;
                    }
                    try {
                        if (decoder == null) decoder = new Decoder(connection, choice, width, height);
                        decoder.queue(input, transfer, length, pts);
                    } catch (IOException | RuntimeException e) {
                        if (report != null && (decoder == null || e instanceof RuntimeException))
                            report.fail(DisplayReport.Cause.DECODER, e);
                        throw e;
                    }
                }
            } catch (Exception e) {
                // Snapshot the reader failure before teardown can produce a second codec error.
                if (report != null) report.fail(e);
                throw e;
            } finally {
                if (decoder != null) decoder.close();
                if (surface.isValid()) surface.setFrameRate(0f, Surface.FRAME_RATE_COMPATIBILITY_DEFAULT);
            }
        }

        final class Connection extends ViewerWire {
            Decoder rendered;
            final Closeable socket;
            final boolean remote;
            final DisplayReport report;
            final FrameFeedback feedback;
            volatile boolean acknowledged;
            final java.util.concurrent.atomic.AtomicInteger frames = new java.util.concurrent.atomic.AtomicInteger();
            long sampleStart, cpuStart;
            final DataOutputStream control;
            final int percent;
            boolean canPick;
            Connection(Closeable socket, DataOutputStream control, int percent, DisplayReport report) {
                this.socket = socket;
                this.report = report;
                remote = socket instanceof Tailnet;
                feedback = remote ? new FrameFeedback(bytes -> touch.write(control, bytes, null)) : null;
                this.control = control;
                this.percent = percent;
            }
            void ui(Runnable action) {
                runOnUiThread(() -> {
                    if (session == Session.this && client == socket && !stopped && !(remote && cancelled)) action.run();
                });
            }
            private <T> T onDisplay(Callable<T> action) throws IOException {
                FutureTask<T> task = new FutureTask<>(action);
                runOnUiThread(task);
                try {
                    return task.get(2, TimeUnit.SECONDS);
                } catch (InterruptedException interrupted) {
                    Thread.currentThread().interrupt();
                    throw new InterruptedIOException();
                } catch (TimeoutException | ExecutionException failure) {
                    return null;
                } finally {
                    task.cancel(false); // A delayed UI callback must not replay an expired click.
                }
            }
            private boolean current() {
                return session == Session.this && client == socket && !stopped && !cancelled &&
                        resumed && hasWindowFocus() && streaming && onboarding.getVisibility() != View.VISIBLE &&
                        rendered != null && !rendered.closed && surface.isValid();
            }
            private boolean matches(Frame frame) {
                return current() && touch.matches(frame) &&
                        videoWidth == frame.width && videoHeight == frame.height;
            }
            @Override Frame capture(OutputStream png) throws IOException {
                Frame frame = onDisplay(() -> current() ? touch.frame(videoWidth, videoHeight) : null);
                if (frame == null || (long)frame.width * frame.height > 16 * 1024 * 1024) return null;
                // Copy only the decoder's surface, never the Android window or overlays.
                Bitmap pixels = Bitmap.createBitmap(frame.width, frame.height, Bitmap.Config.ARGB_8888);
                CompletableFuture<Integer> copy = new CompletableFuture<>();
                try {
                    PixelCopy.request(surface, pixels, copy::complete, new Handler(Looper.getMainLooper()));
                    if (copy.get(2, TimeUnit.SECONDS) != PixelCopy.SUCCESS ||
                            !pixels.compress(Bitmap.CompressFormat.PNG, 100, png)) return null;
                    return Boolean.TRUE.equals(onDisplay(() -> matches(frame))) ? frame : null;
                } catch (IllegalArgumentException | IllegalStateException | TimeoutException | ExecutionException failure) {
                    return null;
                } catch (InterruptedException interrupted) {
                    Thread.currentThread().interrupt();
                    throw new InterruptedIOException();
                } finally {
                    // If a copy is still in flight, Android retains the bitmap until completion.
                    if (copy.isDone()) pixels.recycle();
                }
            }
            @Override boolean click(Frame frame, int nx, int ny) throws IOException {
                return Boolean.TRUE.equals(onDisplay(() -> matches(frame) && touch.click(nx, ny)));
            }
            void sample() {
                long now = SystemClock.elapsedRealtime(), cpu = android.os.Process.getElapsedCpuTime();
                if (sampleStart != 0) touch.record(6, Math.min(65535, frames.getAndSet(0)),
                        (int)Math.min(65535, now - sampleStart), (int)Math.min(65535, cpu - cpuStart), null);
                sampleStart = now;
                cpuStart = cpu;
                layout.postDelayed(() -> ui(this::sample), 1000);
            }
            void geometry(int width, int height) {
                ui(() -> { videoWidth = width; videoHeight = height; fitVideo(); });
            }
            void availability(boolean empty) {
                canPick = true;
                ui(() -> {
                    if (apps == null) apps = new AppPicker(Viewer.this);
                    if (empty) {
                        parked.setText("Choose a window to bring here.");
                        parked.setVisibility(View.VISIBLE);
                        boolean initial = !acknowledged;
                        acknowledge();
                        if (initial && acknowledged) apps.show();
                    } else if (parked.getVisibility() == View.VISIBLE) {
                        parked.setText("Opening display…");
                    }
                    updateOverlays();
                    picker.render();
                });
            }
            void acknowledge() {
                if (acknowledged) return;
                try {
                    if (remote) {
                        acknowledged = true;
                        touch.ready(control, fleet.input);
                        fleet.startViewer(this);
                        sample();
                    } else {
                        control.writeByte('R');
                        acknowledged = true;
                        touch.attach(control);
                        touch.record(5, 0, 0, 3, null); // Probe before sending variable-length requests.
                    }
                    onboarding.setVisibility(View.GONE);
                    streaming = true;
                    updateInputFocus();
                    screen.setKeepScreenOn(true);
                    if (pendingPercent != 0 && pendingPercent != percent)
                        Toast.makeText(Viewer.this, "Previous resolution restored", Toast.LENGTH_SHORT).show();
                    clearSwitch();
                    resolutionPercent = percent;
                    scheduleResize();
                    updateOverlays();
                    resume.setVisibility(View.VISIBLE);
                    picker.render();
                } catch (IOException closed) {
                    try { socket.close(); } catch (IOException ignored) {}
                }
            }
        }

        final class Decoder {
            final MediaCodec codec;
            final HandlerThread worker = new HandlerThread("Hardware decoder");
            final LinkedBlockingQueue<Integer> available = new LinkedBlockingQueue<>();
            volatile boolean closed;
            final FrameFeedback timing;
            boolean presented;

            Decoder(Connection connection, MediaCodecInfo choice, int width, int height) throws IOException {
                timing = connection.feedback;
                MediaFormat format = MediaFormat.createVideoFormat("video/avc", width, height);
                format.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 8 * 1024 * 1024);
                if (choice.getCapabilitiesForType("video/avc").isFeatureSupported("low-latency"))
                    format.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
                codec = MediaCodec.createByCodecName(choice.getName());
                worker.start();
                try {
                    surface.setFrameRate(60f, Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE);
                    codec.setCallback(new MediaCodec.Callback() {
                        long nextPresent;
                        public void onInputBufferAvailable(MediaCodec c, int slot) { available.offer(slot); }
                        public void onOutputBufferAvailable(MediaCodec c, int slot, MediaCodec.BufferInfo frame) {
                            if (frame.size > 0) {
                                long now = System.nanoTime();
                                if (timing != null) timing.decoded(frame.presentationTimeUs, now);
                                // Space bursty decoder completions one refresh apart.
                                // Re-anchor after stalls instead of accumulating latency.
                                if (nextPresent < now - 8_000_000L || nextPresent > now + 35_000_000L)
                                    nextPresent = now + 12_000_000L;
                                c.releaseOutputBuffer(slot, nextPresent);
                                nextPresent += 16_666_667L;
                            } else {
                                c.releaseOutputBuffer(slot, false);
                            }
                        }
                        public void onOutputFormatChanged(MediaCodec c, MediaFormat format) {
                            if (!connection.remote) Log.i("DaylightDisplay", "Output " + format);
                        }
                        public void onError(MediaCodec c, MediaCodec.CodecException error) {
                            if (connection.remote) connection.report.fail(DisplayReport.Cause.DECODER, error);
                            else Log.e("DaylightDisplay", "Hardware decoder failed", error);
                            available.offer(-1);
                            try { connection.socket.close(); } catch (IOException ignored) {}
                        }
                    }, new Handler(worker.getLooper()));
                    codec.configure(format, surface, null, 0);
                    codec.setOnFrameRenderedListener((c, pts, when) -> {
                        if (closed) return;
                        if (connection.remote) {
                            connection.frames.incrementAndGet();
                            timing.rendered(pts);
                            if (presented) return;
                            presented = true;
                            connection.report.stage = DisplayReport.Stage.STREAM;
                        } else c.setOnFrameRenderedListener(null, null);
                        connection.ui(() -> {
                            if (closed) return;
                            connection.rendered = this;
                            touch.invalidateFrame();
                            parked.setVisibility(View.GONE);
                            connection.acknowledge();
                            updateOverlays();
                            Log.i("DaylightDisplay", "First frame rendered on tablet surface " + width + "x" + height);
                        });
                    }, new Handler(worker.getLooper()));
                    codec.start();
                    Log.i("DaylightDisplay", "Using " + codec.getName());
                } catch (RuntimeException failure) {
                    close();
                    throw failure;
                }
            }
            void queue(DataInputStream input, byte[] transfer, int size, long pts) throws Exception {
                Integer slot = available.poll(10, java.util.concurrent.TimeUnit.SECONDS);
                if (slot == null) throw new IOException("Decoder timed out");
                if (slot < 0) throw new IOException("Decoder stopped");
                ByteBuffer buf = codec.getInputBuffer(slot);
                buf.clear();
                int remaining = size;
                while (remaining > 0) {
                    int n = Math.min(remaining, transfer.length);
                    input.readFully(transfer, 0, n);
                    buf.put(transfer, 0, n);
                    remaining -= n;
                }
                if (timing != null) timing.queued(pts, System.nanoTime());
                codec.queueInputBuffer(slot, 0, size, pts, 0);
            }
            void close() {
                closed = true;
                worker.quit();
                try { worker.join(); }
                catch (InterruptedException interrupted) { Thread.currentThread().interrupt(); }
                finally { codec.release(); }
            }
        }
    }
}
