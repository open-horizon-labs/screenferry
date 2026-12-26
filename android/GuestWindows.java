package dev.daylight.display;

import java.io.*;
import java.net.*;
import java.nio.ByteBuffer;
import java.nio.CharBuffer;
import java.nio.charset.StandardCharsets;
import java.util.*;
import javax.net.ssl.SSLSocketFactory;

// APPS1 returns one compact UTF-8 array followed by LF and EOF. A selection
// keeps its original destination, never the current contents of the form.
final class GuestWindows {
    static Tailnet route(String host, String workspace, String target, Tailnet.Resolver resolver) {
        return Tailnet.windowLookup(host, workspace, target, resolver);
    }

    static final class Window {
        final String app, title;
        private final String id;
        private final Tailnet lookup;

        private Window(Tailnet lookup, String id, String app, String title) {
            this.lookup = lookup;
            this.id = id;
            this.app = app;
            this.title = title;
        }

        Tailnet open(boolean keyboard, boolean mouse) {
            return lookup.selectWindow(id, keyboard, mouse);
        }
    }

    static List<Window> list(Tailnet route) throws IOException {
        return list(route, null, (SSLSocketFactory)SSLSocketFactory.getDefault());
    }

    static List<Window> list(Tailnet route, InetSocketAddress address, SSLSocketFactory factory) throws IOException {
        if (!route.isWindowLookup()) throw new ProtocolException("Start a new window search.");
        try (Tailnet lookup = route;
             Socket query = lookup.channel(address == null ? lookup.resolve() : address, factory, "APPS1", "")) {
            // Allow 12 seconds for the guest, but don't let a trickling reply
            // restart the window-list deadline on every read.
            long deadline = System.nanoTime() + 15_000_000_000L;
            InputStream in = query.getInputStream();
            byte[] bytes = new byte[65536 + 1];
            int size = 0;
            while (true) {
                long remaining = deadline - System.nanoTime();
                if (remaining <= 0) throw new SocketTimeoutException("Window lookup timed out.");
                query.setSoTimeout((int)((remaining + 999999) / 1000000));
                int n = in.read(bytes, size, bytes.length - size);
                if (n < 0) break;
                size += n;
                if (size == bytes.length) throw invalid();
            }
            CharBuffer text = StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(bytes, 0, size));
            return new GuestWindows(text).windows(lookup);
        }
    }

    // Parse only the flat schema in fleet_apps.py. General object decoders can
    // silently replace duplicate names, coerce values or accept trailing data.
    private final CharBuffer text;

    private GuestWindows(CharBuffer text) { this.text = text; }

    private static ProtocolException invalid() {
        return new ProtocolException("Invalid application window list.");
    }

    private char next() throws ProtocolException {
        if (!text.hasRemaining()) throw invalid();
        return text.get();
    }

    private boolean take(char c) {
        if (!text.hasRemaining() || text.charAt(0) != c) return false;
        text.get();
        return true;
    }

    private void expect(char c) throws ProtocolException {
        if (!take(c)) throw invalid();
    }

    private List<Window> windows(Tailnet lookup) throws ProtocolException {
        List<Window> result = new ArrayList<>();
        Set<String> ids = new HashSet<>();
        expect('[');
        if (!take(']')) {
            do {
                if (result.size() == 128) throw invalid();
                expect('{');
                String id = null, app = null, title = null;
                for (int i = 0; i < 3; i++) {
                    if (i > 0) expect(',');
                    String key = string(5);
                    expect(':');
                    if (key.equals("id") && id == null) id = string(32);
                    else if (key.equals("app") && app == null) app = string(160);
                    else if (key.equals("title") && title == null) title = string(512);
                    else throw invalid();
                }
                expect('}');
                if (!Tailnet.WINDOW_ID.matcher(id).matches() || !ids.add(id) || app.isEmpty()) throw invalid();
                result.add(new Window(lookup, id, app, title));
            } while (take(','));
            expect(']');
        }
        expect('\n');
        if (text.hasRemaining()) throw invalid();
        return Collections.unmodifiableList(result);
    }

    private String string(int limit) throws ProtocolException {
        expect('"');
        StringBuilder value = new StringBuilder();
        boolean high = false;
        while (!take('"')) {
            char c = next();
            if (c == '\\') {
                c = next();
                if (c == 'u') {
                    int code = 0;
                    for (int i = 0; i < 4; i++) {
                        char digit = next();
                        int hex = Character.digit(digit, 16);
                        if (digit > 127 || hex < 0) throw invalid();
                        code = (code << 4) | hex;
                    }
                    c = (char)code;
                } else if (c != '"' && c != '\\' && c != '/') {
                    // All remaining JSON escapes are forbidden control characters.
                    throw invalid();
                }
            }
            // Count Unicode code points, including escaped surrogate pairs.
            if (Character.isISOControl(c) || Character.isLowSurrogate(c) != high) throw invalid();
            high = Character.isHighSurrogate(c);
            if (!high && --limit < 0) throw invalid();
            value.append(c);
        }
        if (high) throw invalid();
        return value.toString();
    }
}
