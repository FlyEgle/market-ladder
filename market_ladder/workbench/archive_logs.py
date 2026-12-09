"""Rotating local diagnostics for the workbench and its archive subprocesses."""
import logging
import os
import selectors
import subprocess
import time
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler

from market_ladder.workbench.operations import public_text


@contextmanager
def file_log(path, *, root=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=4, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger = logging.getLogger() if root else logging.Logger("archive", logging.INFO)
    logger.addHandler(handler)
    try:
        yield logger
    finally:
        logger.removeHandler(handler)
        handler.close()


def run_logged(command, cwd, log, timeout):
    """Drain both pipes while the child runs. Keep the last stderr line for /refresh-status."""
    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child, \
            selectors.DefaultSelector() as pipes:
        pipes.register(child.stdout, selectors.EVENT_READ, "stdout")
        pipes.register(child.stderr, selectors.EVENT_READ, "stderr")
        pending = {"stdout": b"", "stderr": b""}
        tail = {}
        deadline = time.monotonic() + timeout
        expired = False

        def write(name, line):
            text = public_text(line.decode("utf-8", errors="replace"), (), 12000)
            if text:
                log.info("[%s] %s", name, text)
                tail[name] = text

        while pipes.get_map() or child.poll() is None:
            if not expired and time.monotonic() >= deadline and child.poll() is None:
                child.kill()
                expired = True
            exited = child.poll() is not None
            readable = pipes.select(0 if exited else 0.1)
            # A detached maintenance child may inherit the pipes. Drain everything
            # already written by refresh, without waiting for that child's EOF.
            if exited and not readable:
                break
            for key, _ in readable:
                data = os.read(key.fd, 65536)
                name = key.data
                if not data:
                    pipes.unregister(key.fileobj)
                    continue
                lines = (pending[name] + data).split(b"\n")
                pending[name] = lines.pop()
                for line in lines:
                    write(name, line)
                if len(pending[name]) > 65536:
                    write(name, pending[name])
                    pending[name] = b""
        for name, line in pending.items():
            write(name, line)
        reason = tail.get("stderr") or tail.get("stdout") or ""
        if expired:
            raise subprocess.TimeoutExpired(command, timeout, stderr=reason)
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, command, stderr=reason)
