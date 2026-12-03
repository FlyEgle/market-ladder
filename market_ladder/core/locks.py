"""Process locks shared by the workbench, archiver, and scheduled jobs."""

import fcntl
from contextlib import ExitStack, contextmanager


@contextmanager
def database_lock(path, purpose, *, blocking=False):
    directory = path.parent / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    settings = purpose == "settings"
    name = "settings.lock" if settings else f"{path.stem}.{purpose}.lock"
    legacy = path.parent / ".settings.lock" if settings else path.with_suffix(f".{purpose}.lock")
    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
    with ExitStack() as stack:
        current = stack.enter_context((directory / name).open("a"))
        fcntl.flock(current, flags)
        # Coordinate with processes started before locks moved, if their lock exists.
        try:
            old = stack.enter_context(legacy.open("r"))
        except FileNotFoundError:
            pass
        else:
            fcntl.flock(old, flags)
        yield
