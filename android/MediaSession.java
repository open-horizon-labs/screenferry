package dev.daylight.display;

import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCharacteristics;
import android.media.*;
import android.media.audiofx.AcousticEchoCanceler;
import android.os.*;
import android.util.Range;
import android.util.Size;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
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
    private volatile MediaCamera runningCamera;
    private final AtomicBoolean cameraStarted = new AtomicBoolean();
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
    interface Work { void run() throws IOException, CameraAccessException, InterruptedException; }
    private void launch(String name, Work work) {
        new Thread(() -> {
            try {
                check();
                work.run();
            } catch (java.net.ProtocolException denied) {
                stop("The computer declined this media selection.");
                return;
            } catch (IOException | CameraAccessException | RuntimeException failure) {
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
            try (Opus encoder = mic == null ? null : Opus.probe(true);
                 Opus decoder = speaker == null ? null : Opus.probe(false)) {
                wire.encoder = encoder;
                wire.decoder = decoder;
                check();
                wire.connect(camera != null && MediaCamera.hardwareHevc(null, 0) != null);
                check();
                if (encoder != null && wire.encoder == null) encoder.close();
                if (decoder != null && wire.decoder == null) decoder.close();
                if (speaker != null) launch("speaker", this::play);
                if (mic != null) launch("microphone", this::capture);
                if (camera != null) launch("camera", this::captureCamera);
                wire.awaitRevocation();
                stop("Sharing stopped. The computer ended the session.");
            }
        });
    }
    private void monitorCamera() throws IOException {
        while (active()) {
            wire.readDemand();
            if (wire.standby()) {
                MediaCamera current = runningCamera;
                if (current != null) current.closeCamera();
                cameraReady();
            }
        }
    }
    private void captureCamera() throws CameraAccessException, IOException, InterruptedException {
        CameraCharacteristics info = panel.cameras.getCameraCharacteristics(camera);
        Size size = MediaCamera.selectSize(info, wire.format);
        Range<Integer> fps = MediaCamera.selectFps(info, wire.format.fps);
        if (wire.format.negotiated) launch("camera demand", this::monitorCamera);
        if (wire.standby()) cameraReady();
        byte[] packet = null;
        while (active()) {
            MediaWire.Burst burst = wire.awaitCamera();
            if (burst == null) return;
            if (packet == null) packet = new byte[12 + MediaWire.MAX_VIDEO];
            MediaCamera current = new MediaCamera(this, burst, size, fps);
            runningCamera = current;
            try { current.stream(packet); }
            finally { runningCamera = null; }
        }
    }
    void cameraReady() {
        if (cameraStarted.compareAndSet(false, true)) ready();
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
        wire.stopCamera();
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
    // MediaCodec support alone doesn't guarantee one raw packet per quantum.
    // Prime each direction with silence before offering it on AUX1.
    private static final class Opus implements MediaWire.Opus, AutoCloseable {
        private final MediaCodec codec;
        private final MediaCodec.BufferInfo frame = new MediaCodec.BufferInfo();
        private final boolean encode;
        private long pts;
        private boolean closed;

        private Opus(boolean encode) throws IOException {
            this.encode = encode;
            codec = encode ? MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_OPUS)
                           : MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_AUDIO_OPUS);
        }
        static Opus probe(boolean encode) {
            Opus opus = null;
            try {
                opus = new Opus(encode);
                MediaFormat format = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_OPUS, 48000, 1);
                format.setInteger(MediaFormat.KEY_PCM_ENCODING, AudioFormat.ENCODING_PCM_16BIT);
                if (encode) format.setInteger(MediaFormat.KEY_BIT_RATE, 32000);
                else {
                    // Raw Opus, mono mapping family 0, no container pre-skip.
                    ByteBuffer head = ByteBuffer.allocate(19).order(ByteOrder.LITTLE_ENDIAN);
                    head.put("OpusHead".getBytes(java.nio.charset.StandardCharsets.US_ASCII))
                            .put((byte)1).put((byte)1).putShort((short)0).putInt(48000);
                    head.rewind();
                    format.setByteBuffer("csd-0", head);
                    format.setByteBuffer("csd-1", ByteBuffer.allocate(8));
                    format.setByteBuffer("csd-2", ByteBuffer.allocate(8));
                }
                opus.codec.configure(format, null, null, encode ? MediaCodec.CONFIGURE_FLAG_ENCODE : 0);
                opus.codec.start();
                byte[] pcm = new byte[MediaWire.PCM];
                if (encode) opus.convert(pcm, 0, pcm.length, new byte[MediaWire.MAX_OPUS], 0);
                else opus.convert(new byte[]{(byte)0xf8, (byte)0xff, (byte)0xfe}, 0, 3, pcm, 0);
                return opus;
            } catch (IOException | IllegalArgumentException | IllegalStateException unavailable) {
                if (opus != null) opus.close();
                return null;
            }
        }

        public synchronized int convert(byte[] input, int offset, int size, byte[] output, int start) throws IOException {
            if (closed) throw new IOException("Opus stopped");
            long timeout = pts == 0 ? 200000 : 40000;
            long end = now() + timeout;
            int index = codec.dequeueInputBuffer(timeout);
            ByteBuffer buffer = index < 0 ? null : codec.getInputBuffer(index);
            if (buffer == null || buffer.remaining() < size) throw new IOException("Opus input unavailable");
            buffer.put(input, offset, size);
            codec.queueInputBuffer(index, 0, size, pts, 0);
            pts += 20000;
            while (true) {
                long wait = end - now();
                if (wait <= 0) throw new IOException("Opus output stalled");
                index = codec.dequeueOutputBuffer(frame, wait);
                if (index < 0) continue;
                try {
                    if ((frame.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0) continue;
                    if ((frame.flags & (MediaCodec.BUFFER_FLAG_PARTIAL_FRAME | MediaCodec.BUFFER_FLAG_END_OF_STREAM)) != 0 ||
                            frame.size <= 0 || frame.size > output.length - start || (!encode && frame.size != MediaWire.PCM))
                        throw new IOException("Invalid Opus output");
                    codec.getOutputBuffer(index).get(output, start, frame.size);
                    if (encode) {
                        // Only a single 20 ms SILK, hybrid or CELT frame is accepted.
                        int toc = output[start] & 255, config = toc >> 3;
                        if ((toc & 3) != 0 || (config < 12 ? config % 4 != 1 :
                                config < 16 ? config % 2 != 1 : config % 4 != 3))
                            throw new IOException("Unsupported Opus packetization");
                    }
                    return frame.size;
                } finally { codec.releaseOutputBuffer(index, false); }
            }
        }
        public synchronized void close() {
            if (closed) return;
            closed = true;
            codec.release();
        }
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
