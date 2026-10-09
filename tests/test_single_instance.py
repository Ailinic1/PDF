"""One Emberleaf at a time: later launches hand their files to the running window.

The first half drives the real entry point in subprocesses, the way the desktop does:
a primary starts, a second launch passes its file over and exits, three launches at
once all land in the same window, and after the primary is killed outright - leaving
its socket file behind - the next launch takes over cleanly. The second half checks,
in-process, that a handed-over file becomes a tab in front and that junk on the
socket is shrugged off.
"""
from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf import instance  # noqa: E402
from emberleaf.db import StateStore  # noqa: E402
from emberleaf.listener import InstanceListener  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.x11 import startup_message, startup_time  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def launch(env: dict, *files: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "emberleaf", *map(str, files)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def session(config: Path) -> list[str]:
    db = config / "emberleaf" / "state.db"
    if not db.exists():
        return []
    store = StateStore(db)
    try:
        return [line for line in (store.get_setting("session", "") or "").splitlines() if line]
    finally:
        store.close()


def wait_for(predicate, seconds: float = 20.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def check_processes(workdir: Path, docs: list[Path]) -> None:
    runtime = workdir / "run"
    config = workdir / "config"
    runtime.mkdir(mode=0o700)
    env = dict(os.environ)
    env.update(
        QT_QPA_PLATFORM="offscreen",
        XDG_RUNTIME_DIR=str(runtime),
        XDG_CONFIG_HOME=str(config),
        PYTHONPATH=str(ROOT / "src"),
    )
    env.pop("DESKTOP_STARTUP_ID", None)
    env.pop("DISPLAY", None)
    sock = runtime / "emberleaf" / "instance.sock"

    primary = launch(env, docs[0])
    try:
        assert wait_for(lambda: str(docs[0]) in session(config)), "primary never opened"
        assert sock.exists(), "the primary should be listening"

        # --- a second launch hands over its file and leaves ------------------
        second = launch(env, docs[1])
        assert second.wait(timeout=20) == 0, second.stderr.read().decode()
        assert wait_for(lambda: str(docs[1]) in session(config)), (
            "the running window should have opened the second file"
        )
        assert primary.poll() is None, "the primary must still be running"

        # --- several at once, as when a handful of files are opened together --
        burst = [launch(env, doc) for doc in docs[2:5]]
        for proc in burst:
            assert proc.wait(timeout=30) == 0, proc.stderr.read().decode()
        assert wait_for(lambda: set(map(str, docs[:5])) <= set(session(config))), session(
            config
        )
        assert len(session(config)) == 5, "one tab per file, no duplicates"

        # A relative path means the launcher's directory, not the primary's.
        relative = subprocess.Popen(
            [sys.executable, "-m", "emberleaf", docs[5].name],
            cwd=docs[5].parent,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        assert relative.wait(timeout=20) == 0
        assert wait_for(lambda: str(docs[5]) in session(config)), session(config)

        # Opening the same file again just brings its tab forward.
        again = launch(env, docs[0])
        assert again.wait(timeout=20) == 0
        time.sleep(0.5)
        assert len(session(config)) == 6, session(config)
    finally:
        primary.send_signal(signal.SIGKILL)
        primary.wait(timeout=10)

    # --- a primary that died hard leaves a stale socket; the next one copes ----
    assert sock.exists(), "a killed primary cannot clean up its socket"
    successor = launch(env, docs[6])
    try:
        assert wait_for(lambda: str(docs[6]) in session(config)), "successor never opened"
        assert successor.poll() is None, "the next launch should become the primary"
        follower = launch(env, docs[7])
        assert follower.wait(timeout=20) == 0
        assert wait_for(lambda: str(docs[7]) in session(config))
    finally:
        successor.send_signal(signal.SIGTERM)
        successor.wait(timeout=10)


def check_in_process(workdir: Path, docs: list[Path]) -> None:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    store = StateStore(workdir / "inproc.db")
    win = MainWindow(store)
    win.resize(1000, 700)
    win.show()
    spin(100)

    directory = workdir / "inproc-run"
    directory.mkdir(mode=0o700)
    lock = instance.claim_or_forward([], directory=directory)
    assert lock is not None and lock.server is not None, "first claim should win"
    listener = InstanceListener(lock.take_socket(), app)
    assert listener.listening
    listener.filesReceived.connect(win.receive_launch)

    # A second claim in the same session must not win while the first holds.
    assert not instance.InstanceLock(directory).try_acquire()

    def send_later(files, startup_id=""):
        result = {}
        thread = threading.Thread(
            target=lambda: result.setdefault(
                "ok", instance.send(files, startup_id, lock.socket_path)
            )
        )
        thread.start()
        for _ in range(100):
            spin(20)
            if not thread.is_alive():
                break
        thread.join(timeout=1)
        return result.get("ok")

    assert send_later([str(docs[0]), str(docs[1])], "test_TIME123") is True
    spin(300)
    assert win.tabs.count() == 2, win.tabs.count()
    assert win.tab.path == docs[0].resolve(), "the first file handed over is in front"

    # Junk on the socket opens nothing and breaks nothing.
    raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    raw.connect(str(lock.socket_path))
    raw.sendall(b"this is not json\n")
    raw.close()
    spin(200)
    assert win.tabs.count() == 2
    assert send_later([str(docs[2])]) is True
    spin(300)
    assert win.tabs.count() == 3 and win.tab.path == docs[2].resolve()

    listener.close()
    lock.release()
    assert not lock.socket_path.exists(), "releasing should remove the socket"
    assert instance.send([str(docs[3])], path=lock.socket_path) is False

    for tab in win.tabs.tabs():
        tab.doc.dirty = False
    win.close()
    store.close()


def check_protocol() -> None:
    files, startup = instance.decode(instance.encode(["/a b.pdf", "/ü.pdf"], "id_TIME5"))
    assert files == ["/a b.pdf", "/ü.pdf"] and startup == "id_TIME5"
    assert instance.decode(b"[1, 2]") == ([], "")
    assert instance.decode(b"") == ([], "")
    assert startup_time("nemo-123-host-emberleaf-1_TIME98765") == 98765
    assert startup_time("no time here") == 0
    assert startup_message("plain_TIME1") == b"remove: ID=plain_TIME1\0"
    assert startup_message('odd "id"') == b'remove: ID="odd \\"id\\""\0'


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-instance-"))
    sample = ROOT / "tests/out/sample.pdf"
    docs = []
    for index in range(8):
        target = workdir / f"doc{index}.pdf"
        shutil.copy(sample, target)
        docs.append(target.resolve())

    check_protocol()
    check_processes(workdir, docs)
    check_in_process(workdir, docs)
    print("single instance: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
