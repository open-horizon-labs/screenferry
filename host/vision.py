"""Vision Pro side channels. Clipboard data stays out of argv, logs and state files."""
import contextlib
import os
import queue
import socket
import struct
import subprocess
import threading
from pathlib import Path

LIMIT = 65535
SEND, REQUEST, WATCH, UNWATCH, CHANGED = range(1, 6)
RECEIVED, UPDATE, SENT, ERROR, WATCH_FAILED = range(1, 6)


def read_text():
    # Cap even an uncooperative clipboard owner before buffering the result.
    with subprocess.Popen(['timeout', '1.5', 'wl-paste', '-n', '-t', 'text'],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        text = proc.stdout.read(LIMIT + 1)
        if len(text) > LIMIT:
            proc.stdout.close()
            raise ValueError('Text exceeds 65,535 bytes')
        if proc.wait() or not text:
            raise ValueError('No text on the Linux clipboard')
        text.decode('utf-8')
        return text


def write_text(text):
    text.decode('utf-8')
    subprocess.run(['wl-copy', '--type', 'text/plain;charset=utf-8'], input=text,
                   stderr=subprocess.DEVNULL, check=True, timeout=2)


class Vision:
    def __init__(self, key, broker=None):
        self.broker = broker
        self.address = str(Path(os.environ['XDG_RUNTIME_DIR']) / 'screenferry-input.sock')
        self.key = key.encode('ascii')
        self.pointer_socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.pointer_socket.setblocking(False)
        self.out = queue.Queue(maxsize=8)
        self.watch = None
        self.last = None
        self.lock = threading.Lock()
        self.closed = False

    def feedback(self, record):
        if self.broker is not None:
            with contextlib.suppress(OSError):
                self.broker.sendall(record)

    def pointer(self, action):
        if 0 <= action <= 5:
            with contextlib.suppress(OSError):
                self.pointer_socket.sendto(self.key + bytes([action]), self.address)

    def close(self):
        self.pointer(5)
        self.pointer_socket.close()
        with self.lock:
            self.closed = True
            self.stop_watch()

    def reply(self, kind, text=b''):
        with contextlib.suppress(queue.Full):
            self.out.put_nowait(struct.pack('>IQB', len(text)+1, 2, kind) + text)

    def take(self):
        try:
            return self.out.get_nowait()
        except queue.Empty:
            return None

    def stop_watch(self):
        if self.watch:
            self.watch.terminate()
            self.watch = None
        self.last = None

    def changes(self, proc):
        # The helper signals changes, not contents. Ignore stale watchers after reconnect.
        with proc:
            while proc.stdout.read(1):
                with self.lock:
                    if self.watch is not proc:
                        return
                    try:
                        text = read_text()
                    except (ValueError, OSError):
                        continue
                    if text != self.last:
                        self.last = text
                        self.reply(UPDATE, text)
        with self.lock:
            if self.watch is proc:
                self.watch = None
                self.last = None
                self.reply(WATCH_FAILED, b'Clipboard monitoring unavailable')

    def clipboard(self, op, text):
        with self.lock:
            if self.closed:
                return
            try:
                if op in (SEND, CHANGED):
                    if op == CHANGED and (not self.watch or self.last == text):
                        return
                    if not 0 < len(text) <= LIMIT:
                        raise ValueError('Invalid clipboard length')
                    write_text(text)
                    if self.watch:
                        self.last = text
                    if op == SEND:
                        self.reply(SENT)
                elif op == REQUEST:
                    self.reply(RECEIVED, read_text())
                elif op == WATCH and not self.watch:
                    # Do not export the contents present when sync was enabled.
                    with contextlib.suppress(ValueError):
                        self.last = read_text()
                    self.watch = subprocess.Popen(
                        ['wl-paste', '-n', '-t', 'text', '--watch', 'sh', '-c',
                         'if [ "${CLIPBOARD_STATE:-data}" = data ]; then printf x; fi'],
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                    threading.Thread(target=self.changes, args=(self.watch,), daemon=True).start()
                elif op == UNWATCH:
                    self.stop_watch()
            except UnicodeError:
                self.reply(ERROR, b'Clipboard text must be UTF-8')
            except ValueError as exc:
                self.reply(ERROR, str(exc).encode())
            except (OSError, subprocess.SubprocessError):
                self.reply(WATCH_FAILED if op == WATCH else ERROR, b'Check wl-clipboard on Linux')
