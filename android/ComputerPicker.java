package dev.daylight.display;

import android.net.LocalSocket;
import android.net.nsd.NsdManager;
import android.net.nsd.NsdServiceInfo;
import android.widget.Button;
import android.widget.LinearLayout;
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.io.PrintWriter;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.Map;

final class ComputerPicker {
    final Viewer viewer;
    final LinearLayout list;
    final NsdManager nsd;
    final Map<String, Link> connected = new LinkedHashMap<>();
    final Map<String, NsdServiceInfo> nearby = new LinkedHashMap<>();
    volatile boolean closed;
    final LocalListener server = new LocalListener("screenferry.discovery");
    boolean resolving;
    ComputerPicker(Viewer viewer, LinearLayout list) {
        this.viewer = viewer;
        this.list = list;
        nsd = viewer.getSystemService(NsdManager.class);
    }
    void ui(Runnable change) {
        viewer.runOnUiThread(() -> { if (!closed) change.run(); });
    }
    final NsdManager.DiscoveryListener browse = new NsdManager.DiscoveryListener() {
        public void onDiscoveryStarted(String t) {}
        public void onDiscoveryStopped(String t) {}
        public void onStartDiscoveryFailed(String t, int e) {}
        public void onStopDiscoveryFailed(String t, int e) {}
        public void onServiceFound(NsdServiceInfo info) {
            ui(() -> { nearby.put(info.getServiceName(), info); render(); });
        }
        public void onServiceLost(NsdServiceInfo info) {
            ui(() -> { nearby.remove(info.getServiceName()); render(); });
        }
    };
    void start() {
        nsd.discoverServices("_screenferry._tcp", NsdManager.PROTOCOL_DNS_SD, browse);
        new Thread(() -> {
            try (LocalListener listener = server) {
                while (!closed) {
                    LocalSocket socket = listener.accept();
                    boolean handedOff = false;
                    try {
                        if (!closed && LocalListener.permits(socket.getPeerCredentials().getUid())) {
                            new Link(socket).start();
                            handedOff = true;
                        }
                    } finally {
                        if (!handedOff) socket.close();
                    }
                }
            } catch (IOException e) { if (!closed) android.util.Log.w("Screenferry","Discovery socket",e); }
        }, "computer-discovery").start();
    }
    Button button(String label, Runnable action) {
        Button b = new Button(viewer);
        b.setText(label);
        b.setAllCaps(false);
        b.setOnClickListener(v -> action.run());
        list.addView(b);
        return b;
    }
    void render() {
        list.removeAllViews();
        if (viewer.apps != null || viewer.fleet != null) return;
        for (Link link : connected.values()) {
            if (viewer.streaming && !link.active) continue;
            if (link.pending) {
                button("Cancel request", () -> {
                    link.cancelled = true;
                    viewer.showStatus("Request cancelled", "Select the computer again to send another request.");
                    new Thread(() -> {
                        try { link.socket.shutdownOutput(); } catch (IOException ignored) {}
                        try { link.socket.close(); } catch (IOException ignored) {}
                    }, "cancel-request").start();
                });
                continue;
            }
            String label = link.name + " · " + link.route;
            if (link.apps && !link.active) {
                button("Send apps · " + label, () -> link.request("APPS", "Requesting app access"));
                button("Extend desktop · " + label, () -> link.request("START", "Requesting a workspace"));
            } else if (link.active) {
                button("Disconnect " + label, () -> link.request("STOP", "Requesting disconnect"));
            } else {
                button(label, () -> link.request("START", "Requesting a workspace"));
            }
        }
        if (viewer.streaming) return;
        if (connected.isEmpty() && nearby.isEmpty()) {
            android.widget.TextView waiting = new android.widget.TextView(viewer);
            waiting.setText("Looking for computers…");
            waiting.setTextColor(android.graphics.Color.DKGRAY);
            waiting.setGravity(android.view.Gravity.CENTER);
            list.addView(waiting);
        }
        for (NsdServiceInfo info : nearby.values()) {
            boolean ready = false;
            for (Link link : connected.values())
                if (link.name.equals(info.getServiceName()) && link.route.equals("Wi-Fi")) ready = true;
            if (!ready) button(info.getServiceName() + " · Pair over Wi-Fi", () -> invite(info));
        }
    }
    void invite(NsdServiceInfo info) {
        if (resolving) return;
        resolving = true;
        viewer.showStatus("Pair with " + info.getServiceName(), "Finding the computer…");
        nsd.resolveService(info, new NsdManager.ResolveListener() {
            public void onResolveFailed(NsdServiceInfo service, int error) {
                ui(() -> { resolving = false; viewer.showStatus("Computer unavailable", "Select the computer again when it is on this Wi-Fi."); });
            }
            public void onServiceResolved(NsdServiceInfo service) {
                new Thread(() -> {
                    try (Socket s = new Socket()) {
                        s.connect(new InetSocketAddress(service.getHost(), service.getPort()), 3000);
                        s.setSoTimeout(3000);
                        PrintWriter out = new PrintWriter(s.getOutputStream(), true);
                        out.println("SF1 PAIR");
                        byte[] expected = "OPEN PAIRING\n".getBytes("US-ASCII");
                        byte[] reply = new byte[expected.length];
                        new java.io.DataInputStream(s.getInputStream()).readFully(reply);
                        if (!java.util.Arrays.equals(expected, reply)) throw new IOException();
                        ui(() -> viewer.wirelessSettings());
                    } catch (IOException e) {
                        ui(() -> viewer.wirelessSettings());
                    } finally { ui(() -> resolving = false); }
                }, "wifi-invitation").start();
            }
        });
    }
    final class Link extends Thread {
        final LocalSocket socket;
        String name, route, key;
        String request;
        boolean active, apps, pending, cancelled;
        Link(LocalSocket socket) { this.socket = socket; }
        void request(String command, String title) {
            if (pending || connected.get(key) != this) return;
            pending = true;
            render();
            viewer.showStatus(title, "Approve the request on " + name + ".");
            synchronized (this) { request = command; notifyAll(); }
        }
        public void run() {
            try (LocalSocket connection = socket) {
                socket.setSoTimeout(8000);
                BufferedReader in = new BufferedReader(new InputStreamReader(socket.getInputStream(), "UTF-8"));
                PrintWriter out = new PrintWriter(new OutputStreamWriter(socket.getOutputStream(), "UTF-8"), true);
                String hello = in.readLine();
                if (hello == null) return;
                String[] fields = hello.split("\\t");
                if (fields.length != 3 || !fields[0].equals("SF1")) return;
                name = fields[1]; route = fields[2]; key = name + "\t" + route;
                // PING negotiates Send apps without changing the legacy SF1 greeting.
                request = "PING";
                while (!closed) {
                    String command;
                    synchronized (this) {
                        if (request == null) wait(4000);
                        command = request == null ? "PING" : request;
                        request = null;
                    }
                    if (closed) break;
                    boolean start = !command.equals("PING");
                    socket.setSoTimeout(start ? 70000 : 8000);
                    out.println(command);
                    String reply = in.readLine();
                    if (reply == null) break;
                    if (start) ui(() -> { pending = false; render(); });
                    if (!start) {
                        boolean sharing = reply.equals("ACTIVE");
                        boolean supportsApps = reply.equals("OK APPS");
                        ui(() -> {
                            if (connected.put(key, this) != this || active != sharing || apps != supportsApps) {
                                active = sharing;
                                apps = supportsApps;
                                render();
                            }
                        });
                    }
                    if (start && !reply.equals("STARTING") && !reply.equals("STOPPED")) {
                        String msg = reply.equals("ACTIVE") ? "This tablet already has a session." :
                                reply.equals("DECLINED") ? "The computer declined or the request expired." : "The computer could not start sharing.";
                        ui(() -> viewer.showStatus(name, msg));
                    }
                }
            } catch (IOException | InterruptedException ignored) {
            } finally {
                ui(() -> {
                    if (connected.get(key) == this) {
                        connected.remove(key);
                        if (pending && !cancelled) viewer.showStatus("Computer disconnected", "Select it again when it reappears.");
                        render();
                    }
                });
            }
        }
    }
    void close() {
        closed = true;
        try { nsd.stopServiceDiscovery(browse); } catch (IllegalArgumentException ignored) {}
        try { server.close(); } catch (IOException e) { android.util.Log.w("Screenferry", "Close discovery listener", e); }
        for (Link link : new ArrayList<>(connected.values()))
            try { link.socket.close(); } catch (IOException ignored) {}
    }
}
