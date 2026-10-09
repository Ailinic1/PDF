"""One Emberleaf per desktop session.

Opening a PDF while Emberleaf is already running should add a tab to the window you
have, not start a second copy: two copies mean two entries on the panel, and since each
new copy also restores the last session, the second window would show the first one's
documents all over again.

The first copy to start becomes the *primary*. It holds an exclusive lock and listens
on a Unix socket in the user's runtime directory. Every later launch connects, hands
over its files - as absolute paths, since it may have a different working directory -
and exits. That check runs before Qt is imported, so passing a file along costs almost
nothing.

Protocol: one JSON object per connection, terminated by a newline::

    {"files": ["/abs/a.pdf", ...], "startup_id": "<DESKTOP_STARTUP_ID or empty>"}
"""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import socket
import tempfile
import time
from pathlib import Path

from . import APP_ID

log = logging.getLogger(__name__)

#: How long a launch keeps trying to reach a primary that is still starting up.
HANDOFF_WAIT_S = 10.0
RETRY_S = 0.05
CONNECT_TIMEOUT_S = 2.0


def runtime_dir() -> Path:
    """Where the socket and lock live: ``$XDG_RUNTIME_DIR``, else a private temp dir."""
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base and os.path.isdir(base):
        path = Path(base) / APP_ID
    else:
        path = Path(tempfile.gettempdir()) / f"{APP_ID}-{os.getuid()}"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def socket_path() -> Path:
    return runtime_dir() / "instance.sock"


def encode(files: list[str], startup_id: str = "") -> bytes:
    return (json.dumps({"files": files, "startup_id": startup_id}) + "\n").encode()


def decode(data: bytes) -> tuple[list[str], str]:
    """``(files, startup_id)`` from one message; garbage yields nothing to open."""
    try:
        message = json.loads(data.decode("utf-8", "replace").strip() or "{}")
    except ValueError:
        return [], ""
    if not isinstance(message, dict):
        return [], ""
    files = [str(item) for item in message.get("files", []) if isinstance(item, str)]
    return files, str(message.get("startup_id") or "")


def send(files: list[str], startup_id: str = "", path: Path | None = None) -> bool:
    """Hand ``files`` to a running primary. ``False`` if nobody is listening."""
    target = str(path or socket_path())
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(CONNECT_TIMEOUT_S)
    try:
        client.connect(target)
        client.sendall(encode(files, startup_id))
        client.shutdown(socket.SHUT_WR)
        # Wait for the primary to close its end, so the message is known to have
        # been read before this process goes away.
        client.recv(1)
        return True
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ECONNREFUSED):
            log.debug("could not reach the running Emberleaf: %s", exc)
        return False
    finally:
        client.close()


class InstanceLock:
    """The primary's claim: an exclusive ``flock`` plus the listening socket.

    The kernel drops the lock when the process dies, however it dies, so a crashed
    primary never leaves the next launch waiting on it.
    """

    def __init__(self, directory: Path | None = None):
        self.directory = directory or runtime_dir()
        self.socket_path = self.directory / "instance.sock"
        self._lock_fd: int | None = None
        self.server: socket.socket | None = None

    def try_acquire(self) -> bool:
        fd = os.open(self.directory / "instance.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._lock_fd = fd
        # Whatever socket file is lying around belongs to a primary that is gone.
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.socket_path))
        server.listen(16)
        self.server = server
        return True

    def take_socket(self) -> int:
        """Hand the listening descriptor over to Qt, which owns it from then on."""
        assert self.server is not None
        fd = self.server.detach()
        self.server = None
        return fd

    def release(self) -> None:
        if self.server is not None:
            self.server.close()
            self.server = None
        if self._lock_fd is not None:
            try:
                self.socket_path.unlink()
            except FileNotFoundError:
                pass
            os.close(self._lock_fd)
            self._lock_fd = None


def claim_or_forward(
    files: list[str], startup_id: str = "", directory: Path | None = None
) -> InstanceLock | None:
    """Become the primary, or pass ``files`` to the one already running.

    Returns the held :class:`InstanceLock` when this process should carry on and open
    a window, or ``None`` when the files were handed over and it should exit. If the
    primary can neither be reached nor replaced - it is wedged - this process runs
    on its own rather than leave the user with nothing.
    """
    lock = InstanceLock(directory)
    deadline = time.monotonic() + HANDOFF_WAIT_S
    while True:
        if send(files, startup_id, lock.socket_path):
            return None
        if lock.try_acquire():
            return lock
        # Someone holds the lock but is not answering yet: most likely a primary a
        # moment into starting up, e.g. when several files are opened at once.
        if time.monotonic() > deadline:
            log.warning("another Emberleaf holds the lock but does not answer")
            return InstanceLock(directory)
        time.sleep(RETRY_S)
