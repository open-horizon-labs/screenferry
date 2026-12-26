package dev.daylight.display;

import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.net.LocalSocketAddress;
import android.os.Process;
import java.io.IOException;
import java.util.UUID;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;

/** Device-only: dex with LocalListener and run as shell via app_process, without an APK. */
public final class AndroidListenerHarness {
    private static void expectFailure(FutureTask<LocalSocket> accept) throws Exception {
        try (LocalSocket unexpected = accept.get(1, TimeUnit.SECONDS)) {
            throw new AssertionError("Unexpected connection");
        } catch (ExecutionException failure) {
            if (!(failure.getCause() instanceof IOException)) throw failure;
        }
    }

    private static FutureTask<LocalSocket> blocked(LocalListener listener) throws Exception {
        FutureTask<LocalSocket> accept = new FutureTask<>(listener::accept);
        Thread worker = new Thread(accept);
        worker.setDaemon(true);
        worker.start();
        // The close-only bug needs a thread inside the kernel, not just a started worker.
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(1);
        while (System.nanoTime() < deadline) {
            if (accept.isDone()) {
                accept.get();
                throw new AssertionError("Unsolicited connection");
            }
            for (StackTraceElement frame : worker.getStackTrace()) {
                if (frame.isNativeMethod() && frame.getMethodName().startsWith("accept")) return accept;
            }
            Thread.yield();
        }
        throw new AssertionError("Did not reach native accept");
    }

    private static void exchange(LocalSocket client, LocalSocket peer, int marker) throws Exception {
        client.getOutputStream().write(marker);
        if (peer.getInputStream().read() != marker) throw new AssertionError("Wrong request");
        peer.getOutputStream().write(marker + 1);
        if (client.getInputStream().read() != marker + 1) throw new AssertionError("Wrong response");
    }

    public static void main(String[] args) throws Exception {
        String name = "sf-test-" + UUID.randomUUID();
        if (!LocalListener.permits(0) || !LocalListener.permits(2000)
                || LocalListener.permits(1000) || LocalListener.permits(10001))
            throw new AssertionError("Local UID policy");
        LocalListener early = new LocalListener(name);
        early.close();
        FutureTask<LocalSocket> late = new FutureTask<>(early::accept);
        late.run();
        expectFailure(late);
        try (LocalListener other = new LocalListener(name + "-other")) {
            FutureTask<LocalSocket> pending = blocked(other);
            for (int i = 0; i < 100; i++) {
                LocalListener current = new LocalListener(name);
                FutureTask<LocalSocket> idle = blocked(current);
                current.close();
                // No join, delay or retry between close and the next foreground bind.
                try (LocalServerSocket replacement = new LocalServerSocket(name)) {
                    current.close();
                    expectFailure(idle);
                }
            }
            try (LocalListener owner = new LocalListener(name);
                 LocalListener conflict = new LocalListener(name);
                 LocalSocket client = new LocalSocket(); LocalSocket independent = new LocalSocket()) {
                FutureTask<LocalSocket> ready = blocked(owner);
                FutureTask<LocalSocket> rejected = new FutureTask<>(conflict::accept);
                rejected.run();
                expectFailure(rejected);
                client.connect(new LocalSocketAddress(name));
                independent.connect(new LocalSocketAddress(name + "-other"));
                try (LocalSocket peer = ready.get(1, TimeUnit.SECONDS);
                     LocalSocket second = pending.get(1, TimeUnit.SECONDS)) {
                    if (peer.getPeerCredentials().getUid() != Process.myUid())
                        throw new AssertionError("Wrong peer credentials");
                    exchange(client, peer, 1);
                    FutureTask<LocalSocket> next = blocked(owner);
                    owner.close();
                    try (LocalServerSocket replacement = new LocalServerSocket(name)) {
                        expectFailure(next);
                        exchange(client, peer, 2);
                        exchange(independent, second, 3);
                        other.close();
                        exchange(independent, second, 4);
                    }
                }
            }
        }
        System.out.println("PASS API " + android.os.Build.VERSION.SDK_INT + " uid " + Process.myUid()
                + ": UID policy, early close, 100 immediate rebinds, conflicting bind, retained peers and independent listener");
    }
}
