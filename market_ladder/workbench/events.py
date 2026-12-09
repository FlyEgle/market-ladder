"""Demand-driven loopback event streams. Producers never do socket I/O."""
import logging
import select
import socket
import threading

LOG = logging.getLogger("workbench")


class LiveView(list):
    notify = None


class Channel:
    def __init__(self, name, read, interval):
        self.name, self.read, self.interval = name, read, interval
        self.condition = threading.Condition()
        self.clients = set()
        self.thread = None
        self.stopped = False
        self.pending = self.version = self.checked = 0
        self.frame = self.key = None

    def wake(self):
        with self.condition:
            if self.clients:
                self.pending += 1
                self.condition.notify_all()

    def subscribe(self, client):
        with self.condition:
            if self.stopped or len(self.clients) >= 16:
                return False
            self.clients.add(client)
            self.pending += 1
            if self.thread is None:
                self.thread = threading.Thread(target=self.watch, name="sse-"+self.name, daemon=True)
                self.thread.start()
            self.condition.notify_all()
            return self.pending

    def release(self, client):
        with self.condition:
            self.clients.discard(client)
            if not self.clients:
                self.key = self.frame = None
            self.condition.notify_all()

    def watch(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.clients or self.stopped)
                if self.stopped:
                    return
                observed, key, clients = self.pending, self.key, tuple(self.clients)
            # EventSource.close() sends FIN even on a quiet market. Retire the
            # socket before probing SQLite rather than waiting for a heartbeat.
            try:
                readable, _, _ = select.select(clients, [], [], 0)
                for client in readable:
                    if not client.recv(1, socket.MSG_PEEK):
                        self.release(client)
            except (OSError, ValueError):
                pass
            with self.condition:
                if not self.clients or self.stopped:
                    continue
            try:
                new_key, body = self.read(key)
                with self.condition:
                    self.checked = observed
                    if body is not None and self.clients and not self.stopped:
                        self.key = new_key
                        self.frame = b"data: " + body + b"\n\n"
                        self.version += 1
                    self.condition.notify_all()
            except Exception:
                LOG.exception("SSE %s snapshot unavailable", self.name)
                # End the stream so clients fall back to the ordinary GET path.
                with self.condition:
                    self.checked = observed
                    self.frame = b""
                    self.key = None
                    self.version += 1
                    self.condition.notify_all()
            with self.condition:
                self.condition.wait_for(lambda: self.pending != observed or not self.clients or self.stopped,
                                        timeout=self.interval)

    def stream(self, handler):
        client = handler.connection
        ticket = self.subscribe(client)
        if not ticket:
            return handler.out({"error":"实时连接已满或服务正在退出"}, status=503)
        try:
            client.settimeout(2)
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-cache")
            handler.send_header("X-Accel-Buffering", "no")
            handler.end_headers()
            seen = -1
            while True:
                with self.condition:
                    changed = self.condition.wait_for(
                        lambda: self.stopped or client not in self.clients or
                        (self.checked >= ticket and self.frame is not None and self.version != seen), 15)
                    if self.stopped or client not in self.clients:
                        break
                    frame = self.frame if changed else b": keepalive\n\n"
                    seen = self.version
                if not frame:
                    break
                handler.wfile.write(frame)
                handler.wfile.flush()
        except OSError:
            pass
        finally:
            self.release(client)

    def close(self):
        with self.condition:
            self.stopped = True
            clients = tuple(self.clients)
            self.condition.notify_all()
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    def join(self):
        if self.thread:
            self.thread.join(timeout=1)


class StopEvent(threading.Event):
    def __init__(self, channels):
        super().__init__()
        self.channels = channels

    def set(self):
        super().set()
        for channel in self.channels.values():
            channel.close()
        for channel in self.channels.values():
            channel.join()
