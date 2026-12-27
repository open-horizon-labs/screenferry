package dev.daylight.display;

import java.io.*;
import java.net.*;
import java.security.KeyStore;
import java.security.cert.CertificateFactory;
import java.util.*;
import java.util.concurrent.*;
import javax.net.ssl.*;

public final class AndroidTailnetHarness {
    static final Tailnet.Resolver NO_DNS = (host, answer) -> {
        throw new AssertionError("Unexpected DNS query for " + host);
    };

    static final class Lookup implements Tailnet.Resolver {
        final CountDownLatch started = new CountDownLatch(1);
        final CountDownLatch cancelled = new CountDownLatch(1);
        CompletableFuture<List<InetAddress>> reply;

        public Runnable query(String host, CompletableFuture<List<InetAddress>> answer) {
            assert host.equals("demo.lab.ts.net");
            assert reply == null;
            reply = answer;
            started.countDown();
            return cancelled::countDown;
        }
    }

    static void lookup() throws Exception {
        InetAddress lan = InetAddress.getByName("192.168.0.1");
        InetAddress vpn = InetAddress.getByName("100.74.1.22");
        List<InetAddress> valid = Arrays.asList(lan, vpn);
        Lookup stalled = new Lookup();
        try (Tailnet route = new Tailnet("demo.lab.ts.net", "desk", true, false, false, stalled)) {
            try {
                route.resolve(1);
                throw new AssertionError("Accepted stalled lookup");
            } catch (Tailnet.LookupTimeout expected) {
                assert Tailnet.lookupAdvice(expected, "").contains("reconnect");
            }
            assert stalled.cancelled.getCount() == 0;
            assert !stalled.reply.complete(valid);
        }

        for (boolean cancel : new boolean[]{false, true}) {
            Lookup lookup = new Lookup();
            Tailnet route = new Tailnet("demo.lab.ts.net", "desk", true, false, false, lookup);
            FutureTask<InetSocketAddress> waiting = new FutureTask<>(() -> route.resolve(30000));
            new Thread(waiting).start();
            assert lookup.started.await(1, TimeUnit.SECONDS);
            if (cancel) route.cancel();
            else route.close();
            try {
                waiting.get(1, TimeUnit.SECONDS);
                throw new AssertionError("Closed route returned an endpoint");
            } catch (ExecutionException expected) {
                assert expected.getCause() instanceof SocketException : expected.getCause();
            }
            assert lookup.cancelled.getCount() == 0;
            assert !lookup.reply.complete(valid);
            try {
                route.resolve();
                throw new AssertionError("Reused closed route");
            } catch (SocketException expected) {}
        }

        // A response can win the future just before the UI cancels. The
        // caller still must not receive an endpoint from the closed route.
        class Racing implements Tailnet.Resolver {
            final Tailnet route = new Tailnet("demo.lab.ts.net", "desk", true, false, false, this);
            public Runnable query(String host, CompletableFuture<List<InetAddress>> answer) {
                answer.complete(valid);
                route.cancel();
                return () -> { throw new AssertionError("Cancelled completed lookup"); };
            }
        }
        try {
            new Racing().route.resolve();
            throw new AssertionError("Published DNS result after cancellation");
        } catch (SocketException expected) {}

        Tailnet.Resolver offline = (host, answer) -> {
            answer.completeExceptionally(new IOException("Private DNS error for " + host));
            return () -> { throw new AssertionError("Cancelled completed lookup"); };
        };
        try (Tailnet route = new Tailnet("demo.lab.ts.net", "desk", true, false, false, offline)) {
            try {
                route.connect(false);
                throw new AssertionError("Attached without DNS");
            } catch (UnknownHostException expected) {
                String advice = Tailnet.lookupAdvice(expected, "");
                assert advice.contains("Tailscale") && !advice.contains(route.host);
            }
        }

        Tailnet.Resolver recovered = (host, answer) -> {
            answer.complete(valid);
            return () -> { throw new AssertionError("Cancelled completed lookup"); };
        };
        try (Tailnet route = new Tailnet("demo.lab.ts.net", "desk", true, false, false, recovered);
             Tailnet probe = route.probe()) {
            assert probe.resolve().equals(new InetSocketAddress(vpn, 47834));
            assert route.resolve().equals(new InetSocketAddress(vpn, 47834));
        }
        Tailnet.Resolver offTailnet = (host, answer) -> {
            answer.complete(Collections.singletonList(lan));
            return () -> { throw new AssertionError("Cancelled completed lookup"); };
        };
        try (Tailnet route = new Tailnet("demo.lab.ts.net", "desk", true, false, false, offTailnet)) {
            try {
                route.resolve();
                throw new AssertionError("Accepted a LAN endpoint");
            } catch (UnknownHostException expected) {
                assert Tailnet.lookupAdvice(expected, "").contains("Tailscale name");
            }
        }
    }

    static void workspace() {
        String view = "android.intent.action.VIEW";
        String url = "screenferry://workspace?host=demo.lab.ts.net&workspace=desk&target=linux";
        Tailnet linux = Tailnet.workspaceLink(view, url, NO_DNS);
        assert linux.host.equals("demo.lab.ts.net") && linux.workspace.equals("desk");
        assert linux.target.equals("linux") && linux.input == 0;
        for (String name : new String[]{"desk:2", "desk%3A2"}) {
            Tailnet windows = Tailnet.workspaceLink(view, url.replace("desk", name).replace("linux", "windows"), NO_DNS);
            assert windows.workspace.equals("desk:2") && windows.target.equals("windows") && windows.input == 0;
        }
        for (String[] bad : new String[][]{
                {"demo.lab.ts.net", "desk", "linux"}, {"demo.lab.ts.net", "desk", "macOS"},
                {"demo.lab.ts.net", "desk", "windows 3"}, {"192.168.1.2", "desk", "windows"},
                {"demo.lab.ts.net", "desk\nREQUEST", "macos"}}) {
            try {
                GuestWindows.route(bad[0], bad[1], bad[2], NO_DNS);
                throw new AssertionError(Arrays.toString(bad));
            } catch (IllegalArgumentException expected) {}
        }
        assert Tailnet.workspaceLink("android.intent.action.MAIN", url, NO_DNS) == null;
        assert Tailnet.workspaceLink(view, null, NO_DNS) == null;
        for (String bad : new String[]{
                url + "&target=windows", url + "&keyboard=true", url + "&grant=token", url + "#",
                url + "&resume=true", url.replace("target=linux", "resume=1&target=linux"),
                url.replace(":", "%3A"), url.replace("host=", "host=x&role=camera&host="),
                url.replace("workspace?", "user@workspace?"), url.replace("workspace?", "workspace:443?"),
                url.replace("workspace?", "workspace/?"), url.replace("host=", "host=x&host="),
                url.replace("demo", "Demo"), url.replace("demo", "-demo"), url.replace("demo.", ""),
                url.replace("demo", "demo.foo"), url.replace("net", "net:47834"), url.replace("net", "net."),
                url.replace("desk", ""), url.replace("desk", ".desk"), url.replace("desk", "x%253Ay"),
                url.replace("desk", "desk%26mic=true"), url.replace("desk", "desk\n"),
                url.replace("desk", String.join("", Collections.nCopies(129, "x"))),
                url.replace("&target=linux", ""), url.replace("linux", "mac"), url.replace("linux", "Linux")})
            assert Tailnet.workspaceLink(view, bad, NO_DNS) == null : bad;
    }

    public static void main(String[] args) throws Exception {
        if (args[0].equals("lookup")) {
            lookup();
            return;
        }
        if (args[0].equals("workspace")) {
            workspace();
            return;
        }
        if (args[0].equals("input")) {
            input();
            return;
        }
        String host = "demo.lab.ts.net";
        for (String bad : new String[]{"100.64.1.2", "demo.ts.net", "*.lab.ts.net", "demo.lab.ts.net.example", "a..ts.net"}) {
            try { new Tailnet(bad, "test", false, false, false, NO_DNS); throw new AssertionError(bad); }
            catch (IllegalArgumentException expected) {}
        }
        try { new Tailnet(host, "test\nREQUEST", false, false, false, NO_DNS); throw new AssertionError(); }
        catch (IllegalArgumentException expected) {}
        for (String ip : new String[]{"100.64.0.1", "100.127.255.255"})
            assert Tailnet.tailnetAddress(InetAddress.getByName(ip));
        for (String ip : new String[]{"100.63.255.255", "100.128.0.1", "127.0.0.1", "::1"})
            assert !Tailnet.tailnetAddress(InetAddress.getByName(ip));

        List<byte[]> replies = new ArrayList<>();
        FrameFeedback feedback = new FrameFeedback(replies::add);
        long pts = 0x123489abcdefL;
        feedback.queued(pts, 1);
        feedback.decoded(pts, 1001);
        feedback.rendered(pts);
        assert replies.isEmpty();
        DataInputStream token = new DataInputStream(new ByteArrayInputStream(new byte[]{-1, 10, 0, 1}));
        try { feedback.packet(4, 4, token); throw new AssertionError(); }
        catch (IOException expected) {}
        assert feedback.packet(0x5346460100L, 0, token);
        assert feedback.packet(0x5346460100L, 0, token);
        assert feedback.packet(4, 4, token);
        feedback.queued(pts, 500L);
        feedback.decoded(pts, 1234500L);
        assert replies.size() == 2;
        feedback.rendered(pts);
        feedback.rendered(pts);
        assert replies.size() == 3;
        assert Arrays.equals(replies.get(0), new byte[]{12,0,0,0,0,0,0});
        assert Arrays.equals(replies.get(1), new byte[]{12,-1,10,0,1,0,0});
        assert Arrays.equals(replies.get(2), new byte[]{13,-119,-85,-51,-17,4,-46});
        feedback.queued(pts+1, 0);
        feedback.decoded(pts+1, 100000000L);
        feedback.rendered(pts+1);
        assert Arrays.equals(replies.get(3), new byte[]{13,-119,-85,-51,-16,-1,-1});

        KeyStore keys = KeyStore.getInstance(KeyStore.getDefaultType());
        keys.load(null, null);
        try (InputStream pem = new FileInputStream(args[0])) {
            keys.setCertificateEntry("lab", CertificateFactory.getInstance("X.509").generateCertificate(pem));
        }
        TrustManagerFactory trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        trust.init(keys);
        SSLContext context = SSLContext.getInstance("TLS");
        context.init(null, trust.getTrustManagers(), null);
        InetSocketAddress endpoint = new InetSocketAddress("127.0.0.1", Integer.parseInt(args[1]));
        if (args[2].startsWith("apps:")) {
            apps(endpoint, context.getSocketFactory(), args[2].split(":"));
            return;
        }
        if (args[2].startsWith("controller:")) {
            controller(endpoint, context.getSocketFactory(), args[2].split(":"));
            return;
        }
        if (args[2].startsWith("camera:")) {
            camera(endpoint, context.getSocketFactory(), args[2].substring(7));
            return;
        }
        if (args[2].startsWith("opus:")) {
            opus(endpoint, context.getSocketFactory(), args[2].substring(5));
            return;
        }
        if (args[2].startsWith("roles:")) {
            String[] cases = args[2].split(":", 3);
            mediaRoles(endpoint, context.getSocketFactory(), cases[1].equals("windows"), cases[2]);
            return;
        }
        if (args[2].startsWith("media:")) {
            media(endpoint, context.getSocketFactory(), args[2].substring(6));
            return;
        }
        boolean resume = args[2].startsWith("resume:");
        boolean viewer = args[2].startsWith("viewer:");
        String mode = resume || viewer ? args[2].substring(7) : args[2];
        boolean windows = mode.equals("windows");
        boolean keyboard = windows || mode.equals("keyboard") || mode.equals("both");
        boolean pointer = windows || mode.equals("pointer") || mode.equals("both");
        try (Tailnet route = new Tailnet(host, "desk", windows, keyboard, pointer, NO_DNS)) {
            Socket video = route.open(endpoint, context.getSocketFactory(), resume);
            assert !(windows && resume);
            assert mode.equals("linux") || keyboard || pointer;
            video.getOutputStream().write(new byte[]{6, 5, 0, 3, 0});
            assert new DataInputStream(video.getInputStream()).readInt() == 0x44435336;
            if (viewer) {
                ByteArrayOutputStream events = new ByteArrayOutputStream();
                FleetInput input = new FleetInput(route.input, bytes -> events.write(bytes, 0, bytes.length));
                input.focus(true);
                input.offer(FleetInput.MOUSE);
                events.reset();
                ViewerWire receiver = new ViewerWire() {
                    Frame capture(OutputStream out) throws IOException {
                        java.awt.image.BufferedImage image = new java.awt.image.BufferedImage(3, 2,
                                java.awt.image.BufferedImage.TYPE_INT_RGB);
                        javax.imageio.ImageIO.write(image, "png", out);
                        return new Frame(3, 2, input, true);
                    }
                    boolean click(Frame frame, int x, int y) {
                        return frame.matches(input) && input.click(x, y);
                    }
                };
                route.startViewer(receiver);
                route.startViewer(receiver);
                // A rejected side channel must leave display DATA usable.
                assert video.getInputStream().read() == 42;
                video.getOutputStream().write(events.toByteArray());
                video.getOutputStream().write(43);
            }
        } catch (SSLException ex) {
            if (!mode.equals("wildcard")) throw ex;
        } catch (ProtocolException ex) {
            if (!mode.equals("denied") && !(windows && resume)) throw ex;
        }
    }

    private static void cancelOnCommand(Tailnet route) {
        new Thread(() -> {
            new Scanner(System.in).nextLine();
            route.cancel();
        }).start();
    }

    private static void apps(InetSocketAddress endpoint, SSLSocketFactory tls, String[] cases) throws Exception {
        String target = cases[1];
        Tailnet lookup = GuestWindows.route("Demo.Lab.ts.net", "desk:2", target, NO_DNS);
        for (int i = 2; i < cases.length; i++) {
            if (i > 2) lookup = lookup.probe(); // Refresh after a completed search.
            String test = cases[i];
            assert !lookup.isWindow() && lookup.input == 0;
            try {
                lookup.connect(false);
                throw new AssertionError("Lookup opened a display");
            } catch (ProtocolException expected) {}
            if (test.equals("cancel")) cancelOnCommand(lookup);
            List<GuestWindows.Window> windows;
            try {
                windows = GuestWindows.list(lookup, endpoint, tls);
            } catch (SSLPeerUnverifiedException mismatch) {
                if (!test.equals("wildcard")) throw mismatch;
                continue;
            } catch (ProtocolException | java.nio.charset.CharacterCodingException malformed) {
                if (!test.equals("invalid")) throw malformed;
                continue;
            } catch (SocketException | SSLException cancelled) {
                if (!test.equals("cancel")) throw cancelled;
                continue;
            }
            if (test.equals("empty")) {
                assert windows.isEmpty();
            } else if (test.equals("bounds")) {
                assert windows.size() == 128;
                assert windows.get(0).app.equals(String.join("", Collections.nCopies(160, "文")));
                assert windows.get(0).title.equals(String.join("", Collections.nCopies(512, "\ud840\udc00")));
            } else {
                assert test.equals("open") || test.equals("denied") || test.equals("stop") : test;
                assert windows.size() == 2 && windows.get(0).title.isEmpty();
                GuestWindows.Window window = windows.get(1);
                assert window.app.equals("Text Editor") && window.title.equals("Über \"notes\" / \ud840\udc00");
                if (test.equals("open")) {
                    for (int mask = 0; mask < 4; mask++) windowStream(window, target, mask, endpoint, tls, test);
                } else {
                    windowStream(window, target, test.equals("stop") ? 3 : 0, endpoint, tls, test);
                }
            }
        }
    }

    private static void windowStream(GuestWindows.Window window, String target, int mask,
                                     InetSocketAddress endpoint, SSLSocketFactory tls, String test) throws Exception {
        try (Tailnet stream = window.open((mask & 1) != 0, (mask & 2) != 0)) {
            assert stream.isWindow() && stream.input == mask && stream.target.equals(target);
            assert stream.host.equals("demo.lab.ts.net") && stream.workspace.equals("desk:2");
            try {
                stream.connect(true);
                throw new AssertionError("Window used display resume");
            } catch (ProtocolException expected) {}
            try {
                stream.probe();
                throw new AssertionError("Window created a display retry");
            } catch (IllegalStateException expected) {}
            try {
                stream.mediaRoles();
                throw new AssertionError("Window enabled media discovery");
            } catch (ProtocolException expected) {}
            Socket video = stream.open(endpoint, tls, false);
            video.getOutputStream().write(new byte[]{6, 5, 0, 3, 0});
            DataInputStream data = new DataInputStream(video.getInputStream());
            if (test.equals("stop")) {
                cancelOnCommand(stream);
                try {
                    data.readInt();
                    throw new AssertionError("Read a frame after cancellation");
                } catch (SocketException | SSLException | EOFException expected) {}
            } else if (test.equals("denied")) {
                byte[] denial = new byte[7];
                data.readFully(denial);
                assert Arrays.equals(denial, "DENIED\n".getBytes("US-ASCII"));
            } else {
                assert data.readInt() == 0x44435336;
            }
        }
    }

    private static void controller(InetSocketAddress endpoint, SSLSocketFactory tls, String[] cases) throws Exception {
        boolean windows = cases[1].equals("windows"), keyboard = cases[2].equals("keyboard");
        String host = "demo.lab.ts.net";
        try (Tailnet display = new Tailnet(host, "desk", windows, true, false, NO_DNS)) {
            new InputWire(display, keyboard, System::nanoTime);
            throw new AssertionError("Accepted a display input route");
        } catch (IllegalArgumentException expected) {}

        byte[] key = {17,0,0,0,0,0,-32}, button = {1,0,42,0,7,0,0};
        byte[] press = keyboard ? key : button;
        Thread worker = Thread.currentThread();
        for (int i = 3; i < cases.length; ++i) {
            String test = cases[i];
            boolean[] granted = {false};
            java.util.concurrent.atomic.AtomicLong sleep = new java.util.concurrent.atomic.AtomicLong();
            try (InputWire wire = new InputWire(new Tailnet(host, "desk", windows, false, false, NO_DNS),
                    keyboard, () -> System.nanoTime() + sleep.get())) {
                assert !wire.send(press);
                List<InputWire.Screen> screens;
                try {
                    screens = wire.screens(endpoint, tls);
                    assert !test.equals("invalid");
                } catch (ProtocolException denied) {
                    if (!test.equals("invalid")) throw denied;
                    continue;
                }
                if (test.equals("empty")) {
                    assert screens.isEmpty();
                    continue;
                }
                assert screens.size() == 2;
                assert screens.get(0).head == (windows ? 0 : -1);
                InputWire.Screen choice = screens.get(1);
                assert choice.device.equals("0123456789abcdef");
                assert choice.session.equals("fedcba98765432100123456789abcdef");
                assert choice.head == (windows ? 1 : -1);
                assert !wire.send(press);
                try {
                    wire.run(choice, () -> {
                        assert Thread.currentThread() == worker && !granted[0] && !test.equals("denied");
                        granted[0] = true;
                        if (test.equals("slept")) {
                            sleep.set(TimeUnit.MINUTES.toNanos(1));
                            assert !wire.send(press) : "Replayed input after sleep";
                            return;
                        }
                        assert !wire.send(new byte[6]);
                        assert !wire.send(new byte[]{19,0,0,0,0,0,1});
                        assert !wire.send(new byte[]{-1,0,0,0,0,0,0});
                        assert !wire.send(keyboard ? button : key);
                        assert !wire.send(keyboard ? new byte[]{17,0,0,0,0,0,102} : new byte[]{3,0,0,0,0,0,17});
                        assert !wire.send(keyboard ? new byte[]{18,1,0,0,0,0,4} : new byte[]{4,0,1,0,0,0,0});
                        if (test.equals("stop")) {
                            assert wire.send(press);
                            assert wire.send(keyboard ? new byte[]{17,0,0,0,0,0,4} : new byte[]{0,0,32,0,26,0,0});
                            assert wire.send(keyboard ? new byte[]{18,0,0,0,0,0,4} : new byte[]{10,0,32,0,26,-1,-16});
                            // Stop from a different thread while Shift or the mouse button is still down.
                            new Thread(() -> {
                                new Scanner(System.in).nextLine();
                                wire.close();
                            }).start();
                        }
                    });
                    assert test.equals("stop") || test.equals("slept");
                } catch (IOException failure) {
                    if (test.equals("denied") || test.equals("unexpected")) assert failure instanceof ProtocolException;
                    if (test.equals("eof")) assert failure instanceof EOFException;
                }
                assert granted[0] != test.equals("denied");
                assert !wire.send(press);
                try {
                    wire.run(choice, () -> { throw new AssertionError("Reused a grant"); });
                    throw new AssertionError("Reused a search");
                } catch (ProtocolException expected) {}
            }
        }
    }

    private static void mediaRoles(InetSocketAddress endpoint, SSLSocketFactory tls, boolean windows, String cases) throws IOException {
        String host = "demo.lab.ts.net";
        for (boolean keyboard : new boolean[]{true, false}) {
            try (Tailnet invalid = new Tailnet(host, "desk", windows, keyboard, !keyboard, NO_DNS)) {
                invalid.mediaRoles();
                throw new AssertionError("Invalid query target");
            } catch (ProtocolException expected) {}
        }
        for (boolean input : new boolean[]{false, true}) {
            try (Tailnet route = new Tailnet(host, "desk", true, input, false, NO_DNS)) {
                for (int mask = 0; mask < 8; ++mask) {
                    if (!input && mask >= 1 && mask <= 7) continue;
                    try {
                        new MediaWire(route, (mask & 1) != 0, (mask & 2) != 0, (mask & 4) != 0, () -> 0);
                        throw new AssertionError("Invalid Windows media selection " + mask);
                    } catch (IllegalArgumentException expected) {}
                }
            }
        }
        for (String expected : cases.split(":")) {
            try (Tailnet route = new Tailnet(host, "desk", windows, false, false, NO_DNS)) {
                Set<String> roles = route.mediaRoles(endpoint, tls);
                Set<String> wanted = expected.equals("-") ? Collections.emptySet()
                        : new HashSet<>(Arrays.asList(expected.split(",")));
                assert roles.equals(wanted) : roles;
            } catch (ProtocolException denied) {
                if (!expected.equals("denied")) throw denied;
            } catch (SSLPeerUnverifiedException mismatch) {
                if (!expected.equals("wildcard")) throw mismatch;
            }
        }
    }

    private static void camera(InetSocketAddress endpoint, SSLSocketFactory tls, String mode) throws Exception {
        SpeakerProbe clock = new SpeakerProbe();
        try (MediaWire wire = new MediaWire(new Tailnet("demo.lab.ts.net", "desk", true, false, false, NO_DNS),
                                            false, false, true, clock::time)) {
            wire.beginStartup();
            try {
                wire.open(endpoint, tls, mode.equals("hevc"));
                if (mode.equals("invalid")) throw new AssertionError("Accepted invalid camera reply");
            } catch (ProtocolException denied) {
                if (mode.equals("invalid")) return;
                throw denied;
            }
            MediaWire.CameraFormat format = wire.format;
            assert format.negotiated && format.hevc == mode.equals("hevc");
            assert format.width == 640 && format.height == 360 && format.fps == 24;
            assert !format.better(320, 180, 0) && !format.better(640, 480, 0);
            assert !format.better(3840, 2160, 0);
            assert format.better(1920, 1080, 0) && format.better(1280, 720, 1920);
            assert format.better(640, 360, 1280) && !format.better(1280, 720, 640);
            if (mode.equals("always")) {
                assert !wire.standby();
                assert wire.cameraExpired(7000000);
                return;
            }
            assert wire.standby();
            assert wire.finishStartup();
            clock.now = 30000000;
            assert !wire.cameraExpired(clock.now);
            byte[] key = format.hevc ? new byte[]{0,0,1,64,1,1, 0,0,1,66,1,1, 0,0,1,68,1,1, 0,0,1,38,1,-128}
                                     : new byte[]{0,0,1,103,66, 0,0,1,104,-128, 0,0,1,101,-128};
            byte[] packet = new byte[12 + key.length];
            System.arraycopy(key, 0, packet, 12, key.length);
            MediaWire.Burst previous = null;
            for (int i = 0; i < 2; i++) {
                wire.readDemand();
                assert !wire.standby();
                MediaWire.Burst current = wire.awaitCamera();
                assert !wire.cameraExpired(clock.now + 6999999) && wire.cameraExpired(clock.now + 7000000);
                // A real camera takes at least a frame to produce its first IDR.
                // Avoid synchronizing picture expiry with the host demand poll.
                Thread.sleep(1000 / format.fps);
                if (previous != null) assert !previous.camera(packet, key.length, ++clock.now, true);
                assert !current.camera(packet, key.length, ++clock.now, false);
                assert current.camera(packet, key.length, ++clock.now, true);
                wire.readDemand();
                assert wire.standby();
                assert !current.camera(packet, key.length, ++clock.now, true);
                clock.now += 30000000;
                assert !wire.cameraExpired(clock.now);
                previous = current;
            }
        }
    }

    // The JVM has no Android codecs. Use actual libopus in both directions
    // through the host binding, not PCM or an invented compressed packet.
    private static int convert(boolean encode, byte[] input, int offset, int size, byte[] output, int start) throws IOException {
        String op = encode ? "OpusEncoder().encode" : "OpusDecoder().decode";
        Process process = new ProcessBuilder(System.getenv("TEST_PYTHON"), "-B", "-c",
                "import fleet_opus, sys; sys.stdout.buffer.write(fleet_opus." + op + "(sys.stdin.buffer.read()))")
                .redirectError(ProcessBuilder.Redirect.INHERIT).start();
        try (OutputStream in = process.getOutputStream()) { in.write(input, offset, size); }
        int used = 0;
        try (InputStream out = process.getInputStream()) {
            while (used < output.length - start) {
                int n = out.read(output, start + used, output.length - start - used);
                if (n < 0) break;
                used += n;
            }
            assert out.read() == -1;
        }
        return used;
    }
    private static void opus(InetSocketAddress endpoint, SSLSocketFactory tls, String mode) throws Exception {
        SpeakerProbe clock = new SpeakerProbe();
        try (MediaWire wire = new MediaWire(new Tailnet("demo.lab.ts.net", "desk", false, false, false, NO_DNS),
                                            true, true, false, clock::time)) {
            wire.encoder = (in, off, n, out, pos) -> convert(true, in, off, n, out, pos);
            wire.decoder = (in, off, n, out, pos) -> convert(false, in, off, n, out, pos);
            wire.open(endpoint, tls, false);
            boolean compressed = mode.equals("accepted");
            assert (wire.encoder != null) == compressed && (wire.decoder != null) == compressed;
            wire.startMicrophone();
            clock.now = 20000;
            byte[] packet = new byte[12 + MediaWire.PCM];
            Arrays.fill(packet, (byte)0x5a);
            assert wire.microphone(packet, clock.now);
            wire.mute(true, clock.now);
            clock.now = 40000;
            assert wire.microphone(packet, clock.now);
            assert wire.playSpeaker(new byte[MediaWire.PCM], new MediaWire.Speaker() {
                public void verify() { assert !wire.speakerExpired(clock.now); }
                public int write(byte[] pcm, int used) {
                    // libopus dithers digital silence by a few S16 units.
                    for (int i = 0; i < pcm.length; i += 2)
                        assert Math.abs((pcm[i] & 255) | (pcm[i + 1] << 8)) <= (compressed ? 8 : 0);
                    return pcm.length - used;
                }
            });
            wire.awaitRevocation();
        }
    }

    private static void media(InetSocketAddress endpoint, SSLSocketFactory tls, String mode) throws Exception {
        assert MediaWire.pinned(22, 22, 1);
        assert !MediaWire.pinned(22, 22, 2); // selected headphones plus another speaker
        assert !MediaWire.pinned(22, 22, 0);
        assert !MediaWire.pinned(22, 23, 1);
        assert !MediaWire.pinned(0, 0, 1);
        try {
            new MediaWire(new Tailnet("demo.lab.ts.net", "desk", false, false, false, NO_DNS), false, false, false, () -> 0);
            throw new AssertionError("No roles selected");
        } catch (IllegalArgumentException expected) {}
        boolean windows = mode.startsWith("windows:");
        boolean denied = mode.endsWith("denied");
        boolean mic = mode.contains("mic") || denied;
        boolean speaker = mode.contains("speaker");
        boolean camera = mode.contains("camera") || (denied && !windows);
        if (denied) {
            try (Tailnet query = new Tailnet("demo.lab.ts.net", "desk", windows, false, false, NO_DNS)) {
                Set<String> offered = query.mediaRoles(endpoint, tls);
                assert offered.equals(windows ? Collections.singleton("mic")
                        : new HashSet<>(Arrays.asList("mic", "speaker", "camera")));
            }
        }
        SpeakerProbe probe = new SpeakerProbe();
        try (MediaWire wire = new MediaWire(new Tailnet("demo.lab.ts.net", "desk", windows, false, false, NO_DNS),
                                            mic, speaker, camera, probe::time)) {
            wire.beginStartup();
            boolean lateGrant = mode.equals("mic:late-grant");
            if (lateGrant) probe.writeDelay = 60000000;
            try {
                wire.open(endpoint, tls, false);
                if (camera) {
                    assert !wire.format.negotiated && !wire.format.hevc && !wire.standby();
                    assert wire.format.width == 1280 && wire.format.height == 720 && wire.format.fps == 15;
                }
                if (lateGrant) throw new AssertionError("Accepted a stale media grant");
                if (denied) throw new AssertionError("Partial grant");
            } catch (SocketTimeoutException ex) {
                if (!lateGrant || wire.finishStartup()) throw ex;
                return;
            } catch (ProtocolException ex) {
                if (denied) return;
                throw ex;
            }
            if (mode.equals("mic:late-ready")) {
                probe.now = 19990000;
                wire.startMicrophone();
                probe.now = 20000000;
                assert !wire.finishStartup();
                probe.expectMicFailure(wire, new byte[12 + MediaWire.PCM], 19980000, "Microphone stalled");
                return;
            }
            assert wire.finishStartup();
            assert !wire.startupExpired(60000000);
            if (mode.equals("mic,speaker,camera:wake")) {
                wire.startMicrophone();
                MediaWire.Burst burst = wire.awaitCamera();
                probe.now = 60000000;
                probe.expectMicFailure(wire, new byte[12 + MediaWire.PCM], 10000, "Microphone stalled");
                probe.expectStall(wire, new byte[MediaWire.PCM]);
                assert probe.played.isEmpty();
                byte[] frame = new byte[18];
                frame[15] = 1;
                frame[16] = 0x65;
                try { burst.camera(frame, 6, 10000, true); throw new AssertionError("Sent a pre-sleep frame"); }
                catch (IOException expected) { assert "Camera stalled".equals(expected.getMessage()); }
                return;
            }
            if (mic && speaker && (windows || camera)) {
                // Leaving the independent display must not close any media socket.
                try (Tailnet display = new Tailnet(wire.route.host, "desk", windows, false, false, NO_DNS)) {
                    Socket video = display.open(endpoint, tls, false);
                    video.getOutputStream().write(new byte[]{6, 5, 0, 3, 0});
                    assert new DataInputStream(video.getInputStream()).readInt() == 0x44435336;
                }
            }
            if (speaker) probe.exercise(wire, mode);
            if (mic) probe.exerciseMic(wire, mode);
            if (camera) {
                byte[] packet = new byte[18];
                packet[15] = 1;
                packet[16] = 0x65;
                packet[17] = (byte)0x80;
                probe.now = 800000;
                MediaWire.Burst burst = wire.awaitCamera();
                assert !burst.camera(packet, 6, 300000, true); // Backlog before the first picture
                packet[16] = 0x41;
                assert !burst.camera(packet, 6, 740000, false);
                packet[16] = 0x65;
                assert burst.camera(packet, 6, 780000, true);
                try { burst.camera(packet, 6, 780000, true); throw new AssertionError("Replayed video"); }
                catch (IOException expected) {}
                try { burst.camera(packet, 6, 800001, true); throw new AssertionError("Future video"); }
                catch (IOException expected) {}
                packet[15] = 2;
                try { burst.camera(packet, 6, 790000, true); throw new AssertionError("Not Annex B"); }
                catch (IOException expected) {}
                packet[15] = 1;
                packet[16] = 0x41;
                probe.now = 1100000;
                assert !burst.camera(packet, 6, 850000, false); // Exactly at the age limit
                assert !burst.camera(packet, 6, 1080000, false);
                assert wire.cameraExpired(2300000); // Drops don't extend the grant
                packet[16] = 0x65;
                assert burst.camera(packet, 6, 1090000, true);
                packet[16] = 0x41;
                probe.now = 1200000;
                assert burst.camera(packet, 6, 1180000, false);
                assert !wire.cameraExpired(2699999);
                if (mode.equals("linux:camera")) {
                    probe.writeDelay = 1500000;
                    try { burst.camera(packet, 6, 1200000, false); throw new AssertionError("Revived video"); }
                    catch (IOException expected) { assert "Camera stalled".equals(expected.getMessage()); }
                    assert wire.cameraExpired(probe.now);
                }
            }
            wire.awaitRevocation();
        }
    }

    private static final class SpeakerProbe implements MediaWire.Speaker {
        long now, writeDelay;
        long time() {
            long result = now;
            now += writeDelay;
            return result;
        }
        void exerciseMic(MediaWire wire, String mode) throws IOException {
            byte[] packet = new byte[12 + MediaWire.PCM];
            Arrays.fill(packet, (byte)0x5a);
            now = 300000;
            wire.startMicrophone();
            if (mode.equals("mic:blocked")) {
                writeDelay = 750000; // Elapse between pre-write and completion checks.
                expectMicFailure(wire, packet, 280000, "Microphone stalled");
                assert wire.microphoneExpired(1050000);
                return;
            }
            if (mode.equals("mic:startup") || mode.equals("mic:stale")) {
                if (mode.equals("mic:stale")) {
                    now += 20000;
                    assert wire.microphone(packet, 300000);
                }
                long deadline = now + 750000;
                for (now += 100000; now < deadline; now += 20000)
                    assert !wire.microphone(packet, now - 60001);
                assert !wire.microphoneExpired(deadline - 1);
                assert wire.microphoneExpired(deadline);
                now = deadline;
                expectMicFailure(wire, packet, now - 20000, "Microphone stalled");
                return;
            }
            assert !wire.microphone(packet, 239999);
            expectMicFailure(wire, packet, 239999, "Invalid microphone timestamp");
            expectMicFailure(wire, packet, 300001, "Invalid microphone timestamp");
            assert wire.microphone(packet, 240000);
            wire.mute(true, 301000);
            now = 320000;
            assert wire.microphone(packet, 300000);
            Arrays.fill(packet, (byte)0x5a);
            wire.mute(false, 385000);
            now = 400001;
            assert !wire.microphone(packet, 340000);
            expectMicFailure(wire, packet, 340000, "Invalid microphone timestamp");
            assert wire.microphone(packet, 380000);
            Arrays.fill(packet, (byte)0x6b);
            now = 420000;
            assert wire.microphone(packet, 400000);
            expectMicFailure(wire, packet, 400000, "Invalid microphone timestamp");
        }
        void expectMicFailure(MediaWire wire, byte[] packet, long stamp, String reason) throws IOException {
            try { wire.microphone(packet, stamp); throw new AssertionError(reason); }
            catch (IOException expected) { assert reason.equals(expected.getMessage()); }
        }
        boolean blocked, removed;
        final List<Byte> played = new ArrayList<>();
        public void verify() throws IOException {
            if (removed) throw new IOException("Route removed");
        }
        public int write(byte[] pcm, int used) {
            if (blocked) {
                now += 70000;
                return 0;
            }
            for (byte sample : pcm) assert sample == pcm[0];
            played.add(pcm[0]);
            return pcm.length - used;
        }
        void exercise(MediaWire wire, String mode) throws Exception {
            byte[] pcm = new byte[MediaWire.PCM];
            if (mode.equals("speaker:blocked")) {
                blocked = true;
                for (int i = 0; i < 10; i++) assert !wire.playSpeaker(pcm, this);
                assert now == 700000;
                expectStall(wire, pcm);
                assert played.isEmpty();
                return;
            }
            boolean startup = mode.equals("speaker:startup");
            if (!startup) {
                now = 20000;
                assert wire.playSpeaker(pcm, this);
                assert played.equals(Collections.singletonList((byte)0x33));
            }
            if (startup || mode.equals("speaker:stale")) {
                long deadline = now + 750000;
                now += 150000;
                for (; now < deadline; now += 20000) assert !wire.playSpeaker(pcm, this);
                assert !wire.speakerExpired(deadline - 1);
                assert wire.speakerExpired(deadline);
                expectStall(wire, pcm);
                assert played.size() == (startup ? 0 : 1);
                return;
            }
            now += 100000;
            if (mode.equals("speaker:removed")) {
                removed = true;
                try { wire.playSpeaker(pcm, this); throw new AssertionError("Lost route ignored"); }
                catch (IOException expected) { assert expected.getMessage().equals("Route removed"); }
                return;
            }
            assert !wire.playSpeaker(pcm, this);
            assert wire.playSpeaker(pcm, this);
            assert played.equals(Arrays.asList((byte)0x33, (byte)0x55));
            now += 100000;
            assert !wire.playSpeaker(pcm, this);
            try { wire.playSpeaker(pcm, this); throw new AssertionError("Replayed late frame"); }
            catch (IOException expected) { assert expected.getMessage().equals("Invalid speaker frame"); }
            assert played.size() == 2;
        }
        void expectStall(MediaWire wire, byte[] pcm) throws Exception {
            try { wire.playSpeaker(pcm, this); throw new AssertionError("Speaker did not expire"); }
            catch (IOException expected) { assert wire.speakerExpired(now); }
        }
    }

    private static void input() {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        FleetInput mouse = new FleetInput(2, msg -> bytes.write(msg, 0, msg.length));
        mouse.focus(true);
        assert !mouse.click(0, 0);
        mouse.offer(2);
        ViewerWire.Frame frame = new ViewerWire.Frame(4, 3, mouse, true);
        assert frame.clickable && frame.matches(mouse);
        assert !frame.matches(new FleetInput(2, msg -> { throw new AssertionError(); }));
        mouse.focus(false);
        assert !mouse.click(0, 0);
        mouse.focus(true);
        assert !frame.matches(mouse);
        frame = new ViewerWire.Frame(4, 3, mouse, true);
        mouse.offer(0);
        mouse.offer(2);
        assert !frame.matches(mouse);
        frame = new ViewerWire.Frame(4, 3, mouse, true);
        mouse.invalidateFrame();
        assert !frame.matches(mouse);
        mouse.point(1, 5, 6, 0);
        assert !mouse.click(1, 1);
        assert !new ViewerWire.Frame(4, 3, mouse, true).clickable;
        mouse.point(2, 5, 6, 0);
        assert !new ViewerWire.Frame(4, 3, mouse, false).clickable;
        bytes.reset();
        for (int requested : new int[]{0, 3}) {
            FleetInput denied = new FleetInput(requested, msg -> bytes.write(msg, 0, msg.length));
            denied.focus(true);
            assert !denied.key(30, true, false);
            denied.point(1, 1, 1, 0);
            denied.offer(requested == 0 ? 7 : 4); // Never substitute a trackpad or unrequested grant.
            assert !denied.key(30, true, false);
            denied.point(8, 2, 2, 0);
            denied.focus(false);
            assert bytes.size() == 0;
        }
        FleetInput scoped = new FleetInput(3, msg -> bytes.write(msg, 0, msg.length));
        scoped.offer(1);
        assert !scoped.key(30, true, false);
        scoped.focus(true);
        scoped.point(1, 1, 1, 0);
        assert scoped.key(29, true, false); // Left Ctrl
        assert scoped.key(30, true, false); // A
        scoped.key(30, true, true);
        assert !scoped.key(116, true, false); // Power
        scoped.key(30, false, false);
        scoped.focus(false); // Ctrl is still held. Action 19/0 releases it.
        scoped.focus(true);
        scoped.key(29, true, true); // Stale repeat after regaining focus
        scoped.key(29, false, false);
        scoped.offer(2);
        assert !scoped.key(30, true, false);
        scoped.point(1, 65535, 256, 0);
        scoped.point(1, 65535, 256, 0);
        scoped.point(3, 42, 7, -1);
        scoped.point(4, 0, 0, 0);
        scoped.point(8, 42, 7, 0);
        scoped.offer(0); // Revoke while right mouse button is down.
        scoped.point(9, 42, 7, 0);
        scoped.focus(false);
        assert Arrays.equals(bytes.toByteArray(), new byte[]{
            19,0,0,0,0,0,1, 17,0,0,0,0,0,-32, 17,0,0,0,0,0,4, 18,0,0,0,0,0,4,
            19,0,0,0,0,0,0, 19,0,0,0,0,0,1, 19,0,0,0,0,0,2, 1,-1,-1,1,0,0,0,
            3,0,42,0,7,-1,-1, 4,0,0,0,0,0,0, 8,0,42,0,7,0,0, 19,0,0,0,0,0,0
        });
    }
}
