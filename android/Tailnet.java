package dev.daylight.display;

import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.security.cert.*;
import java.util.*;
import java.util.concurrent.*;
import javax.net.ssl.*;

// One display, media or input lifetime, or a single APPS1 lookup or stream.
final class Tailnet implements Closeable {
    private static final String LABEL = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?";
    private static final String HOST = LABEL + "\\." + LABEL + "\\.ts\\.net";
    private static final String WORKSPACE = "[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}";

    // Match the entire raw URI, not Android's permissively decoded query map.
    // A handoff can suggest an endpoint, never an input or media role.
    static Tailnet workspaceLink(String action, String uri, Resolver resolver) {
        if (!"android.intent.action.VIEW".equals(action) || uri == null || uri.length() > 600 ||
                !uri.startsWith("screenferry:")) return null;
        java.util.regex.Matcher match = java.util.regex.Pattern.compile(
                "screenferry://workspace\\?host=(" + HOST + ")&workspace=(" + WORKSPACE +
                ")&target=(linux|windows)").matcher(uri.replace("%3A", ":"));
        if (!match.matches()) return null;
        return new Tailnet(match.group(1), match.group(2), match.group(3).equals("windows"), false, false, resolver);
    }

    final String host, workspace, target;
    final int input;
    static final java.util.regex.Pattern WINDOW_ID = java.util.regex.Pattern.compile("[0-9a-f]{32}");
    // null for ordinary routes, empty for a lookup, exact token for a window.
    private final String windowId;
    // Each session owns its own set. Close transports first
    // so cancellation never waits for a peer to finish TLS shutdown.
    private final List<Socket> transports = new ArrayList<>(), channels = new ArrayList<>();
    private boolean closed;
    private final Resolver resolver;
    private CompletableFuture<List<InetAddress>> pending;
    private interface ViewerChannel { Socket open(Tailnet lane) throws IOException; }
    private ViewerChannel viewerChannel;
    private Tailnet viewer;

    Tailnet(String host, String workspace, boolean windows, boolean keyboard, boolean pointer, Resolver resolver) {
        this(host, workspace, windows ? "windows" : "linux", keyboard, pointer, resolver, null);
    }

    private Tailnet(String host, String workspace, String target, boolean keyboard, boolean pointer,
                    Resolver resolver, String windowId) {
        this.resolver = resolver;
        this.host = host.trim().toLowerCase(Locale.ROOT);
        if (!this.host.matches(HOST))
            throw new IllegalArgumentException("Enter the full machine.tailnet.ts.net name from Tailscale.");
        this.workspace = workspace.trim();
        if (!this.workspace.matches(WORKSPACE))
            throw new IllegalArgumentException("Enter the workspace name configured on the computer.");
        this.target = target;
        this.windowId = windowId;
        input = (keyboard ? FleetInput.KEYBOARD : 0) | (pointer ? FleetInput.MOUSE : 0);
    }

    static Tailnet windowLookup(String host, String workspace, String target, Resolver resolver) {
        if (!"windows".equals(target) && !"macos".equals(target))
            throw new IllegalArgumentException("Choose Windows or macOS for application windows.");
        return new Tailnet(host, workspace, target, false, false, resolver, "");
    }

    boolean isWindowLookup() { return "".equals(windowId); }
    boolean isWindow() { return windowId != null && !windowId.isEmpty(); }

    Tailnet selectWindow(String id, boolean keyboard, boolean mouse) {
        if (!isWindowLookup() || !WINDOW_ID.matcher(id).matches())
            throw new IllegalArgumentException("Choose a listed window.");
        return new Tailnet(host, workspace, target, keyboard, mouse, resolver, id);
    }

    Tailnet probe() {
        if (isWindowLookup()) return windowLookup(host, workspace, target, resolver);
        if (isWindow()) throw new IllegalStateException("Window streams cannot probe a display.");
        return new Tailnet(host, workspace, target.equals("windows"), false, false, resolver);
    }

    // Start a platform DNS request and return its cancellation handle. Only
    // the waiting route may open a socket, never a resolver callback.
    interface Resolver {
        Runnable query(String host, CompletableFuture<List<InetAddress>> answer);
    }

    static final class LookupTimeout extends SocketTimeoutException {}
    static final String DNS_TIMEOUT = "Tailscale DNS timed out. Open Tailscale and reconnect, even if it says Connected. Then try again.";
    static final String ADDRESS = "Computer not found. Check its Tailscale name and reconnect in the Tailscale app.";

    static String lookupAdvice(Exception error, String otherwise) {
        if (error instanceof LookupTimeout) return DNS_TIMEOUT;
        if (error instanceof UnknownHostException) return ADDRESS;
        return otherwise;
    }

    static boolean tailnetAddress(InetAddress address) {
        byte[] ip = address.getAddress();
        return ip.length == 4 && ip[0] == 100 && (ip[1] & 192) == 64;
    }

    InetSocketAddress resolve() throws IOException {
        return resolve(5000);
    }

    InetSocketAddress resolve(int timeoutMs) throws IOException {
        CompletableFuture<List<InetAddress>> answer = new CompletableFuture<>();
        synchronized (this) {
            if (closed) throw new SocketException("Cancelled");
            if (pending != null) throw new ProtocolException("Lookup already in progress");
            pending = answer;
        }
        try {
            Runnable cancel = resolver.query(host, answer);
            List<InetAddress> addresses;
            try {
                addresses = answer.get(timeoutMs, TimeUnit.MILLISECONDS);
            } catch (TimeoutException timeout) {
                throw new LookupTimeout();
            } catch (CancellationException cancelled) {
                throw new SocketException("Cancelled");
            } catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
                throw new InterruptedIOException("Interrupted during Tailscale lookup");
            } catch (ExecutionException failed) {
                UnknownHostException error = new UnknownHostException("Tailscale lookup failed");
                error.initCause(failed.getCause());
                throw error;
            } finally {
                if (!answer.isDone() || answer.isCancelled()) {
                    answer.cancel(false);
                    cancel.run();
                }
            }
            synchronized (this) {
                if (closed) throw new SocketException("Cancelled");
            }
            for (InetAddress address : addresses) {
                if (tailnetAddress(address)) return new InetSocketAddress(address, 47834);
            }
            throw new UnknownHostException("No Tailscale address");
        } finally {
            synchronized (this) { pending = null; }
        }
    }

    Socket connect(boolean resume) throws IOException {
        return open(null, (SSLSocketFactory)SSLSocketFactory.getDefault(), resume);
    }

    // Discovery is a snapshot, not a grant. Join on a separate route.
    Set<String> mediaRoles() throws IOException {
        return mediaRoles(null, (SSLSocketFactory)SSLSocketFactory.getDefault());
    }

    Set<String> mediaRoles(InetSocketAddress address, SSLSocketFactory factory) throws IOException {
        if (windowId != null || input != 0) throw new ProtocolException("Choose a workspace without input.");
        try (Socket query = channel(address == null ? resolve() : address, factory, "MEDIA1", "")) {
            String line = reply(query);
            if (query.getInputStream().read() != -1)
                throw new ProtocolException("Unexpected data after media selection.");
            switch (line) {
                case "ROLES -": return Collections.emptySet();
                case "ROLES mic": return Collections.singleton("mic");
                case "ROLES speaker": return Collections.singleton("speaker");
                case "ROLES mic,speaker": return new HashSet<>(Arrays.asList("mic", "speaker"));
                case "ROLES camera":
                case "ROLES mic,camera":
                case "ROLES speaker,camera":
                case "ROLES mic,speaker,camera":
                    if (target.equals("linux") || target.equals("windows"))
                        return new HashSet<>(Arrays.asList(line.substring("ROLES ".length()).split(",")));
            }
            throw new ProtocolException("Invalid media selection.");
        }
    }

    private static void send(Socket socket, String message) throws IOException {
        socket.getOutputStream().write((message + "\n").getBytes(StandardCharsets.US_ASCII));
    }

    static String reply(Socket socket) throws IOException {
        InputStream in = socket.getInputStream();
        StringBuilder line = new StringBuilder();
        while (line.length() < 128) {
            int c = in.read();
            if (c == '\n') {
                String reply = line.toString();
                if (reply.equals("DENIED")) throw new ProtocolException("The computer declined this workspace or selection.");
                if (reply.startsWith("ERROR ")) throw new ProtocolException("The computer couldn't start the display.");
                return reply;
            }
            if (c < 32 || c > 126) break;
            line.append((char)c);
        }
        throw new ProtocolException("The computer didn't complete the handshake.");
    }
    private static String expect(Socket socket, String verb, boolean nonce) throws IOException {
        String reply = reply(socket);
        if (!nonce && reply.equals(verb)) return "";
        if (nonce && reply.matches(verb + " [0-9a-f]{32}")) return reply.substring(verb.length() + 1);
        throw new ProtocolException("The computer didn't complete the display handshake.");
    }

    Socket channel(InetSocketAddress address, SSLSocketFactory factory, String mode, String argument) throws IOException {
        if ("APPS1".equals(mode)) {
            if (windowId == null || !argument.isEmpty()) throw new ProtocolException("Choose an application route.");
            if (isWindow()) argument = windowId + " " + input;
        } else if (windowId != null) {
            throw new ProtocolException("Application routes only support windows.");
        }
        Socket raw = new Socket(Proxy.NO_PROXY);
        synchronized (this) {
            if (closed) { raw.close(); throw new SocketException("Cancelled"); }
            transports.add(raw);
        }
        raw.connect(address, 8000);
        raw.setTcpNoDelay(true);
        raw.setSoTimeout(8000);
        SSLSocket tls = (SSLSocket)factory.createSocket(raw, host, address.getPort(), true);
        synchronized (this) {
            if (closed) { tls.close(); throw new SocketException("Cancelled"); }
            channels.add(tls);
        }
        SSLParameters parameters = tls.getSSLParameters();
        parameters.setEndpointIdentificationAlgorithm("HTTPS");
        tls.setSSLParameters(parameters);
        tls.startHandshake();
        // Require an exact DNS SAN as well as platform chain and hostname verification.
        X509Certificate leaf = (X509Certificate)tls.getSession().getPeerCertificates()[0];
        try {
            Collection<List<?>> names = leaf.getSubjectAlternativeNames();
            if (names != null) for (List<?> entry : names) {
                if (Integer.valueOf(2).equals(entry.get(0)) && host.equalsIgnoreCase((String)entry.get(1))) {
                    send(tls, "TAILNET " + mode + " " + workspace + " " + target +
                            (argument.isEmpty() ? "" : " " + argument));
                    return tls;
                }
            }
        } catch (CertificateParsingException invalid) {
            throw new SSLException(invalid);
        }
        throw new SSLPeerUnverifiedException("Expected the exact Tailscale machine name");
    }

    Socket open(InetSocketAddress address, SSLSocketFactory factory, boolean resume) throws IOException {
        if (isWindowLookup()) throw new ProtocolException("Choose a listed window.");
        if (resume && !target.equals("linux")) throw new ProtocolException("Only Linux displays can resume a workspace.");
        if (address == null) address = resolve();
        // APPS1 goes straight to DCS6; no CONTROL lease, probe or OK.
        if (isWindow()) return channel(address, factory, "APPS1", "");
        String roles = resume ? "display,resume" : "display";
        if ((input & FleetInput.KEYBOARD) != 0) roles += ",keyboard";
        if ((input & FleetInput.MOUSE) != 0) roles += ",mouse";
        Socket commands = channel(address, factory, "CONTROL", roles);
        String probe = expect(commands, "PROBE", true);
        try (Socket proof = channel(address, factory, "DATA", probe)) {
            send(commands, "PROOF " + expect(proof, "PROOF", true));
            expect(commands, "READY", false);
        }
        commands.setSoTimeout(60000);
        send(commands, "REQUEST");
        String ticket = expect(commands, "START", true);
        Socket video = channel(address, factory, "DATA", ticket);
        expect(video, "OK", false);
        InetSocketAddress endpoint = address;
        viewerChannel = lane -> lane.channel(endpoint, factory, "VIEWER1", ticket);
        return video;
    }

    // Called after the first rendered frame. Use the accepted DATA destination,
    // not a second DNS lookup. APPS1 and local displays have no START ticket.
    synchronized void startViewer(ViewerWire receiver) {
        if (closed || viewerChannel == null) return;
        ViewerChannel open = viewerChannel;
        viewerChannel = null;
        Tailnet lane = viewer = probe();
        new Thread(() -> {
            try (Tailnet lease = lane) {
                Socket socket = open.open(lease);
                expect(socket, "OK", false);
                receiver.serve(socket, lease::cancel);
            } catch (IOException ignored) {
                // Older hosts can refuse VIEWER1. Never retry or end the display.
            }
        }, "Screenferry viewer").start();
    }

    // Mark the route closed on the cancelling thread, before dispatching
    // potentially blocking socket teardown off the UI thread.
    private synchronized boolean stop() {
        if (closed) return false;
        closed = true;
        if (pending != null) pending.cancel(false);
        if (viewer != null) viewer.cancel();
        return true;
    }

    void cancel() {
        if (stop() && !transports.isEmpty()) new Thread(this::closeSockets, "Close Tailscale route").start();
    }

    @Override public void close() {
        if (stop()) closeSockets();
    }

    private void closeSockets() {
        for (Socket socket : transports) try { socket.close(); } catch (IOException ignored) {}
        for (Socket socket : channels) try { socket.close(); } catch (IOException ignored) {}
    }
}
