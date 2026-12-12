package dev.daylight.display;

import android.app.Activity;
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
import java.util.concurrent.LinkedBlockingQueue;

public class Viewer extends Activity implements SurfaceHolder.Callback {
    static final String NAME = "daylight.display.v1";
    SurfaceView screen;
    TextView status;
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
    TouchInput touch;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().getDecorView().setSystemUiVisibility(5894);
        FrameLayout layout = new FrameLayout(this);
        screen = new SurfaceView(this);
        overlaysHidden = getPreferences(MODE_PRIVATE).getBoolean("hideStreamOverlays", false);
        touch = new TouchInput(this::toggleOverlays);
        screen.setOnTouchListener(touch);
        screen.getHolder().addCallback(this);
        layout.addView(screen);
        resolutionButton = new Button(this);
        resolutionButton.setAllCaps(false);
        resolutionButton.setVisibility(View.GONE);
        resolutionButton.setOnClickListener(v -> showDisplayMenu());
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
        resume = new Button(this);
        resume.setAllCaps(false);
        resume.setText("Return to display");
        resume.setOnClickListener(v -> onboarding.setVisibility(View.GONE));
        resume.setVisibility(View.GONE);
        setup.addView(resume);
        ScrollView help = new ScrollView(this);
        help.setFillViewport(true);
        FrameLayout stage = new FrameLayout(this);
        stage.setBackgroundColor(Color.rgb(245, 245, 240));
        int panel = Math.min(getResources().getDisplayMetrics().widthPixels,
                Math.round(520 * getResources().getDisplayMetrics().density));
        stage.addView(setup, new FrameLayout.LayoutParams(panel, -2, Gravity.CENTER));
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
        showStatus("Choose a computer", "Open a workspace on this tablet. While sharing, tap with two fingers to show or hide overlays. Android Back opens display controls.");
        setContentView(layout);
    }
    @Override public void onStart() {
        super.onStart();
        picker = new ComputerPicker(this, computers);
        picker.render();
        picker.start();
    }
    @Override public void onStop() {
        picker.close();
        screen.setKeepScreenOn(false);
        super.onStop();
    }
    ScrollView onboarding;
    void toggleOverlays() {
        if (!streaming) return;
        overlaysHidden = !overlaysHidden;
        getPreferences(MODE_PRIVATE).edit().putBoolean("hideStreamOverlays", overlaysHidden).apply();
        updateOverlays();
    }
    void updateOverlays() {
        resolutionButton.setText("Resolution · " + (resolutionPercent == 100 ? "Native" : resolutionPercent + "%"));
        resolutionButton.setVisibility(streaming && !overlaysHidden ? View.VISIBLE : View.GONE);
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
            if (onboarding.getVisibility() == View.VISIBLE) onboarding.setVisibility(View.GONE);
            else showStatus("Display controls", "Tap with two fingers to show or hide overlays. Drag with two fingers to scroll.");
        } else super.onBackPressed();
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
        routes.setVisibility(streaming ? View.GONE : View.VISIBLE);
        status.setText(text);
        onboarding.setVisibility(View.VISIBLE);
    }
    @Override public void onDestroy() { touch.close(); super.onDestroy(); }
    public void surfaceCreated(SurfaceHolder holder) {
        session = new Session(holder.getSurface());
        session.start();
    }
    public void surfaceChanged(SurfaceHolder h, int f, int w, int height) {}
    public void surfaceDestroyed(SurfaceHolder h) {
        clearSwitch();
        touch.attach(null);
        screen.setKeepScreenOn(false);
        streaming = false;
        resume.setVisibility(View.GONE);
        updateOverlays();
        showStatus("Choose a computer", "Select a computer to start sharing.");
        if (session != null) session.shutdown();
        session = null;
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

    class Session extends Thread {
        final Surface surface;
        volatile boolean stopped;
        volatile LocalSocket client;
        volatile LocalServerSocket listener;
        Session(Surface s) { surface = s; }
        void message(String text) {
            runOnUiThread(() -> { if (session != this) return;
                streaming = text.isEmpty();
                screen.setKeepScreenOn(streaming || pendingPercent != 0);
                updateOverlays();
                picker.render();
                resume.setVisibility(streaming ? View.VISIBLE : View.GONE);
                if (streaming) onboarding.setVisibility(View.GONE);
                else showStatus("Choose a computer", text); });
        }
        synchronized void shutdown() {
            stopped = true;
            if (client != null) try { client.close(); } catch (IOException ignored) {}
            if (listener != null) try { listener.close(); } catch (IOException ignored) {}
        }
        public void run() {
            try (LocalServerSocket server = new LocalServerSocket(NAME)) {
                synchronized (this) { if (stopped) return; listener = server; }
                while (!stopped) {
                    try (LocalSocket socket = server.accept()) {
                        synchronized (this) { if (stopped) return; client = socket; }
                        int uid = socket.getPeerCredentials().getUid();
                        if (uid != 2000 && uid != 0) continue;
                        decode(socket);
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
                    } finally { client = null; runOnUiThread(() -> { if (session == this) touch.attach(null); }); }
                }
            } catch (IOException e) { if (!stopped) message(e.toString()); }
        }
        void decode(LocalSocket socket) throws Exception {
            DataInputStream input = new DataInputStream(new BufferedInputStream(socket.getInputStream()));
            Display.Mode mode = getWindowManager().getDefaultDisplay().getMode();
            int longEdge = Math.max(mode.getPhysicalWidth(), mode.getPhysicalHeight());
            int shortEdge = Math.min(mode.getPhysicalWidth(), mode.getPhysicalHeight());
            // Advertise a size the local hardware decoder can accept.
            int prefW = longEdge, prefH = shortEdge;
            while (prefW >= 320 && decoderFor(prefW,prefH) == null) {
                prefW = (prefW * 3 / 4) & ~1;
                prefH = (shortEdge * prefW / longEdge) & ~1;
            }
            if (prefW < 320) throw new IOException("No hardware AVC decoder");
            DataOutputStream control = new DataOutputStream(socket.getOutputStream());
            socket.setSoTimeout(20000);
            control.writeByte(6);
            control.writeShort(prefW);
            control.writeShort(prefH);
            if (input.readInt() != 0x44435336) throw new IOException("Unknown stream");
            int width=input.readUnsignedShort(), height=input.readUnsignedShort();
            int percent=input.readUnsignedByte();
            if (percent!=50 && percent!=75 && percent!=100) throw new IOException("Unknown stream");
            MediaCodecInfo choice=decoderFor(width,height);
            control.writeByte(choice == null ? 'N' : 'Y');
            if (choice == null) throw new IOException("Unsupported stream dimensions");
            runOnUiThread(() -> {
                if (session != this) return;
                View parent=(View)screen.getParent();
                double fit=Math.min((double)parent.getWidth()/width,(double)parent.getHeight()/height);
                if (fit > 0) screen.setLayoutParams(new FrameLayout.LayoutParams(
                    (int)Math.round(width*fit),(int)Math.round(height*fit),Gravity.CENTER));
            });
            MediaFormat format = MediaFormat.createVideoFormat("video/avc",width,height);
            format.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 8 * 1024 * 1024);
            if (choice.getCapabilitiesForType("video/avc").isFeatureSupported("low-latency"))
                format.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
            MediaCodec codec = MediaCodec.createByCodecName(choice.getName());
            HandlerThread worker = new HandlerThread("Hardware decoder");
            worker.start();
            LinkedBlockingQueue<Integer> available = new LinkedBlockingQueue<>();
            try {
                surface.setFrameRate(60f, Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE);
                codec.setCallback(new MediaCodec.Callback() {
                    long nextPresent;
                    public void onInputBufferAvailable(MediaCodec c, int slot) { available.offer(slot); }
                    public void onOutputBufferAvailable(MediaCodec c, int slot, MediaCodec.BufferInfo frame) {
                        if (frame.size > 0) {
                            long now = System.nanoTime();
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
                        Log.i("DaylightDisplay", "Output " + format);
                    }
                    public void onError(MediaCodec c, MediaCodec.CodecException error) {
                        Log.e("DaylightDisplay", "Hardware decoder failed", error);
                        available.offer(-1);
                        try { socket.close(); } catch (IOException ignored) {}
                    }
                }, new Handler(worker.getLooper()));
                codec.configure(format, surface, null, 0);
                codec.setOnFrameRenderedListener((c, pts, when) -> {
                    c.setOnFrameRenderedListener(null, null);
                    runOnUiThread(() -> {
                        if (session != Session.this || client != socket || stopped) return;
                        try {
                            onboarding.setVisibility(View.GONE);
                            streaming = true;
                            screen.setKeepScreenOn(true);
                            if (pendingPercent != 0 && pendingPercent != percent)
                                Toast.makeText(Viewer.this, "Previous resolution restored", Toast.LENGTH_SHORT).show();
                            clearSwitch();
                            resolutionPercent = percent;
                            updateOverlays();
                            resume.setVisibility(View.VISIBLE);
                            picker.render();
                            control.writeByte('R');
                            touch.attach(control);
                            Log.i("DaylightDisplay", "First frame rendered on tablet surface");
                        } catch (IOException closed) {
                            try { socket.close(); } catch (IOException ignored) {}
                        }
                    });
                }, new Handler(worker.getLooper()));
                codec.start();
                Log.i("DaylightDisplay", "Using " + codec.getName());
                byte[] transfer = new byte[32768];
                boolean receiving = false;
                while (!stopped) {
                    int size = input.readInt();
                    if (!receiving) {
                        socket.setSoTimeout(10000);
                        receiving = true;
                    }
                    if (size == 0) {
                        input.readLong();
                        continue;
                    }
                    if (size < 1 || size > 8 * 1024 * 1024) throw new IOException("Invalid frame length");
                    long pts = input.readLong();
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
                    codec.queueInputBuffer(slot, 0, size, pts, 0);
                }
            } finally {
                worker.quit();
                try {
                    worker.join();
                } finally {
                    codec.release();
                    if (surface.isValid())
                        surface.setFrameRate(0f, Surface.FRAME_RATE_COMPATIBILITY_DEFAULT);
                }
            }
        }
    }
}
