package dev.daylight.display;

import java.io.*;
import java.net.*;
import java.nio.ByteBuffer;
import java.util.Arrays;
import java.util.function.LongSupplier;
import javax.net.ssl.SSLSocketFactory;

// One use only. The host derives identity from each TLS connection; the
// generation binds all requested lanes to this MEDIA1 grant, never to a display.
final class MediaWire implements Closeable {
    static final int PCM = 1920, MAX_VIDEO = 2 * 1024 * 1024;
    static final long FRESH_US = 60000;
    private static final long AUDIO_STALL_US = 750000;
    final Tailnet route;
    private final LongSupplier clock;
    private final boolean mic, speaker, camera;
    private Socket control;
    private DataInputStream incoming;
    private OutputStream capture, video;
    private long received = -1, lastCapture = -1, lastVideo = -1, offset = Long.MAX_VALUE, arrival;
    private volatile long startupDeadline = Long.MAX_VALUE;
    private volatile long cameraDeadline = Long.MAX_VALUE;
    private boolean needsKey = true;
    private volatile long micDeadline = Long.MAX_VALUE;
    private long speakerOpened;
    private volatile long speakerDeadline = Long.MAX_VALUE;
    private volatile long mutedThrough = -1;

    MediaWire(Tailnet route, boolean mic, boolean speaker, boolean camera, LongSupplier clock) {
        if (route.input != 0 || !(mic || speaker || camera) ||
                !(route.target.equals("linux") || (route.target.equals("windows") && !camera)))
            throw new IllegalArgumentException("Choose supported media without display input.");
        this.route = route;
        this.mic = mic;
        this.speaker = speaker;
        this.camera = camera;
        this.clock = clock;
    }
    // Start only after permission review. Handler delays alone exclude deep sleep.
    void beginStartup() { startupDeadline = clock.getAsLong() + 20000000; }
    boolean startupExpired(long nowUs) { return nowUs >= startupDeadline; }
    boolean finishStartup() {
        if (startupExpired(clock.getAsLong())) return false;
        startupDeadline = Long.MAX_VALUE;
        return true;
    }
    void checkStartup() throws IOException {
        if (startupExpired(clock.getAsLong())) throw new SocketTimeoutException("Media startup timed out");
    }

    void connect() throws IOException {
        open(route.resolve(), (SSLSocketFactory)SSLSocketFactory.getDefault());
    }
    void open(InetSocketAddress address, SSLSocketFactory factory) throws IOException {
        checkStartup();
        String roles = (mic ? "mic," : "") + (speaker ? "speaker," : "") + (camera ? "camera," : "");
        control = route.channel(address, factory, "MEDIA1", roles.substring(0, roles.length()-1));
        control.setSoTimeout(12000);
        String grant = Tailnet.reply(control);
        checkStartup();
        if (!grant.matches("GRANTED [1-9][0-9]{0,19}")) throw new ProtocolException("Expected media grant");
        String generation = grant.substring(8);
        if (generation.length() == 20 && generation.compareTo("18446744073709551615") > 0)
            throw new ProtocolException("Invalid media generation");
        control.setSoTimeout(0);
        if (mic) capture = lane(address, factory, generation, "mic").getOutputStream();
        if (camera) video = lane(address, factory, generation, "camera").getOutputStream();
        if (speaker) {
            Socket audio = lane(address, factory, generation, "speaker");
            speakerOpened = clock.getAsLong();
            speakerDeadline = speakerOpened + AUDIO_STALL_US;
            audio.setSoTimeout((int)(AUDIO_STALL_US / 1000));
            incoming = new DataInputStream(audio.getInputStream());
        }
    }
    private Socket lane(InetSocketAddress address, SSLSocketFactory factory, String generation, String role) throws IOException {
        Socket socket = route.channel(address, factory, "AUX1", generation + " " + role);
        if (!Tailnet.reply(socket).equals("AUX1 OK")) throw new ProtocolException("Media channel denied");
        checkStartup();
        return socket;
    }
    void awaitRevocation() throws IOException { control.getInputStream().read(); }
    public void close() { route.close(); }

    static boolean pinned(int selected, int actual, int count) {
        return count == 1 && selected > 0 && selected == actual;
    }
    boolean muted() { return mutedThrough == Long.MAX_VALUE; }
    void mute(boolean mute, long nowUs) { mutedThrough = mute ? Long.MAX_VALUE : nowUs; }

    // Caller owns and reuses one packet per lane, including its 12-byte header.
    private static void send(OutputStream out, byte[] packet, int size, long us) throws IOException {
        ByteBuffer.wrap(packet).putLong(us).putInt(size);
        out.write(packet, 0, 12 + size);
    }
    void startMicrophone() { micDeadline = clock.getAsLong() + AUDIO_STALL_US; }
    boolean microphoneExpired(long nowUs) { return nowUs >= micDeadline || startupExpired(nowUs); }
    private long microphoneTime() throws IOException {
        long nowUs = clock.getAsLong();
        if (microphoneExpired(nowUs)) throw new IOException("Microphone stalled");
        return nowUs;
    }
    boolean microphone(byte[] packet, long capturedUs) throws IOException {
        long nowUs = microphoneTime();
        if (capturedUs <= lastCapture || nowUs < capturedUs)
            throw new IOException("Invalid microphone timestamp");
        lastCapture = capturedUs;
        if (nowUs - capturedUs > FRESH_US) return false;
        if (capturedUs <= mutedThrough) Arrays.fill(packet, 12, 12 + PCM, (byte)0);
        send(capture, packet, PCM, capturedUs);
        // A write that outlasted the deadline cannot revive the route.
        micDeadline = microphoneTime() + AUDIO_STALL_US;
        return true;
    }
    void startCamera() { cameraDeadline = clock.getAsLong() + 7000000; }
    boolean cameraExpired(long nowUs) { return nowUs >= cameraDeadline || startupExpired(nowUs); }
    private long cameraTime() throws IOException {
        long nowUs = clock.getAsLong();
        if (cameraExpired(nowUs)) throw new IOException("Camera stalled");
        return nowUs;
    }
    boolean camera(byte[] packet, int size, long us, boolean key) throws IOException {
        long nowUs = cameraTime();
        if (us <= lastVideo || us > nowUs || size < 4 || size > MAX_VIDEO || packet[12] != 0 || packet[13] != 0 ||
                !(packet[14] == 1 || (size >= 5 && packet[14] == 0 && packet[15] == 1)))
            throw new IOException("Invalid H.264 access unit");
        lastVideo = us;
        // The host learns its offset from the first packet. It cannot tell
        // that the encoder held that picture past the 250 ms viewing limit.
        if (nowUs - us >= 250000) needsKey = true;
        else if (key || !needsKey) {
            send(video, packet, size, us);
            cameraDeadline = cameraTime() + 1500000;
            needsKey = false;
            return true;
        }
        return false;
    }
    interface Speaker {
        void verify() throws IOException;
        int write(byte[] pcm, int used) throws IOException;
    }
    boolean speakerExpired(long nowUs) { return nowUs >= speakerDeadline || startupExpired(nowUs); }
    private long speakerTime() throws IOException {
        long nowUs = clock.getAsLong();
        if (speakerExpired(nowUs)) throw new IOException("Speaker stalled");
        return nowUs;
    }
    // Consume the timestamp even when the frame (or its unwritten tail) is
    // late. Only a complete write counts as progress for the watchdog.
    boolean playSpeaker(byte[] pcm, Speaker output) throws IOException, InterruptedException {
        long us = incoming.readLong();
        if (us <= received || incoming.readInt() != PCM) throw new IOException("Invalid speaker frame");
        incoming.readFully(pcm, 0, PCM);
        received = us;
        int used = 0;
        while (used < PCM) {
            output.verify();
            if (!freshSpeaker(speakerTime())) return false;
            int n = output.write(pcm, used);
            if (n < 0) throw new IOException("Speaker failed");
            if (n == 0) Thread.sleep(2);
            used += n;
        }
        speakerDeadline = speakerTime() + AUDIO_STALL_US;
        return true;
    }
    // Sender and receiver have independent monotonic clocks. Track least
    // delayed arrival and allow only 1000 ppm of positive clock drift.
    private boolean freshSpeaker(long nowUs) {
        long delay = nowUs - received;
        if (offset == Long.MAX_VALUE) {
            // Don't calibrate against audio queued while the hardware started.
            offset = Math.min(nowUs, speakerOpened + 20000) - received;
        } else offset = Math.min(delay, offset + (nowUs - arrival) / 1000);
        arrival = nowUs;
        return delay - offset <= FRESH_US;
    }
}
