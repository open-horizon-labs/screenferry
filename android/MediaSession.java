package dev.daylight.display;

import android.media.*;
import android.media.audiofx.AcousticEchoCanceler;
import android.os.*;
import java.io.IOException;
import java.util.List;
import java.util.Objects;
import java.util.concurrent.atomic.AtomicBoolean;

// One visible attempt owns all hardware and sockets. No background service,
// retries, automatic device selection, or reuse after a disconnect.
final class MediaSession {
    final MediaPanel panel;
    final MediaWire wire;
    final AudioDeviceInfo mic, speaker;
    final String camera;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final AtomicBoolean ended = new AtomicBoolean();
    private volatile AudioTrack track;
    private int waiting;
    private void startupFailed() { stop("Media didn't start. Check the computer and selected devices."); }
    // Blocked I/O cannot observe its own timeout.
    private final Runnable watchdog = new Runnable() {
        public void run() {
            if (!active()) return;
            long us = now();
            if (wire.startupExpired(us)) startupFailed();
            else if (wire.microphoneExpired(us) || wire.cameraExpired(us) || wire.speakerExpired(us))
                stop("A media channel stalled. Sharing stopped.");
            else main.postDelayed(this, 100);
        }
    };
    private final AudioRouting.OnRoutingChangedListener changed = this::routingChanged;
    private void routingChanged(AudioRouting routing) {
        if (!active()) return;
        AudioDeviceInfo expected = routing instanceof AudioRecord ? mic : speaker;
        if (!routed(expected, routing)) stop("Audio device changed. Sharing stopped.");
    }
    private final AudioDeviceCallback removed = new AudioDeviceCallback() {
        @Override public void onAudioDevicesRemoved(AudioDeviceInfo[] devices) {
            for (AudioDeviceInfo device : devices)
                if ((mic != null && mic.getId() == device.getId()) || (speaker != null && speaker.getId() == device.getId()))
                    stop("Audio device removed. Sharing stopped.");
        }
    };

    MediaSession(MediaPanel panel, Tailnet route, AudioDeviceInfo mic, AudioDeviceInfo speaker, String camera) {
        this.panel = panel;
        this.mic = mic;
        this.speaker = speaker;
        this.camera = camera;
        wire = new MediaWire(route, mic != null, speaker != null, camera != null, MediaSession::now);
        waiting = (mic != null ? 1 : 0) + (speaker != null ? 1 : 0) + (camera != null ? 1 : 0);
    }
    static long now() { return SystemClock.elapsedRealtimeNanos() / 1000; }
    boolean active() { return !ended.get(); }
    void check() throws IOException {
        if (!active()) throw new IOException("Sharing ended");
        wire.checkStartup();
    }
    interface Work { void run() throws IOException, android.hardware.camera2.CameraAccessException, InterruptedException; }
    private void launch(String name, Work work) {
        new Thread(() -> {
            try {
                check();
                work.run();
            } catch (java.net.ProtocolException denied) {
                stop("The computer declined this media selection.");
                return;
            } catch (IOException | android.hardware.camera2.CameraAccessException | RuntimeException failure) {
                stop(Tailnet.lookupAdvice(failure, "Sharing stopped. Check the connection, permissions and selected devices."));
                return;
            } catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
            }
            stop("Sharing stopped. The computer ended the session.");
        }, "Fleet " + name).start();
    }
    void start() {
        if (mic != null || speaker != null) panel.audio.registerAudioDeviceCallback(removed, main);
        wire.beginStartup();
        main.postDelayed(watchdog, 100);
        launch("media", () -> {
            wire.connect();
            check();
            if (speaker != null) launch("speaker", this::play);
            if (mic != null) launch("microphone", this::capture);
            if (camera != null) launch("camera", () -> new MediaCamera(this).stream());
            wire.awaitRevocation();
        });
    }
    void ready() {
        main.post(() -> {
            if (active() && --waiting == 0) {
                if (wire.finishStartup()) panel.live(this);
                else startupFailed();
            }
        });
    }
    void stop(String message) {
        if (!ended.compareAndSet(false, true)) return;
        main.removeCallbacks(watchdog);
        silence();
        wire.route.cancel();
        main.post(() -> {
            if (mic != null || speaker != null) panel.audio.unregisterAudioDeviceCallback(removed);
            panel.finished(this, message);
        });
    }
    private static boolean routed(AudioDeviceInfo pin, AudioRouting stream) {
        // Starting in Android 16 the scalar API can hide a second output.
        AudioDeviceInfo actual;
        int count = 1;
        if (Build.VERSION.SDK_INT >= 36) {
            List<AudioDeviceInfo> routes = stream.getRoutedDevices();
            count = routes.size();
            actual = routes.isEmpty() ? null : routes.get(0);
        } else {
            actual = stream.getRoutedDevice();
        }
        return actual != null && MediaWire.pinned(pin.getId(), actual.getId(), count)
                && pin.getType() == actual.getType() && Objects.equals(pin.getAddress(), actual.getAddress());
    }
    private void verify(AudioDeviceInfo pin, AudioRouting stream) throws IOException {
        check();
        if (!routed(pin, stream)) throw new IOException("Selected device unavailable");
    }
    private static AudioFormat format(int mask) {
        return new AudioFormat.Builder().setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(48000).setChannelMask(mask).build();
    }
    private void capture() throws IOException, InterruptedException {
        int min = AudioRecord.getMinBufferSize(48000, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
        if (min <= 0) throw new IOException("Unsupported microphone");
        AudioRecord record = new AudioRecord.Builder().setAudioSource(MediaRecorder.AudioSource.VOICE_COMMUNICATION)
                .setAudioFormat(format(AudioFormat.CHANNEL_IN_MONO)).setBufferSizeInBytes(Math.max(min, 3 * MediaWire.PCM)).build();
        AcousticEchoCanceler echo = null;
        try {
            if (!record.setPreferredDevice(mic)) throw new IOException("Cannot select microphone");
            if (speaker != null && AcousticEchoCanceler.isAvailable()) {
                echo = AcousticEchoCanceler.create(record.getAudioSessionId());
                if (echo != null) echo.setEnabled(true);
            }
            record.addOnRoutingChangedListener(changed, main);
            check();
            record.startRecording();
            verify(mic, record);
            AudioTimestamp clock = new AudioTimestamp();
            byte[] packet = new byte[12 + MediaWire.PCM];
            long consumed = 0;
            wire.startMicrophone();
            boolean warmingUp = true;
            int used = 0;
            while (active()) {
                verify(mic, record);
                int n = record.read(packet, 12 + used, MediaWire.PCM - used, AudioRecord.READ_NON_BLOCKING);
                if (n < 0 || wire.microphoneExpired(now())) throw new IOException("Microphone stalled");
                if (n == 0) { Thread.sleep(2); continue; }
                used += n;
                if (used != MediaWire.PCM) continue;
                used = 0;
                verify(mic, record);
                long firstSample = consumed;
                consumed += MediaWire.PCM / 2;
                if (record.getTimestamp(clock, AudioTimestamp.TIMEBASE_BOOTTIME) != AudioRecord.SUCCESS) {
                    if (warmingUp) continue;
                    throw new IOException("Lost microphone sample clock");
                }
                long us = clock.nanoTime / 1000 + (firstSample - clock.framePosition) * 1000000 / 48000;
                if (!wire.microphone(packet, us)) continue;
                if (warmingUp) { warmingUp = false; ready(); }
            }
        } finally {
            record.removeOnRoutingChangedListener(changed);
            if (echo != null) echo.release();
            record.release();
        }
    }
    private synchronized void silence() {
        if (track != null) {
            track.setVolume(0);
            track.pause();
            track.flush();
        }
    }
    private void play() throws IOException, InterruptedException {
        int min = AudioTrack.getMinBufferSize(48000, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT);
        if (min <= 0) throw new IOException("Unsupported speaker");
        AudioTrack output = new AudioTrack.Builder().setAudioAttributes(new AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION).setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
                .setAudioFormat(format(AudioFormat.CHANNEL_OUT_MONO)).setBufferSizeInBytes(Math.max(min, 2 * MediaWire.PCM))
                .setTransferMode(AudioTrack.MODE_STREAM).build();
        try {
            if (!output.setPreferredDevice(speaker) || output.setBufferSizeInFrames(MediaWire.PCM) <= 0)
                throw new IOException("Cannot select speaker");
            output.setVolume(0);
            output.addOnRoutingChangedListener(changed, main);
            check();
            track = output;
            output.play();
            byte[] pcm = new byte[MediaWire.PCM];
            output.write(pcm, 0, pcm.length, AudioTrack.WRITE_NON_BLOCKING);
            verify(speaker, output);
            MediaWire.Speaker sink = new MediaWire.Speaker() {
                private boolean audible;
                public void verify() throws IOException { MediaSession.this.verify(speaker, output); }
                public int write(byte[] data, int used) throws IOException {
                    if (!audible) {
                        synchronized (MediaSession.this) {
                            check();
                            output.setVolume(1);
                            audible = true;
                        }
                    }
                    // Don't hold the lock needed to silence a stalled track.
                    return output.write(data, used, data.length - used, AudioTrack.WRITE_NON_BLOCKING);
                }
            };
            boolean warmingUp = true;
            while (active()) {
                if (wire.playSpeaker(pcm, sink) && warmingUp) { warmingUp = false; ready(); }
            }
        } finally {
            synchronized (this) {
                silence();
                track = null;
            }
            output.removeOnRoutingChangedListener(changed);
            output.release();
        }
    }
}
