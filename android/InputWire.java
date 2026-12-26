package dev.daylight.display;

import java.io.*;
import java.net.*;
import java.util.*;
import java.util.concurrent.TimeUnit;
import java.util.function.LongSupplier;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import javax.net.ssl.SSLSocketFactory;

// One discovery and one foreground lease. The service, not this client, arms
// the chosen role and releases its held keys/buttons when the stream closes.
final class InputWire implements AutoCloseable {
    private static final Pattern ROW = Pattern.compile("SCREEN ([0-9a-f]{16}) ([0-9a-f]{32}) ([-01])");
    private static final byte[] HEARTBEAT = {-1, 0, 0, 0, 0, 0, 0};
    private static final long SECOND = TimeUnit.SECONDS.toNanos(1);
    private static final int BACKLOG = 32;

    static final class Screen {
        final String device, session;
        final int head;

        private Screen(Matcher row) {
            device = row.group(1);
            session = row.group(2);
            head = row.group(3).equals("-") ? -1 : Integer.parseInt(row.group(3));
        }
    }

    private final Tailnet route;
    private final boolean keyboard;
    private final LongSupplier elapsedNanos;
    private InetSocketAddress address;
    private SSLSocketFactory tls;
    private List<Screen> choices;
    private final ArrayDeque<byte[]> records = new ArrayDeque<>(BACKLOG);
    private boolean active, closed;
    private int outstanding;
    private long nextBeat, deadline;

    InputWire(Tailnet route, boolean keyboard, LongSupplier elapsedNanos) {
        if (route.input != 0) throw new IllegalArgumentException("Use a separate route without display input.");
        this.route = route;
        this.keyboard = keyboard;
        this.elapsedNanos = elapsedNanos;
    }

    List<Screen> screens() throws IOException {
        return screens(route.resolve(), (SSLSocketFactory)SSLSocketFactory.getDefault());
    }

    List<Screen> screens(InetSocketAddress endpoint, SSLSocketFactory factory) throws IOException {
        synchronized (this) {
            if (closed || address != null) throw new ProtocolException("Start a new screen search.");
            address = endpoint;
            tls = factory;
        }
        List<Screen> found = new ArrayList<>();
        Set<String> devices = new HashSet<>(), sessions = new HashSet<>();
        Set<Integer> heads = new HashSet<>();
        try (Socket query = route.channel(address, tls, "SCREENS1", keyboard ? "" : "mouse")) {
            while (true) {
                String line = Tailnet.reply(query);
                if (line.equals("END")) break;
                Matcher row = ROW.matcher(line);
                if (found.size() >= 1024 || !row.matches()) throw new ProtocolException("Invalid screen list.");
                Screen screen = new Screen(row);
                if (!devices.add(screen.device) || !sessions.add(screen.session) ||
                        (screen.head == -1) != route.target.equals("linux") ||
                        (screen.head != -1 && !heads.add(screen.head)))
                    throw new ProtocolException("Invalid screen destination.");
                found.add(screen);
            }
        } catch (IOException failure) {
            close();
            throw failure;
        }
        synchronized (this) {
            if (closed) throw new SocketException("Cancelled");
            choices = Collections.unmodifiableList(found);
            return choices;
        }
    }

    void run(Screen choice, Runnable connected) throws IOException {
        synchronized (this) {
            if (closed || choices == null || !choices.contains(choice))
                throw new ProtocolException("Select a screen from this search.");
            choices = null;
        }
        try {
            // The attachment identifies this exact output (including the VM head), not just its device.
            String args = (keyboard ? "" : "mouse ") + choice.device + " " + choice.session;
            Socket socket = route.channel(address, tls, keyboard ? "KEYBOARD1" : "POINTER1", args);
            if (!Tailnet.reply(socket).equals("OK " + route.target))
                throw new ProtocolException("Input was not granted for this workspace.");
            socket.setSoTimeout(3000);
            InputStream in = socket.getInputStream();
            OutputStream out = socket.getOutputStream();
            synchronized (this) {
                if (closed) throw new SocketException("Cancelled");
                active = true;
                nextBeat = elapsedNanos.getAsLong();
                deadline = nextBeat + 3 * SECOND;
            }
            new Thread(() -> write(out), "Screenferry input").start();
            connected.run();
            while (true) {
                int ack = in.read();
                if (ack == -1) throw new EOFException("Input disconnected.");
                synchronized (this) {
                    long now = elapsedNanos.getAsLong();
                    if (ack != 6 || outstanding == 0 || now - deadline >= 0)
                        throw new ProtocolException("Invalid or late input acknowledgement.");
                    outstanding--;
                    deadline = now + 3 * SECOND;
                }
            }
        } finally {
            close();
        }
    }

    // Never hold the queue lock over socket I/O. Even continuous motion must
    // leave room for heartbeats, and a stalled reader must stop the writer.
    private synchronized byte[] next() throws InterruptedException {
        while (!closed) {
            long now = elapsedNanos.getAsLong();
            if (now - deadline >= 0) break;
            if (now - nextBeat >= 0) {
                nextBeat = now + SECOND;
                outstanding++;
                return HEARTBEAT;
            }
            if (!records.isEmpty()) return records.removeFirst();
            TimeUnit.NANOSECONDS.timedWait(this, Math.min(nextBeat, deadline) - now);
        }
        return null;
    }

    private void write(OutputStream out) {
        try {
            byte[] record;
            while ((record = next()) != null) out.write(record);
        } catch (IOException disconnected) {
            // Closing the transport unblocks the reader in run().
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        } finally {
            close();
        }
    }

    synchronized boolean send(byte[] record) {
        if (!active || !accepts(record)) return false;
        if (records.size() == BACKLOG || elapsedNanos.getAsLong() - deadline >= 0) {
            close(); // Dropping just a release could leave a held key or drag.
            return false;
        }
        records.addLast(record.clone());
        notifyAll();
        return true;
    }

    private boolean accepts(byte[] record) {
        if (record == null || record.length != 7) return false;
        int action = record[0], value = (record[5] << 8) | (record[6] & 255);
        boolean origin = (record[1] | record[2] | record[3] | record[4]) == 0;
        if (keyboard) {
            return (action == 17 || action == 18) && origin &&
                    ((value >= 4 && value <= 101) || value == 103 || (value >= 224 && value <= 231));
        }
        if (action == 4) return origin && value == 0;
        if (action == 3 || action == 10) return value != 0 && Math.abs(value) <= 16;
        return (action == 0 || action == 1 || action == 2 || action == 8 || action == 9) && value == 0;
    }

    @Override public synchronized void close() {
        if (closed) return;
        closed = true;
        active = false;
        records.clear();
        notifyAll();
        route.cancel();
    }
}
