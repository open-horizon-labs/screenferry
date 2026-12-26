package dev.daylight.display;

import java.io.*;
import java.net.*;
import java.nio.ByteBuffer;
import java.util.Arrays;
import java.util.function.LongSupplier;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import javax.net.ssl.SSLSocketFactory;

// One use only. The host derives identity from each TLS connection; the
// generation binds all requested lanes to this MEDIA1 grant, never to a display.
final class MediaWire implements Closeable {
    static final int PCM = 1920, MAX_OPUS = 4000, MAX_VIDEO = 2 * 1024 * 1024;
    static final long FRESH_US = 60000;
    private static final long AUDIO_STALL_US = 750000;
    final Tailnet route;
    private final LongSupplier clock;
    private final boolean mic, speaker, camera;
    private Socket control, cameraSocket;
    CameraFormat format;
    interface Opus {
        int convert(byte[] input, int offset, int size, byte[] output, int start) throws IOException;
    }
    Opus encoder, decoder;
    private byte[] encoded, compressed;
    private DataInputStream incoming;
    private OutputStream capture, video;
    private long received = -1, lastCapture = -1, lastVideo = -1, offset = Long.MAX_VALUE, arrival;
    private volatile long startupDeadline = Long.MAX_VALUE;
    private volatile long cameraWriteDeadline = Long.MAX_VALUE;
    private volatile Burst demand;
    private boolean stopped;
    private volatile long micDeadline = Long.MAX_VALUE;
    private long speakerOpened;
    private volatile long speakerDeadline = Long.MAX_VALUE;
    private volatile long mutedThrough = -1;

    MediaWire(Tailnet route, boolean mic, boolean speaker, boolean camera, LongSupplier clock) {
        if (route.input != 0 || !(mic || speaker || camera) ||
                !(route.target.equals("linux") || route.target.equals("windows")))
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

    void connect(boolean hevc) throws IOException {
        open(route.resolve(), (SSLSocketFactory)SSLSocketFactory.getDefault(), hevc);
    }
    void open(InetSocketAddress address, SSLSocketFactory factory, boolean hevc) throws IOException {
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
        if (mic) {
            Socket audio = audioLane(address, factory, generation, "mic", encoder != null);
            capture = audio.getOutputStream();
            if (encoder != null) encoded = new byte[12 + MAX_OPUS];
        }
        if (camera) {
            cameraSocket = route.channel(address, factory, "AUX1", generation + " camera cam" + (hevc ? " hevc" : ""));
            format = CameraFormat.parse(Tailnet.reply(cameraSocket), hevc);
            video = cameraSocket.getOutputStream();
            // The host sends its initial demand alongside OK only for a monitored
            // loopback. PipeWire and unmonitored outputs send no line at all.
            if (format.negotiated) {
                cameraSocket.setSoTimeout(150);
                try {
                    int first = cameraSocket.getInputStream().read();
                    if (first != 'D') throw new ProtocolException("Missing camera demand");
                    cameraSocket.setSoTimeout(0);
                    readDemand("D" + Tailnet.reply(cameraSocket));
                } catch (SocketTimeoutException noDemand) {
                    cameraSocket.setSoTimeout(0);
                    setDemand(true);
                }
            } else setDemand(true);
            checkStartup();
        }
        if (speaker) {
            Socket audio = audioLane(address, factory, generation, "speaker", decoder != null);
            if (decoder != null) compressed = new byte[MAX_OPUS];
            speakerOpened = clock.getAsLong();
            speakerDeadline = speakerOpened + AUDIO_STALL_US;
            audio.setSoTimeout((int)(AUDIO_STALL_US / 1000));
            incoming = new DataInputStream(audio.getInputStream());
        }
    }
    private Socket audioLane(InetSocketAddress address, SSLSocketFactory factory, String generation,
                             String role, boolean offer) throws IOException {
        Socket socket = route.channel(address, factory, "AUX1", generation + " " + role + (offer ? " opus" : ""));
        String reply = Tailnet.reply(socket);
        if (reply.equals("AUX1 OK")) {
            if (role.equals("mic")) encoder = null;
            else decoder = null;
        } else if (!offer || !reply.equals("AUX1 OK opus")) throw new ProtocolException("Media channel denied");
        checkStartup();
        return socket;
    }
    void awaitRevocation() throws IOException { control.getInputStream().read(); }
    public void close() { stopCamera(); route.close(); }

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
        if (encoder == null) send(capture, packet, PCM, capturedUs);
        else {
            int size = encoder.convert(packet, 12, PCM, encoded, 12);
            if (size < 1 || size > MAX_OPUS) throw new IOException("Invalid Opus packet");
            if (microphoneTime() - capturedUs > FRESH_US) return false;
            // A stateful encoder can retain speech from just before mute.
            if (capturedUs <= mutedThrough) {
                encoded[12] = (byte)0xf8;
                encoded[13] = (byte)0xff;
                encoded[14] = (byte)0xfe;
                size = 3;
            }
            send(capture, encoded, size, capturedUs);
        }
        // A write that outlasted the deadline cannot revive the route.
        micDeadline = microphoneTime() + AUDIO_STALL_US;
        return true;
    }
    static final class CameraFormat {
        private static final Pattern REPLY = Pattern.compile(
                "AUX1 OK( hevc)? cam=([1-9][0-9]{0,3})x([1-9][0-9]{0,3})@([1-9][0-9]?)(?: codec=(h264|hevc))?");
        final int width, height, fps;
        final boolean hevc, negotiated;
        private CameraFormat(int width, int height, int fps, boolean hevc, boolean negotiated) {
            this.width = width;
            this.height = height;
            this.fps = fps;
            this.hevc = hevc;
            this.negotiated = negotiated;
        }
        static CameraFormat parse(String reply, boolean offered) throws ProtocolException {
            if (reply.equals("AUX1 OK")) return new CameraFormat(1280, 720, 15, false, false);
            Matcher m = REPLY.matcher(reply);
            if (!m.matches() || (m.group(1) != null && m.group(5) != null))
                throw new ProtocolException("Invalid camera negotiation");
            boolean hevc = m.group(1) != null || "hevc".equals(m.group(5));
            int w = Integer.parseInt(m.group(2)), h = Integer.parseInt(m.group(3)), fps = Integer.parseInt(m.group(4));
            if ((hevc && !offered) || w % 2 != 0 || h % 2 != 0 || Math.max(w, h) > 1920 ||
                    w * h > 1920 * 1080 || fps > 60) throw new ProtocolException("Unsupported camera format");
            return new CameraFormat(w, h, fps, hevc, true);
        }
        // The host downscales matching larger frames, but rejects >1080p input.
        boolean better(int w, int h, int bestWidth) {
            return w >= width && h >= height && (bestWidth == 0 || w < bestWidth)
                    && (long)w * height == (long)h * width && (long)w * h <= 1920 * 1080;
        }
    }

    private synchronized void setDemand(boolean active) {
        if (stopped) return;
        demand = active ? new Burst() : null;
        notifyAll();
    }
    private void readDemand(String line) throws ProtocolException {
        if (line.equals("DEMAND 0")) setDemand(false);
        else if (line.equals("DEMAND 1")) setDemand(true);
        else throw new ProtocolException("Invalid camera demand");
    }
    void readDemand() throws IOException { readDemand(Tailnet.reply(cameraSocket)); }
    boolean standby() { return demand == null; }
    synchronized Burst awaitCamera() throws InterruptedException {
        while (!stopped && demand == null) wait();
        return demand;
    }
    synchronized void stopCamera() {
        stopped = true;
        demand = null;
        notifyAll();
    }
    boolean cameraExpired(long nowUs) {
        Burst current = demand;
        return startupExpired(nowUs) || nowUs >= cameraWriteDeadline || (current != null && nowUs >= current.deadline);
    }
    // A fast standby/resume must invalidate the old encoder and all its deltas.
    final class Burst {
        private volatile long deadline = clock.getAsLong() + 7000000;
        private boolean needsKey = true;
        boolean active() { return demand == this; }
        boolean camera(byte[] packet, int size, long us, boolean key) throws IOException {
            if (!active()) return false;
            long nowUs = clock.getAsLong();
            if (cameraExpired(nowUs)) throw new IOException("Camera stalled");
            if (us <= lastVideo || us > nowUs || size < 4 || size > MAX_VIDEO || packet[12] != 0 || packet[13] != 0 ||
                    !(packet[14] == 1 || (size >= 5 && packet[14] == 0 && packet[15] == 1)))
                throw new IOException("Invalid camera access unit");
            lastVideo = us;
            // The host learns its offset from the first packet. Don't calibrate
            // it against a stale picture or resume from a dependent delta.
            if (nowUs - us >= 250000) needsKey = true;
            else if ((key || !needsKey) && active()) {
                cameraWriteDeadline = deadline;
                try {
                    send(video, packet, size, us);
                    long sent = clock.getAsLong();
                    if (cameraExpired(sent)) throw new IOException("Camera stalled");
                    deadline = sent + 1500000;
                    needsKey = false;
                    return true;
                } finally { cameraWriteDeadline = Long.MAX_VALUE; }
            }
            return false;
        }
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
        int size = incoming.readInt();
        if (us <= received || (decoder == null ? size != PCM : size < 1 || size > MAX_OPUS))
            throw new IOException("Invalid speaker frame");
        if (decoder == null) incoming.readFully(pcm, 0, PCM);
        else {
            incoming.readFully(compressed, 0, size);
            if (decoder.convert(compressed, 0, size, pcm, 0) != PCM) throw new IOException("Invalid Opus duration");
        }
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
