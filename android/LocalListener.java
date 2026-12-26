package dev.daylight.display;

import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.system.ErrnoException;
import android.system.Os;
import android.system.OsConstants;
import java.io.Closeable;
import java.io.IOException;

/** One foreground lifetime. Accepted streams belong to the caller. */
final class LocalListener implements Closeable {
    private final String name;
    private LocalServerSocket server;
    private volatile boolean closed;

    LocalListener(String name) { this.name = name; }

    static boolean permits(int uid) { return uid == 0 || uid == 2000; } // root or adb shell

    LocalSocket accept() throws IOException {
        LocalServerSocket active;
        synchronized (this) {
            if (closed) throw new IOException("Listener closed");
            if (server == null) server = new LocalServerSocket(name);
            active = server;
        }
        synchronized (active) {
            if (closed) throw new IOException("Listener closed");
            return active.accept();
        }
    }

    @Override public synchronized void close() throws IOException {
        if (closed) return;
        closed = true;
        if (server == null) return;
        // close alone leaves the kernel holding this abstract name while
        // another thread is in accept(). Wake it before the next onStart.
        try {
            Os.shutdown(server.getFileDescriptor(), OsConstants.SHUT_RDWR);
        } catch (ErrnoException error) {
            server.close(); // No wakeup guaranteed: don't wait on a blocked accept.
            throw new IOException(error);
        }
        // shutdown wakes accept but doesn't wait for it to release the
        // kernel's reference. Finish that syscall before allowing a rebind.
        synchronized (server) { server.close(); }
    }
}
