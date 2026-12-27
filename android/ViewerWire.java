package dev.daylight.display;

import java.io.*;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.UUID;
import java.util.concurrent.*;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

// One VIEWER1 lane per accepted display. The worker owns the last screenshot;
// the UI owns the surface, its generation and the current pointer grant.
abstract class ViewerWire {
    private static final int MAX_PNG = 32 * 1024 * 1024;
    static final class Frame {
        final int width, height;
        private final FleetInput input;
        private final long generation;
        final boolean clickable;
        Frame(int width, int height, FleetInput input, boolean idle) {
            this.width = width;
            this.height = height;
            this.input = input;
            generation = input.generation();
            clickable = idle && input.canClick();
        }
        boolean matches(FleetInput current) {
            return input == current && generation == input.generation();
        }
    }

    abstract Frame capture(OutputStream png) throws IOException;
    abstract boolean click(Frame frame, int nx, int ny) throws IOException;

    private Frame last;
    private String id;

    final void serve(Socket socket, Runnable cancel) throws IOException {
        socket.setSoTimeout(0); // Indefinite idle. Bound the entire exchange after the first byte.
        DataInputStream in = new DataInputStream(socket.getInputStream());
        DataOutputStream out = new DataOutputStream(socket.getOutputStream());
        ScheduledThreadPoolExecutor timer = new ScheduledThreadPoolExecutor(1);
        timer.setRemoveOnCancelPolicy(true);
        try {
            int first;
            while ((first = in.read()) >= 0) {
                Future<?> deadline = timer.schedule(cancel, 15, TimeUnit.SECONDS);
                try {
                    int length = first << 24 | in.readUnsignedByte() << 16 | in.readUnsignedShort();
                    if (length <= 0 || length > 1024) {
                        reply(out, "{\"error\":\"Invalid request size\"}");
                        return;
                    }
                    byte[] body = new byte[length];
                    in.readFully(body);
                    process(Request.parse(new String(body, StandardCharsets.UTF_8)), out);
                } finally {
                    deadline.cancel(false);
                }
            }
        } finally {
            timer.shutdownNow();
        }
    }

    private void process(Request request, DataOutputStream out) throws IOException {
        if (request == null) {
            reply(out, "{\"error\":\"Invalid viewer request\"}");
        } else if (request.id == null) {
            last = null;
            Png png = new Png();
            Frame frame = capture(png);
            if (frame == null || png.overflow || png.size() == 0) {
                reply(out, "{\"error\":\"Display unavailable\"}");
                return;
            }
            last = frame;
            id = UUID.randomUUID().toString().replace("-", "");
            reply(out, "{\"screenshot_id\":\"" + id + "\",\"width\":" + frame.width +
                    ",\"height\":" + frame.height + ",\"clickable\":" + frame.clickable + "}");
            out.writeInt(png.size());
            png.writeTo(out);
        } else {
            Frame frame = last;
            if (frame == null || !request.id.equals(id)) {
                reply(out, "{\"error\":\"Stale screenshot\"}");
                return;
            }
            last = null;
            if (request.x < 0 || request.x >= frame.width || request.y < 0 || request.y >= frame.height)
                reply(out, "{\"error\":\"Outside screenshot\"}");
            else if (!frame.clickable || !click(frame, axis(request.x, frame.width), axis(request.y, frame.height)))
                reply(out, "{\"error\":\"Pointer unavailable or display changed\"}");
            else reply(out, "{\"ok\":true}");
        }
    }

    private static int axis(int pixel, int extent) {
        return (int)Math.round(65535.0 * pixel / Math.max(1, extent - 1));
    }

    private static void reply(DataOutputStream out, String json) throws IOException {
        byte[] bytes = json.getBytes(StandardCharsets.UTF_8);
        out.writeInt(bytes.length);
        out.write(bytes);
    }

    // Bitmap.compress writes chunks. Never buffer a second copy or grow past the wire limit.
    private static final class Png extends ByteArrayOutputStream {
        boolean overflow;
        Png() { super(65536); }
        @Override public void write(byte[] b, int off, int len) {
            if (len > MAX_PNG - count) overflow = true;
            if (!overflow) super.write(b, off, len);
        }
        @Override public void write(int b) {
            if (count == MAX_PNG) overflow = true;
            if (!overflow) super.write(b);
        }
    }

    // The broker emits only these flat ASCII fields. Do not coerce strings,
    // floats, duplicate names or trailing input into a click.
    private static final class Request {
        private static final String WS = "[ \\r\\n\\t]*";
        private static final Pattern FIELD = Pattern.compile(WS + "([,{])" + WS +
                "\"(op|screenshot_id|x|y)\"" + WS + ":" + WS +
                "(?:\"([a-z0-9]+)\"|(-?(?:0|[1-9][0-9]*)))");
        private static final Pattern END = Pattern.compile(WS + "}" + WS);
        String op, id;
        Integer x, y;

        static Request parse(String body) {
            Matcher field = FIELD.matcher(body);
            Request r = new Request();
            int end = 0;
            while (field.lookingAt()) {
                if (!field.group(1).equals(end == 0 ? "{" : ",")) return null;
                String key = field.group(2), value = field.group(3);
                if (key.equals("op") && r.op == null && value != null) r.op = value;
                else if (key.equals("screenshot_id") && r.id == null && value != null) r.id = value;
                else if (value == null) {
                    int n;
                    try { n = Integer.parseInt(field.group(4)); }
                    catch (NumberFormatException invalid) { return null; }
                    if (key.equals("x") && r.x == null) r.x = n;
                    else if (key.equals("y") && r.y == null) r.y = n;
                    else return null;
                } else return null;
                end = field.end();
                field.region(end, body.length());
            }
            if (!END.matcher(body).region(end, body.length()).matches()) return null;
            if ("screenshot".equals(r.op) && r.id == null && r.x == null && r.y == null) return r;
            if ("click".equals(r.op) && r.id != null && r.x != null && r.y != null) return r;
            return null;
        }
    }
}
