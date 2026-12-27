"""Self-update tests: repo scan, update dialog, build, and session-preserving restart.

All tests run against temporary Git repositories under ``tempfile.mkdtemp()`` so the
project's own repository is never modified.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from emberleaf import instance, updater  # noqa: E402
from emberleaf.commands import AddFreeText, AnnotRef  # noqa: E402
from emberleaf.db import StateStore, ViewState  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_for(predicate, seconds: float = 25.0, step: float = 0.05) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def _git(cwd: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="Test Author",
        GIT_AUTHOR_EMAIL="test@emberleaf.local",
        GIT_COMMITTER_NAME="Test Author",
        GIT_COMMITTER_EMAIL="test@emberleaf.local",
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def make_multipage_pdf(path: Path, title: str, pages: int = 5) -> Path:
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), f"{title} - Page {index + 1}", fontsize=16)
    doc.save(path)
    doc.close()
    return path.resolve()


def make_mini_repo(workdir: Path, name: str = "mini") -> tuple[Path, Path]:
    """Create a bare ``origin.git`` and a local clone with a minimal emberleaf tree."""
    origin = workdir / f"{name}-origin.git"
    clone = workdir / f"{name}-clone"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")

    clone.mkdir()
    _git(clone, "init", "-b", "main")
    _git(clone, "remote", "add", "origin", str(origin))

    pkg = clone / "src" / "emberleaf"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        'APP_NAME = "Emberleaf"\nAPP_ID = "emberleaf"\nAPP_VERSION = "1.3.0"\n',
        encoding="utf-8",
    )
    (clone / "README.md").write_text("Emberleaf v1.3.0\n", encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "Initial release 1.3.0")
    _git(clone, "push", "-u", "origin", "main")
    return origin, clone


def push_remote_commit(
    workdir: Path, origin: Path, *, version: str, message: str, filename: str = "CHANGELOG.txt"
) -> str:
    """Push a new commit to ``origin`` from a scratch clone and return its SHA."""
    pusher = Path(tempfile.mkdtemp(prefix="pusher-", dir=workdir))
    _git(pusher, "clone", str(origin), ".")
    _git(pusher, "checkout", "main")
    init_py = pusher / "src" / "emberleaf" / "__init__.py"
    text = init_py.read_text(encoding="utf-8")
    lines = [
        f'APP_VERSION = "{version}"' if line.startswith("APP_VERSION") else line
        for line in text.splitlines()
    ]
    init_py.write_text("\n".join(lines) + "\n", encoding="utf-8")
    target = pusher / filename
    with target.open("a", encoding="utf-8") as handle:
        handle.write(f"{version}: {message}\n")
    _git(pusher, "add", ".")
    _git(pusher, "commit", "-m", message)
    sha = _git(pusher, "rev-parse", "HEAD")
    _git(pusher, "push", "origin", "main")
    shutil.rmtree(pusher)
    return sha


def test_build_info_and_discovery(workdir: Path) -> None:
    _origin, clone = make_mini_repo(workdir, "meta")
    head = _git(clone, "rev-parse", "HEAD")
    assert updater.read_git_head_fast(clone) == head

    info_path = workdir / "build_info.json"
    written = updater.write_build_info(clone, info_path, bundle_mode="onedir")
    loaded = updater.load_build_info(info_path)
    assert loaded is not None
    assert loaded == written
    assert loaded.commit == head
    assert loaded.version == "1.3.0"
    assert loaded.branch == "main"
    assert loaded.bundle_mode == "onedir"
    assert Path(loaded.repo_path) == clone.resolve()

    # Discovery honours explicit path and StateStore setting.
    store = StateStore(workdir / "discover.db")
    try:
        store.set_setting("update_repo_path", str(clone))
        assert updater.discover_repo_path(store=store) == clone.resolve()
        assert updater.discover_repo_path(explicit=clone / "src") == clone.resolve()
    finally:
        store.close()

    # Sanitized restart env strips PyInstaller overrides cleanly.
    fake_meipass = "/tmp/_MEI99999"
    old_frozen = getattr(sys, "frozen", None)
    old_meipass = getattr(sys, "_MEIPASS", None)
    try:
        sys.frozen = True  # type: ignore[attr-defined]
        sys._MEIPASS = fake_meipass  # type: ignore[attr-defined]
        cleaned = updater.sanitized_restart_env(
            base_env={
                "PATH": "/usr/bin",
                "LD_LIBRARY_PATH": f"{fake_meipass}:/usr/lib",
                "LD_LIBRARY_PATH_ORIG": "/usr/lib",
                "_MEIPASS2": fake_meipass,
                "QT_PLUGIN_PATH": f"{fake_meipass}/PySide6/Qt/plugins",
            },
            extra_env={"EMBERLEAF_TEST": "1"},
        )
        assert cleaned["LD_LIBRARY_PATH"] == "/usr/lib"
        assert "LD_LIBRARY_PATH_ORIG" not in cleaned
        assert "_MEIPASS2" not in cleaned
        assert "QT_PLUGIN_PATH" not in cleaned
        assert cleaned["EMBERLEAF_TEST"] == "1"
    finally:
        if old_frozen is None:
            delattr(sys, "frozen")
        else:
            sys.frozen = old_frozen  # type: ignore[attr-defined]
        if old_meipass is None:
            delattr(sys, "_MEIPASS")
        else:
            sys._MEIPASS = old_meipass  # type: ignore[attr-defined]

    print("build info, repo discovery, and restart env: OK")


def test_scan_states(workdir: Path) -> None:
    origin, clone = make_mini_repo(workdir, "scan")
    head1 = _git(clone, "rev-parse", "HEAD")

    # 1. Up to date: must use read-only ls-remote and not create FETCH_HEAD.
    fetch_head = clone / ".git" / "FETCH_HEAD"
    assert not fetch_head.exists()
    res = updater.check_for_updates(clone, running_commit=head1)
    assert res.status == "up_to_date", res
    assert not fetch_head.exists(), "up-to-date scan must remain read-only"

    # 2. Remote ahead by 2 commits.
    push_remote_commit(workdir, origin, version="1.3.1", message="Fix zoom handling")
    sha2 = push_remote_commit(workdir, origin, version="1.4.0", message="Add self updates")
    res = updater.check_for_updates(clone, running_commit=head1)
    assert res.status == "update_available", res
    assert res.update is not None
    upd = res.update
    assert upd.needs_pull is True
    assert upd.can_fast_forward is True
    assert upd.dirty_worktree is False
    assert upd.commit_count == 2, upd.commit_count
    assert upd.target_commit == sha2
    assert upd.target_version == "1.4.0"
    assert any("Add self updates" in line for line in upd.commits)
    assert any("Fix zoom handling" in line for line in upd.commits)

    # 3. Dirty working tree blocks fast-forward pull safely.
    (clone / "README.md").write_text("local edit\n", encoding="utf-8")
    dirty_res = updater.check_for_updates(clone, running_commit=head1)
    assert dirty_res.status == "update_available" and dirty_res.update is not None
    assert dirty_res.update.dirty_worktree is True
    failed = updater.apply_update(dirty_res.update)
    assert not failed.success and "uncommitted" in failed.error.lower()
    _git(clone, "checkout", "--", "README.md")

    # 4. Pull update in source mode -> compiles cleanly and updates HEAD.
    built = updater.apply_update(upd)
    assert built.success, built.error
    assert built.new_commit == sha2
    assert built.new_version == "1.4.0"
    assert built.restart_request is not None
    assert _git(clone, "rev-parse", "HEAD") == sha2

    # 5. Local repo already ahead of an older running commit (e.g. frozen binary offline).
    local_only = updater.check_for_updates(clone, running_commit=head1, fetch=False)
    assert local_only.status == "update_available" and local_only.update is not None
    assert local_only.update.needs_pull is False
    assert local_only.update.target_commit == sha2
    assert local_only.update.commit_count == 2

    # 6. Local branch strictly ahead of remote -> up to date (no downgrade).
    (clone / "LOCAL.txt").write_text("unpushed\n", encoding="utf-8")
    _git(clone, "add", "LOCAL.txt")
    _git(clone, "commit", "-m", "Local unpushed work")
    local_head = _git(clone, "rev-parse", "HEAD")
    ahead = updater.check_for_updates(clone, running_commit=local_head)
    assert ahead.status == "up_to_date", ahead

    # 7. Diverged branch (remote also moved) -> can_fast_forward is False.
    push_remote_commit(workdir, origin, version="1.5.0", message="Remote diverged commit")
    div = updater.check_for_updates(clone, running_commit=local_head)
    assert div.status == "update_available" and div.update is not None
    assert div.update.needs_pull is True
    assert div.update.can_fast_forward is False
    div_res = updater.apply_update(div.update)
    assert not div_res.success and "fast-forward" in div_res.error.lower()

    # 8. Unreachable remote -> clean error status.
    _origin_bad, bad_clone = make_mini_repo(workdir, "unreachable")
    _git(bad_clone, "remote", "set-url", "origin", str(workdir / "does-not-exist.git"))
    bad_head = _git(bad_clone, "rev-parse", "HEAD")
    err_res = updater.check_for_updates(bad_clone, running_commit=bad_head)
    assert err_res.status == "error" and err_res.error

    print("repo scan states (up-to-date, remote ahead, local ahead, dirty, diverged, offline): OK")


def test_frozen_builds_and_atomic_install(workdir: Path) -> None:
    origin, clone = make_mini_repo(workdir, "frozen")
    head1 = _git(clone, "rev-parse", "HEAD")

    # Provide a lightweight mock scripts/build.sh that honours EMBERLEAF_DISTPATH & EMBERLEAF_BUNDLE.
    scripts_dir = clone / "scripts"
    scripts_dir.mkdir(parents=True)
    mock_build = scripts_dir / "build.sh"
    mock_build.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
DIST="${EMBERLEAF_DISTPATH:-$PWD/dist}"
mkdir -p "$DIST"
VER="$(grep -oE '[0-9]+\\.[0-9]+\\.[0-9]+' src/emberleaf/__init__.py | head -1)"
if [[ "${EMBERLEAF_BUNDLE:-}" == "onedir" ]]; then
    mkdir -p "$DIST/emberleaf-bundle/_internal"
    printf '#!/usr/bin/env bash\\necho "onedir-%s"\\n' "$VER" > "$DIST/emberleaf-bundle/emberleaf"
    chmod 755 "$DIST/emberleaf-bundle/emberleaf"
    printf '%s\\n' "$VER" > "$DIST/emberleaf-bundle/_internal/version.txt"
else
    printf '#!/usr/bin/env bash\\necho "onefile-%s"\\n' "$VER" > "$DIST/emberleaf"
    chmod 755 "$DIST/emberleaf"
fi
""",
        encoding="utf-8",
    )
    mock_build.chmod(0o755)
    _git(clone, "add", "scripts/build.sh")
    _git(clone, "commit", "-m", "Add build script")
    _git(clone, "push", "origin", "main")
    head1 = _git(clone, "rev-parse", "HEAD")

    sha2 = push_remote_commit(workdir, origin, version="2.0.0", message="Release 2.0.0")

    # -- Onefile atomic replacement --
    installed_bin = workdir / "bin" / "emberleaf"
    installed_bin.parent.mkdir(parents=True)
    installed_bin.write_text("#!/usr/bin/env bash\necho old\n", encoding="utf-8")
    installed_bin.chmod(0o755)

    res_one = updater.check_for_updates(
        clone, running_commit=head1, install_mode=updater.InstallMode.FROZEN_ONEFILE
    )
    assert res_one.status == "update_available" and res_one.update is not None
    out_one = updater.apply_update(res_one.update, target_executable=installed_bin)
    assert out_one.success, out_one.error
    assert out_one.restart_request is not None
    assert out_one.restart_request.argv[0] == str(installed_bin)
    ran = subprocess.run([str(installed_bin)], check=True, capture_output=True, text=True)
    assert ran.stdout.strip() == "onefile-2.0.0", ran.stdout

    # -- Onedir atomic bundle replacement (local repo already at sha2, running older head1) --
    bundle_dir = workdir / "opt-emberleaf"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "emberleaf").write_text("#!/usr/bin/env bash\necho old-dir\n", encoding="utf-8")
    (bundle_dir / "emberleaf").chmod(0o755)

    res_dir = updater.check_for_updates(
        clone,
        running_commit=head1,
        fetch=False,
        install_mode=updater.InstallMode.FROZEN_ONEDIR,
    )
    assert res_dir.status == "update_available" and res_dir.update is not None
    assert res_dir.update.needs_pull is False
    out_dir = updater.apply_update(
        res_dir.update, target_executable=bundle_dir / "emberleaf"
    )
    assert out_dir.success, out_dir.error
    assert out_dir.new_commit == sha2
    assert (bundle_dir / "_internal" / "version.txt").read_text().strip() == "2.0.0"
    ran_dir = subprocess.run(
        [str(bundle_dir / "emberleaf")], check=True, capture_output=True, text=True
    )
    assert ran_dir.stdout.strip() == "onedir-2.0.0", ran_dir.stdout

    print("frozen onefile and onedir atomic build/install: OK")


def test_dialog_menu_skip_and_failure(workdir: Path) -> None:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    _ = app
    origin, clone = make_mini_repo(workdir, "ui")
    head1 = _git(clone, "rev-parse", "HEAD")
    sha2 = push_remote_commit(workdir, origin, version="1.3.5", message="UI polish")

    store = StateStore(workdir / "ui.db")
    win = MainWindow(store)
    win.resize(1000, 700)
    win.show()
    spin(120)

    # Help menu exposes both update actions.
    help_actions = [a.text() for a in win.suite.menus["help"].actions()]
    assert "Check for Updates..." in help_actions, help_actions
    assert "Check for Updates on Startup" in help_actions, help_actions

    res = updater.check_for_updates(clone, running_commit=head1)
    assert res.status == "update_available" and res.update is not None

    # 1. Build failure stays in dialog, re-enables Retry, does not close window.
    fail_dialog = updater.UpdateDialog(
        res.update,
        store=store,
        build_command=[sys.executable, "-c", "import sys; print('boom'); sys.exit(2)"],
        parent=win,
    )
    fail_dialog.show()
    fail_dialog.start_update()
    assert wait_for(
        lambda: (QApplication.processEvents(), fail_dialog.build_result is not None)[1],
        seconds=15.0,
    )
    assert fail_dialog.build_result is not None and not fail_dialog.build_result.success
    assert fail_dialog.update_button.text() == "Retry"
    assert fail_dialog.update_button.isEnabled()
    assert "boom" in fail_dialog.log_view.toPlainText()
    assert fail_dialog.result() != QDialog.DialogCode.Accepted
    fail_dialog.close()

    # Reset clone because the pull succeeded before the failing custom build command.
    _git(clone, "reset", "--hard", head1)

    # 2. "Skip This Update" persists skipped commit and suppresses non-interactive popup.
    skip_dialog = updater.UpdateDialog(res.update, store=store, parent=win)
    skip_dialog.skip_button.click()
    assert skip_dialog.skipped is True
    assert store.get_setting("skipped_update_commit") == sha2

    shown = []
    orig_show = win.show_update_dialog
    win.show_update_dialog = lambda upd, **kw: shown.append(upd) or False  # type: ignore[method-assign]
    try:
        win._on_update_check_done(res, interactive=False)
        assert not shown, "skipped commit must not open dialog on startup"
        win._on_update_check_done(res, interactive=True)
        assert len(shown) == 1, "manual check must still show skipped update"
    finally:
        win.show_update_dialog = orig_show  # type: ignore[method-assign]

    # 3. Toggling "Check on startup" inside dialog persists and syncs menu checkbox.
    toggle_dialog = updater.UpdateDialog(res.update, store=store, parent=win)
    toggle_dialog.auto_check_box.setChecked(False)
    assert store.get_setting("auto_check_updates") == "0"
    toggle_dialog.reject()

    win.close()
    store.close()
    print("update dialog, menu actions, build failure, and skip preference: OK")


def _copy_app_tree(dest: Path) -> None:
    """Copy Emberleaf's source and resources into a temp repo for real E2E testing."""
    shutil.copytree(
        ROOT / "src",
        dest / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(ROOT / "resources", dest / "resources")
    (dest / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "scripts" / "gen_icons.py", dest / "scripts" / "gen_icons.py")
    shutil.copy2(ROOT / "pyproject.toml", dest / "pyproject.toml")


def test_e2e_startup_scan_build_and_auto_restart(workdir: Path) -> None:
    """Full end-to-end test: startup scan -> dialog -> pull + build -> auto-restart
    without losing open PDFs, tab order, tab groups, pages, zoom, or annotations.
    """
    origin = workdir / "e2e-origin.git"
    clone = workdir / "e2e-clone"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")

    clone.mkdir()
    _git(clone, "init", "-b", "main")
    _git(clone, "remote", "add", "origin", str(origin))
    _copy_app_tree(clone)
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "Base version 1.3.0")
    _git(clone, "push", "-u", "origin", "main")

    # Push a newer version to origin with a distinct APP_VERSION and a startup probe
    # marker written when the restarted v1.3.1-selfupdate process runs.
    pusher = workdir / "e2e-pusher"
    _git(workdir, "clone", str(origin), str(pusher))
    _git(pusher, "checkout", "main")
    init_py = pusher / "src" / "emberleaf" / "__init__.py"
    init_py.write_text(
        init_py.read_text(encoding="utf-8").replace(
            'APP_VERSION = "1.3.0"', 'APP_VERSION = "1.3.1-selfupdate"'
        ),
        encoding="utf-8",
    )
    _git(pusher, "add", "src/emberleaf/__init__.py")
    _git(pusher, "commit", "-m", "Bump version to 1.3.1-selfupdate")
    sha2 = _git(pusher, "rev-parse", "HEAD")
    _git(pusher, "push", "origin", "main")
    shutil.rmtree(pusher)

    # Create three distinct multi-page PDFs.
    pdf_a = make_multipage_pdf(workdir / "alpha.pdf", "Alpha", pages=5)
    pdf_b = make_multipage_pdf(workdir / "beta.pdf", "Beta", pages=5)
    pdf_c = make_multipage_pdf(workdir / "gamma.pdf", "Gamma", pages=5)

    # Prepare an isolated XDG_CONFIG_HOME and XDG_RUNTIME_DIR.
    config = workdir / "e2e-config"
    runtime = workdir / "e2e-runtime"
    runtime.mkdir(mode=0o700)
    db_file = config / "emberleaf" / "state.db"
    db_file.parent.mkdir(parents=True)

    # Seed an existing session with 3 PDFs, a tab group, and specific pages/zooms.
    from emberleaf.config import file_hash

    seed_store = StateStore(db_file)
    try:
        seed_store.set_setting("session", "\n".join([str(pdf_a), str(pdf_b), str(pdf_c)]))
        seed_store.set_setting("session_active", "2")
        seed_store.set_setting(
            "session_groups",
            json.dumps(
                [
                    {
                        "name": "Papers",
                        "color": "#4fc3f7",
                        "collapsed": True,
                        "paths": [str(pdf_a), str(pdf_b)],
                    }
                ]
            ),
        )
        seed_store.save_state(file_hash(pdf_a), pdf_a, ViewState(page=2, zoom=1.25, fit_mode="none"))
        seed_store.save_state(file_hash(pdf_b), pdf_b, ViewState(page=1, zoom=1.0, fit_mode="width"))
        seed_store.save_state(file_hash(pdf_c), pdf_c, ViewState(page=3, zoom=1.5, fit_mode="none"))
    finally:
        seed_store.close()

    # Create a tiny driver script that runs the real emberleaf.app.main() from `clone`,
    # simulates a user clicking "Update and Restart" as soon as the startup scan opens
    # UpdateDialog, and also adds an unsaved annotation to gamma.pdf right before update
    # to verify unsaved edits are preserved across restart too.
    driver = workdir / "run_and_accept_update.py"
    driver.write_text(
        """from __future__ import annotations
import os
import sys
from pathlib import Path

import pymupdf
from PySide6.QtCore import QTimer

from emberleaf import app as app_mod
from emberleaf import updater as upd_mod
from emberleaf.commands import AddFreeText, AnnotRef
from emberleaf.mainwindow import MainWindow

orig_schedule = MainWindow.schedule_startup_update_check
orig_dialog_exec = upd_mod.UpdateDialog.exec
marker_file = Path(os.environ["EMBERLEAF_E2E_MARKER"])
added_note = False

def fast_schedule(self, delay_ms=800, repo_path=None):
    return orig_schedule(self, delay_ms=50, repo_path=repo_path)

def auto_accept_exec(self):
    global added_note
    win = self.parent()
    if not added_note and isinstance(win, MainWindow) and win.doc is not None and win.undo_stack is not None:
        added_note = True
        win.undo_stack.push(
            AddFreeText(
                doc=win.doc,
                ref=AnnotRef(0),
                rect=pymupdf.Rect(72, 140, 320, 170),
                text="Survives self-update",
                fontsize=12.0,
                color=(0.8, 0.2, 0.0),
            )
        )
    marker_file.write_text(f"dialog:{self.update_info.target_version}\\n", encoding="utf-8")
    QTimer.singleShot(50, self.update_button.click)
    return orig_dialog_exec(self)

MainWindow.schedule_startup_update_check = fast_schedule
upd_mod.UpdateDialog.exec = auto_accept_exec

raise SystemExit(app_mod.main([]))
""",
        encoding="utf-8",
    )

    marker = workdir / "dialog_seen.txt"
    env = dict(os.environ)
    env.update(
        QT_QPA_PLATFORM="offscreen",
        XDG_CONFIG_HOME=str(config),
        XDG_RUNTIME_DIR=str(runtime),
        PYTHONPATH=str(clone / "src"),
        EMBERLEAF_REPO=str(clone),
        EMBERLEAF_E2E_MARKER=str(marker),
    )
    env.pop("DISPLAY", None)
    env.pop("DESKTOP_STARTUP_ID", None)

    proc = subprocess.Popen(
        [sys.executable, str(driver)],
        cwd=str(clone),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    sock = runtime / "emberleaf" / "instance.sock"
    restarted_pid: int | None = None
    try:
        # 1. Original process starts, scans repo on startup, shows update dialog, builds,
        #    exits cleanly, and spawns the new version.
        exit_code = proc.wait(timeout=35)
        stderr_out = proc.stderr.read() if proc.stderr else ""
        assert exit_code == 0, f"original process exited {exit_code}: {stderr_out}"
        assert marker.is_file(), "startup scan never displayed UpdateDialog"
        assert "1.3.1-selfupdate" in marker.read_text(encoding="utf-8")
        assert _git(clone, "rev-parse", "HEAD") == sha2

        # 2. The restarted process acquires the single-instance lock and clears just_updated_to!
        def notice_consumed() -> bool:
            st = StateStore(db_file)
            try:
                return (st.get_setting("just_updated_to", "pending") or "") == ""
            finally:
                st.close()

        assert wait_for(lambda: sock.exists() and notice_consumed(), seconds=25.0), (
            "restarted Emberleaf never came up and consumed post-update notice"
        )

        # Find the restarted process PID by checking the lock or handing off a 4th PDF!
        pdf_d = make_multipage_pdf(workdir / "delta.pdf", "Delta", pages=2)
        assert instance.send([str(pdf_d)], path=sock), (
            "restarted Emberleaf should listen on the single-instance socket"
        )

        def session_paths() -> list[str]:
            st = StateStore(db_file)
            try:
                raw = st.get_setting("session", "") or ""
                return [line for line in raw.splitlines() if line]
            finally:
                st.close()

        assert wait_for(lambda: str(pdf_d) in session_paths(), seconds=15.0), (
            f"restarted Emberleaf did not open handed-off PDF: {session_paths()}"
        )

        # Verify all 3 original PDFs are still open in exact order (plus handed-off delta.pdf).
        paths = session_paths()
        assert paths[:3] == [str(pdf_a), str(pdf_b), str(pdf_c)], paths

        # Verify tab group, active tab, and every document's page/zoom survived!
        st = StateStore(db_file)
        try:
            groups = json.loads(st.get_setting("session_groups", "[]") or "[]")
            assert len(groups) == 1 and groups[0]["name"] == "Papers", groups
            assert groups[0]["collapsed"] is True, groups
            assert groups[0]["paths"] == [str(pdf_a), str(pdf_b)], groups

            state_a = st.get_state(file_hash(pdf_a), pdf_a)
            state_b = st.get_state(file_hash(pdf_b), pdf_b)
            state_c = st.get_state(file_hash(pdf_c), pdf_c)
            assert state_a is not None and state_a.page == 2, state_a
            assert state_b is not None and state_b.page == 1 and state_b.fit_mode == "width", state_b
            assert state_c is not None and state_c.page == 3 and abs(state_c.zoom - 1.5) < 0.01, state_c
        finally:
            st.close()

        # Verify the annotation added before restart was saved into gamma.pdf!
        check_doc = pymupdf.open(pdf_c)
        try:
            annots = list(check_doc[0].annots() or [])
            texts = [a.info.get("content", "") for a in annots]
            assert any("Survives self-update" in t for t in texts), texts
        finally:
            check_doc.close()

        # Verify the updated clone actually imports APP_VERSION == "1.3.1-selfupdate".
        ver_check = subprocess.run(
            [sys.executable, "-c", "import emberleaf; print(emberleaf.APP_VERSION)"],
            cwd=str(clone),
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert ver_check.stdout.strip() == "1.3.1-selfupdate", ver_check.stdout
    finally:
        # Cleanly terminate the restarted background Emberleaf process belonging to this test.
        _kill_test_restarted(clone)

    print("end-to-end startup scan, build, and auto-restart preserving PDFs: OK")


def _kill_test_restarted(clone: Path) -> None:
    """Terminate any restarted test process whose cwd or env points to ``clone``."""
    target = str(clone.resolve())
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            continue
        if cwd == target:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    time.sleep(0.3)
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            continue
        if cwd == target:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-updater-"))
    try:
        test_build_info_and_discovery(workdir)
        test_scan_states(workdir)
        test_frozen_builds_and_atomic_install(workdir)
        test_dialog_menu_skip_and_failure(workdir)
        test_e2e_startup_scan_build_and_auto_restart(workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    print("self-update suite: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
