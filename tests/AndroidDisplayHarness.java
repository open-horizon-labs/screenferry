package dev.daylight.display;

import dev.daylight.display.Viewer.DisplayReport;
import dev.daylight.display.Viewer.DisplayReport.Cause;
import dev.daylight.display.Viewer.DisplayReport.Stage;
import java.io.ByteArrayInputStream;
import java.io.DataInputStream;
import java.nio.ByteBuffer;
import java.io.EOFException;
import java.io.IOException;
import java.net.ProtocolException;
import java.net.SocketException;
import java.net.SocketTimeoutException;
import java.net.UnknownHostException;
import javax.net.ssl.SSLException;
import javax.net.ssl.SSLPeerUnverifiedException;

public final class AndroidDisplayHarness {
    static final String PRIVATE = "secret.example.ts.net\nDATA 0123456789abcdef";

    static void check(DisplayReport report, Stage stage, Cause cause, String hint) {
        String log = report.diagnostic(false), advice = report.message(false);
        assert log.contains("stage=" + stage + " cause=" + cause + " ") : log;
        assert advice.contains(hint) : advice;
        assert log.length() < 160 && advice.length() < 160;
        for (String text : new String[]{log, advice}) {
            assert !text.contains("secret") && !text.contains("012345") && !text.contains("\n");
        }
        assert report.diagnostic(true) == null;
        assert report.message(true).equals("Display disconnected.");
    }

    static void failure(Stage stage, Exception error, Cause cause, String hint) {
        DisplayReport report = new DisplayReport();
        report.stage = stage;
        report.fail(error);
        check(report, stage, cause, hint);
    }

    static final class Fragments extends ByteArrayInputStream {
        long now, delay;
        int wait;
        Fragments(byte[] wire) { super(wire); }

        @Override public int read(byte[] bytes, int offset, int length) {
            now += delay;
            return super.read(bytes, offset, delay == 0 ? length : 1);
        }
        @Override public int available() { return 0; }
        Viewer.DisplayInput stream() { return new Viewer.DisplayInput(this, ms -> wait = ms, () -> now); }
    }

    static void displayReads() throws IOException {
        byte[] ping = ByteBuffer.allocate(16).putInt(4).putLong(4).putInt(123).array();
        for (long delay : new long[]{50, 700, 950, 9000}) {
            Fragments source = new Fragments(ping);
            source.delay = delay;
            Viewer.DisplayInput stream = source.stream();
            stream.next(10000);
            DataInputStream input = new DataInputStream(stream);
            try {
                assert input.readInt() == 4;
                assert input.readLong() == 4;
                assert input.readInt() == 123;
                assert delay == 50;
            } catch (SocketTimeoutException expected) {
                // 700 ms fragments exceed the deadline in the payload, 950 in the header.
                assert delay > 50 && source.now >= 10000 && source.now - delay < 10000;
                assert source.wait == 10000 - (source.now - delay);
            }
        }
        Fragments buffered = new Fragments(ping);
        Viewer.DisplayInput stream = buffered.stream();
        DataInputStream input = new DataInputStream(stream);
        assert input.readInt() == 4 && input.readLong() == 4;
        FrameFeedback feedback = new FrameFeedback(bytes -> {
            if (buffered.now != 0) throw new AssertionError("Replied to pre-sleep ping");
        });
        assert feedback.packet(0x5346460100L, 0, input);
        buffered.now += 60000;
        try {
            feedback.packet(4, 4, input);
            throw new AssertionError("Accepted stale token");
        } catch (SocketTimeoutException expected) {}

        Fragments idle = new Fragments(new byte[12 * 20]);
        stream = idle.stream();
        input = new DataInputStream(stream);
        idle.now += 19000; // Slow startup, followed by regular static-desktop heartbeats.
        for (int n = 0; n < 19; ++n) {
            assert input.readInt() == 0 && input.readLong() == 0;
            stream.next(10000);
            idle.now += 2000;
        }
        idle.now += 8000;
        stream.next(10000); // Waking between records must not give the old stream a fresh budget.
        try {
            input.readInt();
            throw new AssertionError("Revived an expired stream");
        } catch (SocketTimeoutException expected) {}
    }

    public static void main(String[] args) throws IOException {
        displayReads();
        failure(Stage.CONNECT, new UnknownHostException(PRIVATE), Cause.ADDRESS, "Tailscale name");
        failure(Stage.CONNECT, new Tailnet.LookupTimeout(), Cause.DNS_TIMEOUT, "Open Tailscale and reconnect");
        failure(Stage.CONNECT, new SocketTimeoutException(PRIVATE), Cause.TIMEOUT, "display service");
        failure(Stage.CONNECT, new SSLPeerUnverifiedException(PRIVATE), Cause.VERIFY, "certificate");
        failure(Stage.CONNECT, new ProtocolException("The computer declined this workspace or selection."), Cause.DECLINED, "workspace");
        failure(Stage.CONNECT, new ProtocolException(PRIVATE), Cause.HANDSHAKE, "version");
        failure(Stage.HEADER, new IOException("Unknown stream"), Cause.FORMAT, "updates");
        failure(Stage.HEADER, new IOException("Unsupported stream dimensions"), Cause.SIZE, "smaller");
        failure(Stage.FIRST_FRAME, new SocketTimeoutException(PRIVATE), Cause.TIMEOUT, "No picture appeared");
        failure(Stage.STREAM, new SocketTimeoutException(PRIVATE), Cause.TIMEOUT, "Display interrupted");
        failure(Stage.STREAM, new SSLException(PRIVATE), Cause.NETWORK, "Tailscale");
        failure(Stage.STREAM, new SocketException("Decoder timed out"), Cause.NETWORK, "Tailscale");
        failure(Stage.STREAM, new IOException("Decoder timed out"), Cause.STALL, "decoder stopped responding");
        failure(Stage.STREAM, new IOException("Invalid frame length"), Cause.FORMAT, "Invalid display stream");
        failure(Stage.STREAM, new EOFException(PRIVATE), Cause.EOF, "unexpectedly");
        failure(Stage.STREAM, new IllegalArgumentException(PRIVATE), Cause.OTHER, "Reconnect");

        String host = "desktop.fleet.ts.net";
        Tailnet view = new Tailnet(host, "desk", true, false, false, null);
        DisplayReport lost = new DisplayReport();
        lost.stage = Stage.STREAM;
        lost.fail(new SocketException(PRIVATE));
        assert lost.canRecover(view, 15000, false);
        // A window closing must never turn into a request for a full desktop.
        for (String platform : new String[]{"windows", "macos"}) {
            Tailnet lookup = GuestWindows.route(host, "desk", platform, null);
            Tailnet window = lookup.selectWindow("0123456789abcdef0123456789abcdef", false, false);
            assert !lost.canRecover(window, 20000, false);
        }
        assert !lost.canRecover(view, 14999, false);
        assert !lost.canRecover(view, 20000, true);
        assert !lost.canRecover(new Tailnet(host, "desk", false, false, false, null), 20000, false);
        assert !lost.canRecover(new Tailnet(host, "desk", true, true, false, null), 20000, false);
        assert !lost.canRecover(new Tailnet(host, "desk", true, false, true, null), 20000, false);
        assert DisplayReport.replaced(12, 13);
        assert !DisplayReport.replaced(12, 12);
        assert !DisplayReport.replaced(0, 13);
        assert !DisplayReport.replaced(12, 0);
        for (Stage stage : new Stage[]{Stage.CONNECT, Stage.HEADER, Stage.FIRST_FRAME}) {
            DisplayReport early = new DisplayReport();
            early.stage = stage;
            early.fail(new SocketException(PRIVATE));
            assert !early.canRecover(view, 20000, false);
        }

        DisplayReport remote = new DisplayReport();
        remote.stage = Stage.STREAM;
        remote.fail(Cause.ENDED, new EOFException());
        remote.fail(new EOFException());
        check(remote, Stage.STREAM, Cause.ENDED, "computer ended");
        assert !remote.canRecover(view, 20000, false);

        DisplayReport codec = new DisplayReport();
        codec.stage = Stage.FIRST_FRAME;
        codec.fail(Cause.DECODER, new IllegalStateException(PRIVATE));
        codec.stage = Stage.STREAM;
        codec.fail(new SocketException(PRIVATE)); // DATA was closed to wake the reader.
        check(codec, Stage.FIRST_FRAME, Cause.DECODER, "decoder failed");
        assert !codec.canRecover(view, 20000, false);
        assert codec.diagnostic(false).contains("IllegalStateException");

        DisplayReport reader = new DisplayReport();
        reader.stage = Stage.STREAM;
        reader.fail(new SocketTimeoutException(PRIVATE));
        reader.fail(Cause.DECODER, new IllegalStateException(PRIVATE));
        check(reader, Stage.STREAM, Cause.TIMEOUT, "Tailscale");
    }
}
