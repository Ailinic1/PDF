"""Self-update support: scan the Emberleaf repository, build updates, and restart.

On startup Emberleaf scans its Git repository in a background thread. When a newer
commit is available (either on the tracked remote or already in the local repository
ahead of a frozen build), an update dialog shows the incoming changes. Accepting the
update pulls fast-forward changes, builds the new version for the active install mode
(source tree, PyInstaller single-file binary, or PyInstaller one-directory bundle),
persists all open PDFs and view states, and restarts into the new version once the
single-instance lock is released.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME, APP_VERSION
from .config import resource_dir

log = logging.getLogger(__name__)

BUILD_INFO_FILENAME = "build_info.json"
DEFAULT_CHECK_TIMEOUT_S = 15.0
DEFAULT_BUILD_TIMEOUT_S = 600.0
STARTUP_CHECK_DELAY_MS = 800

_VERSION_RE = re.compile(r"""^APP_VERSION\s*=\s*["']([^"']+)["']""", re.MULTILINE)


class InstallMode(Enum):
    """How the currently running Emberleaf process was launched."""

    SOURCE = "source"
    FROZEN_ONEFILE = "onefile"
    FROZEN_ONEDIR = "onedir"


@dataclass(frozen=True)
class BuildInfo:
    """Metadata embedded into frozen builds so they can find and compare their repo."""

    version: str
    commit: str
    branch: str = ""
    repo_path: str = ""
    remote: str = "origin"
    bundle_mode: str = "onefile"


@dataclass(frozen=True)
class UpdateInfo:
    """Details of an available update discovered in the repository."""

    repo_path: Path
    branch: str
    remote: str
    remote_branch: str
    current_version: str
    target_version: str
    current_commit: str
    local_commit: str
    target_commit: str
    needs_pull: bool
    can_fast_forward: bool
    dirty_worktree: bool
    commit_count: int
    commits: list[str] = field(default_factory=list)
    install_mode: InstallMode = InstallMode.SOURCE


@dataclass(frozen=True)
class UpdateCheckResult:
    """Outcome of scanning the repository for updates."""

    status: str  # "update_available", "up_to_date", "no_repo", "error"
    update: UpdateInfo | None = None
    repo_path: Path | None = None
    current_commit: str = ""
    error: str = ""


@dataclass(frozen=True)
class RestartRequest:
    """Command and environment to launch the updated Emberleaf after clean shutdown."""

    argv: list[str]
    cwd: str | None = None
    env: dict[str, str] | None = None


@dataclass(frozen=True)
class UpdateBuildResult:
    """Outcome of pulling and building a new version."""

    success: bool
    new_version: str = ""
    new_commit: str = ""
    restart_request: RestartRequest | None = None
    log: str = ""
    error: str = ""


# -- subprocess helpers -----------------------------------------------------


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "true"
    env["LC_ALL"] = "C"
    return env


def _run_process(
    cmd: list[str],
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = DEFAULT_CHECK_TIMEOUT_S,
    cancel_event: threading.Event | None = None,
) -> tuple[int, str, str]:
    """Run a command with timeout and optional cooperative cancellation."""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            _terminate_process(proc)
            return -1, "", "Operation cancelled."
        if time.monotonic() > deadline:
            _terminate_process(proc)
            return -1, "", f"Command timed out after {int(timeout)}s."
        time.sleep(0.05)
    stdout, stderr = proc.communicate()
    return proc.returncode, stdout, stderr


def _stream_process(
    cmd: list[str],
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = DEFAULT_BUILD_TIMEOUT_S,
    cancel_event: threading.Event | None = None,
    on_line: Callable[[str], None] | None = None,
) -> tuple[int, str]:
    """Run a command and stream merged stdout/stderr lines while supporting cancel."""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        bufsize=1,
    )
    lines: list[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\r\n")
            lines.append(line)
            if on_line is not None:
                on_line(line)

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()

    deadline = time.monotonic() + timeout
    cancelled = False
    timed_out = False
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            _terminate_process(proc)
            break
        if time.monotonic() > deadline:
            timed_out = True
            _terminate_process(proc)
            break
        time.sleep(0.05)

    reader.join(timeout=2.0)
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass
    output = "\n".join(lines)
    if cancelled:
        return -1, output + ("\nCancelled." if output else "Cancelled.")
    if timed_out:
        return -1, output + f"\nTimed out after {int(timeout)}s."
    return proc.returncode or 0, output


def _terminate_process(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=2.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception:
            pass


def _git(
    repo_path: Path,
    *args: str,
    timeout: float = DEFAULT_CHECK_TIMEOUT_S,
    cancel_event: threading.Event | None = None,
) -> tuple[int, str, str]:
    return _run_process(
        ["git", *args],
        cwd=repo_path,
        env=_git_env(),
        timeout=timeout,
        cancel_event=cancel_event,
    )


# -- build metadata & discovery --------------------------------------------


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def load_build_info(path: Path | None = None) -> BuildInfo | None:
    """Read embedded build metadata, if present."""
    candidate = path or (resource_dir() / BUILD_INFO_FILENAME)
    if not candidate.is_file():
        return None
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return BuildInfo(
        version=str(data.get("version") or APP_VERSION),
        commit=str(data.get("commit") or ""),
        branch=str(data.get("branch") or ""),
        repo_path=str(data.get("repo_path") or ""),
        remote=str(data.get("remote") or "origin"),
        bundle_mode=str(data.get("bundle_mode") or "onefile"),
    )


def write_build_info(
    repo_path: Path, output_path: Path, bundle_mode: str = "onefile"
) -> BuildInfo:
    """Capture repository metadata for inclusion in a PyInstaller build."""
    root = repo_path.resolve()
    commit = read_git_head_fast(root) or ""
    branch = ""
    remote = "origin"
    if _is_git_repo(root) and shutil.which("git"):
        rc, out, _ = _git(root, "rev-parse", "HEAD", timeout=5.0)
        if rc == 0 and out.strip():
            commit = out.strip()
        rc, out, _ = _git(root, "rev-parse", "--abbrev-ref", "HEAD", timeout=5.0)
        if rc == 0 and out.strip():
            branch = out.strip()
        rc, out, _ = _git(root, "remote", timeout=5.0)
        if rc == 0:
            remotes = [line.strip() for line in out.splitlines() if line.strip()]
            if remotes and "origin" not in remotes:
                remote = remotes[0]
    version = _read_version_from_tree(root) or APP_VERSION
    info = BuildInfo(
        version=version,
        commit=commit,
        branch=branch,
        repo_path=str(root),
        remote=remote,
        bundle_mode=bundle_mode,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(
            {
                "version": info.version,
                "commit": info.commit,
                "branch": info.branch,
                "repo_path": info.repo_path,
                "remote": info.remote,
                "bundle_mode": info.bundle_mode,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return info


def detect_install_mode(build_info: BuildInfo | None = None) -> InstallMode:
    """Identify whether Emberleaf is running from source, onefile, or onedir."""
    if not is_frozen():
        return InstallMode.SOURCE
    info = build_info or load_build_info()
    if info is not None and info.bundle_mode == "onedir":
        return InstallMode.FROZEN_ONEDIR
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        try:
            exe_dir = Path(sys.executable).resolve().parent
            if Path(meipass).resolve().is_relative_to(exe_dir):
                return InstallMode.FROZEN_ONEDIR
        except (OSError, ValueError):
            pass
    return InstallMode.FROZEN_ONEFILE


def _is_git_repo(path: Path) -> bool:
    try:
        return path.is_dir() and (path / ".git").exists()
    except OSError:
        return False


def _find_git_root_upwards(start: Path) -> Path | None:
    current = start.resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if _is_git_repo(candidate):
            return candidate
    return None


def discover_repo_path(
    store=None,
    explicit: str | Path | None = None,
    build_info: BuildInfo | None = None,
) -> Path | None:
    """Locate the Emberleaf Git repository for the running process."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_repo = os.environ.get("EMBERLEAF_REPO", "").strip()
    if env_repo:
        candidates.append(Path(env_repo).expanduser())
    if store is not None:
        saved = store.get_setting("update_repo_path", "") or ""
        if saved.strip():
            candidates.append(Path(saved.strip()).expanduser())

    if not is_frozen():
        found = _find_git_root_upwards(Path(__file__).resolve())
        if found is not None:
            candidates.append(found)
    else:
        info = build_info or load_build_info()
        if info is not None and info.repo_path:
            candidates.append(Path(info.repo_path).expanduser())
        exe_root = _find_git_root_upwards(Path(sys.executable).resolve())
        if exe_root is not None:
            candidates.append(exe_root)

    for candidate in candidates:
        root = _find_git_root_upwards(candidate)
        if root is not None:
            return root
    return None


def read_git_head_fast(repo_path: Path) -> str | None:
    """Read HEAD commit SHA directly from ``.git`` without spawning a subprocess."""
    git_entry = repo_path / ".git"
    if git_entry.is_file():
        try:
            text = git_entry.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if text.startswith("gitdir:"):
            target = text.split(":", 1)[1].strip()
            git_dir = Path(target)
            if not git_dir.is_absolute():
                git_dir = (repo_path / git_dir).resolve()
        else:
            return None
    elif git_entry.is_dir():
        git_dir = git_entry
    else:
        return None

    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head:
        return None
    if not head.startswith("ref:"):
        return head
    ref = head.split(":", 1)[1].strip()
    ref_file = git_dir / ref
    if ref_file.is_file():
        try:
            return ref_file.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None
    packed = git_dir / "packed-refs"
    if packed.is_file():
        try:
            for line in packed.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or line.startswith("^"):
                    continue
                parts = line.split()
                if len(parts) >= 2 and parts[1] == ref:
                    return parts[0]
        except OSError:
            return None
    return None


def detect_running_commit(
    repo_path: Path | None = None,
    build_info: BuildInfo | None = None,
) -> str | None:
    """Return the commit SHA of the currently running Emberleaf build or source."""
    info = build_info or load_build_info()
    if is_frozen() and info is not None and info.commit:
        return info.commit
    if repo_path is not None:
        return read_git_head_fast(repo_path)
    return None


def _read_version_from_tree(repo_path: Path) -> str | None:
    init_file = repo_path / "src" / "emberleaf" / "__init__.py"
    if not init_file.is_file():
        return None
    try:
        text = init_file.read_text(encoding="utf-8")
    except OSError:
        return None
    match = _VERSION_RE.search(text)
    return match.group(1) if match else None


def _read_version_at_commit(repo_path: Path, commit: str) -> str | None:
    rc, out, _ = _git(repo_path, "show", f"{commit}:src/emberleaf/__init__.py", timeout=5.0)
    if rc != 0:
        return None
    match = _VERSION_RE.search(out)
    return match.group(1) if match else None


# -- repo scanning ----------------------------------------------------------


def _resolve_upstream(
    repo_path: Path, branch: str, cancel_event: threading.Event | None = None
) -> tuple[str, str]:
    """Determine ``(remote, remote_branch)`` to scan for updates."""
    rc, out, _ = _git(
        repo_path,
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{u}",
        cancel_event=cancel_event,
    )
    if rc == 0 and "/" in out.strip():
        remote, remote_branch = out.strip().split("/", 1)
        return remote, remote_branch

    rc, out, _ = _git(repo_path, "remote", cancel_event=cancel_event)
    if rc != 0:
        return "", ""
    remotes = [line.strip() for line in out.splitlines() if line.strip()]
    if not remotes:
        return "", ""
    remote = "origin" if "origin" in remotes else remotes[0]
    remote_branch = branch if branch and branch != "HEAD" else "main"
    return remote, remote_branch


def _is_ancestor(
    repo_path: Path, older: str, newer: str, cancel_event: threading.Event | None = None
) -> bool:
    rc, _, _ = _git(
        repo_path,
        "merge-base",
        "--is-ancestor",
        older,
        newer,
        cancel_event=cancel_event,
    )
    return rc == 0


def _commit_exists(
    repo_path: Path, commit: str, cancel_event: threading.Event | None = None
) -> bool:
    rc, _, _ = _git(
        repo_path,
        "cat-file",
        "-e",
        f"{commit}^{{commit}}",
        cancel_event=cancel_event,
    )
    return rc == 0


def _dirty_worktree(
    repo_path: Path, cancel_event: threading.Event | None = None
) -> bool:
    rc, out, _ = _git(
        repo_path,
        "status",
        "--porcelain",
        "--untracked-files=no",
        cancel_event=cancel_event,
    )
    return rc == 0 and bool(out.strip())


def _collect_commits(
    repo_path: Path,
    base_commit: str,
    target_commit: str,
    *,
    limit: int = 20,
    cancel_event: threading.Event | None = None,
) -> tuple[int, list[str]]:
    """Return ``(total_count, summaries)`` for commits in ``base..target``."""
    spec = (
        f"{base_commit}..{target_commit}"
        if base_commit and _commit_exists(repo_path, base_commit, cancel_event)
        else target_commit
    )
    rc, out, _ = _git(
        repo_path,
        "rev-list",
        "--count",
        spec,
        cancel_event=cancel_event,
    )
    total = int(out.strip()) if rc == 0 and out.strip().isdigit() else 0
    rc, out, _ = _git(
        repo_path,
        "log",
        "--oneline",
        "--no-decorate",
        f"-n{limit}",
        spec,
        cancel_event=cancel_event,
    )
    commits = [line.strip() for line in out.splitlines() if line.strip()] if rc == 0 else []
    if total == 0 and commits:
        total = len(commits)
    return total, commits


def check_for_updates(
    repo_path: Path | None = None,
    *,
    store=None,
    running_commit: str | None = None,
    fetch: bool = True,
    timeout: float = DEFAULT_CHECK_TIMEOUT_S,
    cancel_event: threading.Event | None = None,
    install_mode: InstallMode | None = None,
) -> UpdateCheckResult:
    """Scan the Emberleaf Git repository (and its remote) for newer versions.

    When the local repository is already up to date with its remote, only read-only
    ``git ls-remote`` is executed so the repository on disk is never modified.
    """
    build_info = load_build_info()
    mode = install_mode or detect_install_mode(build_info)
    repo = discover_repo_path(store=store, explicit=repo_path, build_info=build_info)
    if repo is None:
        return UpdateCheckResult(
            status="no_repo",
            error="No Emberleaf Git repository was found.",
        )

    if shutil.which("git") is None:
        return UpdateCheckResult(
            status="error",
            repo_path=repo,
            error="Git is not installed or not on PATH.",
        )

    rc, out, err = _git(
        repo, "rev-parse", "HEAD", timeout=timeout, cancel_event=cancel_event
    )
    if rc != 0:
        return UpdateCheckResult(
            status="error",
            repo_path=repo,
            error=(err.strip() or "Could not read repository HEAD."),
        )
    local_commit = out.strip()
    current_commit = running_commit or detect_running_commit(repo, build_info) or local_commit
    current_version = (
        build_info.version
        if (is_frozen() and build_info is not None and build_info.version)
        else APP_VERSION
    )

    rc, out, _ = _git(
        repo, "rev-parse", "--abbrev-ref", "HEAD", timeout=timeout, cancel_event=cancel_event
    )
    branch = out.strip() if rc == 0 else "HEAD"
    remote, remote_branch = _resolve_upstream(repo, branch, cancel_event=cancel_event)

    remote_commit: str | None = None
    fetch_error = ""

    if remote and remote_branch and fetch:
        ref = f"refs/heads/{remote_branch}"
        rc, out, err = _git(
            repo,
            "ls-remote",
            "--heads",
            remote,
            ref,
            timeout=timeout,
            cancel_event=cancel_event,
        )
        if rc == 0:
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1] == ref:
                    remote_commit = parts[0]
                    break
        else:
            fetch_error = err.strip() or f"Could not reach remote '{remote}'."
    elif remote and remote_branch:
        # Offline/no-fetch check against any already-fetched remote-tracking ref.
        rc, out, _ = _git(
            repo,
            "rev-parse",
            f"refs/remotes/{remote}/{remote_branch}",
            timeout=timeout,
            cancel_event=cancel_event,
        )
        if rc == 0 and out.strip():
            remote_commit = out.strip()

    # Case 1: Remote has a commit different from local HEAD.
    if remote_commit and remote_commit != local_commit:
        have_remote_obj = _commit_exists(repo, remote_commit, cancel_event=cancel_event)
        if not have_remote_obj and fetch:
            # Fetch only when ls-remote confirmed a new commit not yet in local objects.
            rc, _, err = _git(
                repo,
                "fetch",
                "--quiet",
                remote,
                remote_branch,
                timeout=timeout,
                cancel_event=cancel_event,
            )
            if rc == 0:
                have_remote_obj = _commit_exists(
                    repo, remote_commit, cancel_event=cancel_event
                )
            else:
                fetch_error = err.strip()

        local_already_ahead = have_remote_obj and _is_ancestor(
            repo, remote_commit, local_commit, cancel_event=cancel_event
        )
        if not local_already_ahead:
            if branch == "HEAD":
                can_ff = False
            elif have_remote_obj:
                can_ff = _is_ancestor(
                    repo, local_commit, remote_commit, cancel_event=cancel_event
                )
            else:
                can_ff = True
            dirty = _dirty_worktree(repo, cancel_event=cancel_event)
            if have_remote_obj:
                count, commits = _collect_commits(
                    repo, current_commit, remote_commit, cancel_event=cancel_event
                )
                target_version = (
                    _read_version_at_commit(repo, remote_commit) or current_version
                )
            else:
                count = 1
                commits = [f"{remote_commit[:8]} New commit on {remote}/{remote_branch}"]
                target_version = current_version
            return UpdateCheckResult(
                status="update_available",
                repo_path=repo,
                current_commit=current_commit,
                update=UpdateInfo(
                    repo_path=repo,
                    branch=branch,
                    remote=remote,
                    remote_branch=remote_branch,
                    current_version=current_version,
                    target_version=target_version,
                    current_commit=current_commit,
                    local_commit=local_commit,
                    target_commit=remote_commit,
                    needs_pull=True,
                    can_fast_forward=can_ff,
                    dirty_worktree=dirty,
                    commit_count=count,
                    commits=commits,
                    install_mode=mode,
                ),
            )

    # Case 2: Local repo is already ahead of the running build/process commit.
    if current_commit and local_commit != current_commit:
        count, commits = _collect_commits(
            repo, current_commit, local_commit, cancel_event=cancel_event
        )
        target_version = (
            _read_version_at_commit(repo, local_commit)
            or _read_version_from_tree(repo)
            or current_version
        )
        return UpdateCheckResult(
            status="update_available",
            repo_path=repo,
            current_commit=current_commit,
            update=UpdateInfo(
                repo_path=repo,
                branch=branch,
                remote=remote,
                remote_branch=remote_branch,
                current_version=current_version,
                target_version=target_version,
                current_commit=current_commit,
                local_commit=local_commit,
                target_commit=local_commit,
                needs_pull=False,
                can_fast_forward=True,
                dirty_worktree=False,
                commit_count=max(1, count),
                commits=commits or [f"{local_commit[:8]} Local repository update"],
                install_mode=mode,
            ),
        )

    if fetch_error:
        return UpdateCheckResult(
            status="error",
            repo_path=repo,
            current_commit=current_commit,
            error=fetch_error,
        )

    return UpdateCheckResult(
        status="up_to_date",
        repo_path=repo,
        current_commit=current_commit,
    )


# -- building, installing & restarting --------------------------------------


def sanitized_restart_env(
    base_env: dict[str, str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Prepare a clean process environment for spawning a restarted Emberleaf.

    When launched from a frozen PyInstaller executable, strips PyInstaller's
    temporary ``_MEIPASS`` library/plugin overrides so the new process resolves
    its own bundled libraries cleanly.
    """
    env = dict(os.environ if base_env is None else base_env)
    meipass = getattr(sys, "_MEIPASS", None)
    if is_frozen() or meipass:
        if "LD_LIBRARY_PATH_ORIG" in env:
            orig = env.pop("LD_LIBRARY_PATH_ORIG")
            if orig:
                env["LD_LIBRARY_PATH"] = orig
            else:
                env.pop("LD_LIBRARY_PATH", None)
        elif meipass and "LD_LIBRARY_PATH" in env:
            kept = [
                part
                for part in env["LD_LIBRARY_PATH"].split(os.pathsep)
                if part and not part.startswith(str(meipass))
            ]
            if kept:
                env["LD_LIBRARY_PATH"] = os.pathsep.join(kept)
            else:
                env.pop("LD_LIBRARY_PATH", None)
        for key in ("_MEIPASS2", "PYINSTALLER_RESET_ENVIRONMENT"):
            env.pop(key, None)
        if meipass:
            for key in ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
                if key in env and str(meipass) in env[key]:
                    env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    return env


def build_restart_request(
    repo_path: Path,
    install_mode: InstallMode,
    executable: Path | None = None,
    *,
    verbose: bool = False,
) -> RestartRequest:
    """Build the command, working directory, and environment for restarting."""
    flags = ["--verbose"] if verbose else []
    if install_mode == InstallMode.SOURCE:
        python_exe = _preferred_python(repo_path)
        src_dir = str(repo_path / "src")
        existing = os.environ.get("PYTHONPATH", "")
        parts = [p for p in existing.split(os.pathsep) if p and p != src_dir]
        extra = {"PYTHONPATH": os.pathsep.join([src_dir, *parts])}
        return RestartRequest(
            argv=[python_exe, "-m", "emberleaf", *flags],
            cwd=str(repo_path),
            env=sanitized_restart_env(extra_env=extra),
        )

    target = executable or Path(sys.executable).resolve()
    return RestartRequest(
        argv=[str(target), *flags],
        cwd=str(repo_path),
        env=sanitized_restart_env(),
    )


def _preferred_python(repo_path: Path) -> str:
    venv_py = repo_path / ".venv" / "bin" / "python"
    if venv_py.is_file() and os.access(venv_py, os.X_OK):
        return str(venv_py)
    if not is_frozen():
        return sys.executable
    return shutil.which("python3") or "python3"


def _atomic_install_file(source: Path, dest: Path) -> None:
    """Atomically replace ``dest`` with ``source`` on the same filesystem."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.update.", dir=str(dest.parent)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(source, tmp_path)
        mode = stat.S_IMODE(source.stat().st_mode) | 0o755
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_replace_dir(source_dir: Path, dest_dir: Path) -> None:
    """Swap a one-directory bundle in place without clobbering on error."""
    parent = dest_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    stamp = f"{os.getpid()}-{int(time.time() * 1000)}"
    staged = parent / f".{dest_dir.name}.new.{stamp}"
    backup = parent / f".{dest_dir.name}.old.{stamp}"
    try:
        shutil.copytree(source_dir, staged, symlinks=True)
        if dest_dir.exists():
            os.replace(dest_dir, backup)
        os.replace(staged, dest_dir)
    except Exception:
        if not dest_dir.exists() and backup.exists():
            try:
                os.replace(backup, dest_dir)
            except OSError:
                pass
        shutil.rmtree(staged, ignore_errors=True)
        raise
    else:
        shutil.rmtree(backup, ignore_errors=True)


def _changed_files(repo_path: Path, old_commit: str, new_commit: str) -> set[str]:
    if not old_commit or not new_commit or old_commit == new_commit:
        return set()
    rc, out, _ = _git(repo_path, "diff", "--name-only", old_commit, new_commit, timeout=10.0)
    if rc != 0:
        return set()
    return {line.strip() for line in out.splitlines() if line.strip()}


def _is_running_from_repo_src(repo_path: Path) -> bool:
    try:
        return Path(__file__).resolve().is_relative_to((repo_path / "src").resolve())
    except (OSError, ValueError):
        return False


def apply_update(
    update: UpdateInfo,
    *,
    on_stage: Callable[[str], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    target_executable: Path | None = None,
    build_command: list[str] | None = None,
    verbose: bool = False,
) -> UpdateBuildResult:
    """Pull incoming commits (if needed), build the new version, and prepare restart."""
    repo = update.repo_path.resolve()
    logs: list[str] = []

    def emit_stage(text: str) -> None:
        if on_stage is not None:
            on_stage(text)

    def emit_log(line: str) -> None:
        logs.append(line)
        if on_log is not None:
            on_log(line)

    old_head = update.local_commit

    # ---- Step 1: Pull fast-forward changes if remote is ahead -------------
    if update.needs_pull:
        emit_stage("Checking repository status...")
        if _dirty_worktree(repo, cancel_event=cancel_event):
            msg = (
                "The repository has uncommitted changes. Commit or stash them before updating."
            )
            emit_log(msg)
            return UpdateBuildResult(success=False, log="\n".join(logs), error=msg)
        if not update.can_fast_forward:
            msg = (
                "Cannot fast-forward local branch to remote. Reconcile the branch manually."
            )
            emit_log(msg)
            return UpdateBuildResult(success=False, log="\n".join(logs), error=msg)

        emit_stage(f"Pulling updates from {update.remote}/{update.remote_branch}...")
        emit_log(f"$ git pull --ff-only {update.remote} {update.remote_branch}")
        rc, out = _stream_process(
            ["git", "pull", "--ff-only", update.remote, update.remote_branch],
            cwd=repo,
            env=_git_env(),
            timeout=120.0,
            cancel_event=cancel_event,
            on_line=emit_log,
        )
        if rc != 0:
            err = "Failed to pull updates from repository."
            if out:
                err = f"{err}\n{out.splitlines()[-1]}"
            return UpdateBuildResult(success=False, log="\n".join(logs), error=err)

    rc, out, err = _git(repo, "rev-parse", "HEAD", timeout=10.0, cancel_event=cancel_event)
    if rc != 0:
        return UpdateBuildResult(
            success=False,
            log="\n".join(logs),
            error=err.strip() or "Could not determine new commit after pull.",
        )
    new_commit = out.strip()
    new_version = _read_version_from_tree(repo) or update.target_version or APP_VERSION

    # ---- Step 2: Build the new version ------------------------------------
    env_build_cmd = os.environ.get("EMBERLEAF_UPDATE_BUILD_CMD", "").strip()
    custom_cmd = build_command or (shlex.split(env_build_cmd) if env_build_cmd else None)

    launch_executable: Path | None = target_executable
    if custom_cmd is not None:
        emit_stage("Building updated version...")
        emit_log(f"$ {' '.join(custom_cmd)}")
        rc, _ = _stream_process(
            custom_cmd,
            cwd=repo,
            env=sanitized_restart_env(),
            timeout=DEFAULT_BUILD_TIMEOUT_S,
            cancel_event=cancel_event,
            on_line=emit_log,
        )
        if rc != 0:
            return UpdateBuildResult(
                success=False,
                log="\n".join(logs),
                error="Custom build command failed.",
            )
    elif update.install_mode == InstallMode.SOURCE:
        ok, err_msg = _build_source_update(
            repo,
            old_head,
            new_commit,
            emit_stage=emit_stage,
            emit_log=emit_log,
            cancel_event=cancel_event,
        )
        if not ok:
            return UpdateBuildResult(success=False, log="\n".join(logs), error=err_msg)
    else:
        ok, launch_executable, err_msg = _build_frozen_update(
            repo,
            update.install_mode,
            target_executable=target_executable or Path(sys.executable).resolve(),
            emit_stage=emit_stage,
            emit_log=emit_log,
            cancel_event=cancel_event,
        )
        if not ok:
            return UpdateBuildResult(success=False, log="\n".join(logs), error=err_msg)

    emit_stage("Preparing to restart...")
    restart = build_restart_request(
        repo,
        update.install_mode,
        executable=launch_executable,
        verbose=verbose,
    )
    return UpdateBuildResult(
        success=True,
        new_version=new_version,
        new_commit=new_commit,
        restart_request=restart,
        log="\n".join(logs),
    )


def _build_source_update(
    repo: Path,
    old_commit: str,
    new_commit: str,
    *,
    emit_stage: Callable[[str], None],
    emit_log: Callable[[str], None],
    cancel_event: threading.Event | None = None,
) -> tuple[bool, str]:
    python_exe = _preferred_python(repo)
    changed = _changed_files(repo, old_commit, new_commit)
    clean_env = sanitized_restart_env()

    if "requirements.txt" in changed and (repo / "requirements.txt").is_file():
        emit_stage("Updating Python dependencies...")
        cmd = [python_exe, "-m", "pip", "install", "-r", str(repo / "requirements.txt")]
        emit_log(f"$ {' '.join(cmd)}")
        rc, _ = _stream_process(
            cmd,
            cwd=repo,
            env=clean_env,
            timeout=300.0,
            cancel_event=cancel_event,
            on_line=emit_log,
        )
        if rc != 0:
            return False, "Failed to install updated Python dependencies."

    gen_icons = repo / "scripts" / "gen_icons.py"
    if gen_icons.is_file() and (
        "resources/icon.svg" in changed or not (repo / "resources" / "icons" / "48.png").is_file()
    ):
        emit_stage("Building application icons...")
        cmd = [python_exe, str(gen_icons)]
        emit_log(f"$ {' '.join(cmd)}")
        rc, _ = _stream_process(
            cmd,
            cwd=repo,
            env=clean_env,
            timeout=60.0,
            cancel_event=cancel_event,
            on_line=emit_log,
        )
        if rc != 0:
            emit_log("Warning: icon regeneration failed; continuing with existing icons.")

    if not _is_running_from_repo_src(repo) and (repo / "pyproject.toml").is_file():
        emit_stage("Rebuilding installed package...")
        cmd = [
            python_exe,
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-build-isolation",
            str(repo),
        ]
        emit_log(f"$ {' '.join(cmd)}")
        rc, _ = _stream_process(
            cmd,
            cwd=repo,
            env=clean_env,
            timeout=180.0,
            cancel_event=cancel_event,
            on_line=emit_log,
        )
        if rc != 0:
            return False, "Failed to reinstall the updated Emberleaf package."

    emit_stage("Compiling updated modules...")
    src_dir = repo / "src"
    cmd = [python_exe, "-m", "compileall", "-q", str(src_dir)]
    emit_log(f"$ {' '.join(cmd)}")
    rc, _ = _stream_process(
        cmd,
        cwd=repo,
        env=clean_env,
        timeout=60.0,
        cancel_event=cancel_event,
        on_line=emit_log,
    )
    if rc != 0:
        return False, "Updated source modules failed to compile."

    emit_log("Build complete.")
    return True, ""


def _build_frozen_update(
    repo: Path,
    mode: InstallMode,
    *,
    target_executable: Path,
    emit_stage: Callable[[str], None],
    emit_log: Callable[[str], None],
    cancel_event: threading.Event | None = None,
) -> tuple[bool, Path | None, str]:
    build_script = repo / "scripts" / "build.sh"
    if not build_script.is_file():
        return False, None, f"Build script not found: {build_script}"

    staging_dist = repo / "build" / "update-dist"
    shutil.rmtree(staging_dist, ignore_errors=True)
    staging_dist.mkdir(parents=True, exist_ok=True)

    build_env = sanitized_restart_env(
        extra_env={
            "EMBERLEAF_DISTPATH": str(staging_dist),
            **(
                {"EMBERLEAF_BUNDLE": "onedir"}
                if mode == InstallMode.FROZEN_ONEDIR
                else {}
            ),
        }
    )

    emit_stage("Building new executable (this may take a moment)...")
    cmd = ["bash", str(build_script)]
    emit_log(f"$ {' '.join(cmd)}")
    try:
        rc, _ = _stream_process(
            cmd,
            cwd=repo,
            env=build_env,
            timeout=DEFAULT_BUILD_TIMEOUT_S,
            cancel_event=cancel_event,
            on_line=emit_log,
        )
        if rc != 0:
            return False, None, "Build script failed. See build log for details."

        if mode == InstallMode.FROZEN_ONEFILE:
            built = staging_dist / "emberleaf"
            if not built.is_file():
                built = repo / "dist" / "emberleaf"
            if not built.is_file():
                return False, None, "Build completed but dist/emberleaf was not produced."

            emit_stage("Installing new executable...")
            if os.access(target_executable.parent, os.W_OK):
                _atomic_install_file(built, target_executable)
                launch_exe = target_executable
                # Keep repo/dist/emberleaf synced if it is a different path.
                dist_copy = repo / "dist" / "emberleaf"
                if dist_copy.resolve() != target_executable.resolve():
                    try:
                        _atomic_install_file(built, dist_copy)
                    except OSError:
                        pass
                emit_log(f"Installed updated binary to {target_executable}")
            else:
                fallback = Path.home() / ".local" / "bin" / "emberleaf"
                _atomic_install_file(built, fallback)
                launch_exe = fallback
                emit_log(
                    f"Target {target_executable} is not writable; installed to {fallback}"
                )
            return True, launch_exe, ""

        # FROZEN_ONEDIR
        built_bundle = staging_dist / "emberleaf-bundle"
        if not (built_bundle / "emberleaf").is_file():
            built_bundle = repo / "dist" / "emberleaf-bundle"
        if not (built_bundle / "emberleaf").is_file():
            return (
                False,
                None,
                "Build completed but dist/emberleaf-bundle/emberleaf was not produced.",
            )

        emit_stage("Installing new application bundle...")
        target_dir = target_executable.parent
        if os.access(target_dir.parent, os.W_OK) and os.access(target_dir, os.W_OK):
            _atomic_replace_dir(built_bundle, target_dir)
            launch_exe = target_dir / "emberleaf"
            emit_log(f"Installed updated bundle to {target_dir}")
        else:
            dest_bundle = repo / "dist" / "emberleaf-bundle"
            if built_bundle.resolve() != dest_bundle.resolve():
                _atomic_replace_dir(built_bundle, dest_bundle)
            launch_exe = dest_bundle / "emberleaf"
            emit_log(
                f"Target {target_dir} is not writable; launching updated bundle at {launch_exe}"
            )
        return True, launch_exe, ""
    finally:
        shutil.rmtree(staging_dist, ignore_errors=True)


def spawn_restart(request: RestartRequest) -> subprocess.Popen:
    """Spawn the updated Emberleaf process after the current instance releases its lock."""
    log.info("restarting %s: %s", APP_NAME, " ".join(request.argv))
    keep_stdio = False
    try:
        keep_stdio = sys.stderr.isatty() and sys.stdout.isatty()
    except Exception:
        keep_stdio = False
    return subprocess.Popen(
        request.argv,
        cwd=request.cwd,
        env=request.env,
        stdin=subprocess.DEVNULL,
        stdout=None if keep_stdio else subprocess.DEVNULL,
        stderr=None if keep_stdio else subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


# -- background Qt workers --------------------------------------------------


class UpdateCheckWorker(QThread):
    """Background worker that scans the repository without blocking the UI."""

    resultReady = Signal(object)

    def __init__(
        self,
        *,
        repo_path: Path | None = None,
        store=None,
        running_commit: str | None = None,
        fetch: bool = True,
        timeout: float = DEFAULT_CHECK_TIMEOUT_S,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._repo_path = repo_path
        self._saved_repo = (
            store.get_setting("update_repo_path", "") if store is not None else ""
        )
        self._running_commit = running_commit
        self._fetch = fetch
        self._timeout = timeout
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        explicit = self._repo_path or (
            Path(self._saved_repo).expanduser() if self._saved_repo else None
        )
        result = check_for_updates(
            repo_path=explicit,
            running_commit=self._running_commit,
            fetch=self._fetch,
            timeout=self._timeout,
            cancel_event=self._cancel,
        )
        if not self._cancel.is_set():
            self.resultReady.emit(result)


class UpdateBuildWorker(QThread):
    """Background worker that pulls and builds the new version with live logs."""

    stageChanged = Signal(str)
    logLine = Signal(str)
    buildFinished = Signal(object)

    def __init__(
        self,
        update: UpdateInfo,
        *,
        target_executable: Path | None = None,
        build_command: list[str] | None = None,
        verbose: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._update = update
        self._target_executable = target_executable
        self._build_command = build_command
        self._verbose = verbose
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        result = apply_update(
            self._update,
            on_stage=self.stageChanged.emit,
            on_log=self.logLine.emit,
            cancel_event=self._cancel,
            target_executable=self._target_executable,
            build_command=self._build_command,
            verbose=self._verbose,
        )
        self.buildFinished.emit(result)


# -- update dialog ----------------------------------------------------------


class UpdateDialog(QDialog):
    """Prompt the user about an available update, build it, and trigger restart."""

    def __init__(
        self,
        update: UpdateInfo,
        *,
        store=None,
        build_command: list[str] | None = None,
        target_executable: Path | None = None,
        verbose: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.update_info = update
        self._store = store
        self._build_command = build_command
        self._target_executable = target_executable
        self._verbose = verbose
        self._worker: UpdateBuildWorker | None = None
        self.build_result: UpdateBuildResult | None = None
        self.skipped = False

        self.setObjectName("updateDialog")
        self.setWindowTitle(f"Update Available - {APP_NAME}")
        self.setModal(True)
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        self.headline = QLabel(f"A new version of {APP_NAME} is available.", self)
        font = self.headline.font()
        font.setBold(True)
        font.setPointSize(max(font.pointSize() + 2, 11))
        self.headline.setFont(font)
        layout.addWidget(self.headline)

        cur_sha = update.current_commit[:8] or "unknown"
        new_sha = update.target_commit[:8] or "unknown"
        source_label = (
            f"{update.remote}/{update.remote_branch}"
            if update.needs_pull and update.remote
            else str(update.repo_path)
        )
        noun = "commit" if update.commit_count == 1 else "commits"
        self.summary_label = QLabel(
            f"Current: {update.current_version} ({cur_sha})  →  "
            f"New: {update.target_version} ({new_sha})\n"
            f"Source: {source_label} ({update.commit_count} new {noun})\n"
            "Your open PDFs, tabs, and reading positions will be restored after restart.",
            self,
        )
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        changes_heading = QLabel("Changes included in this update:", self)
        layout.addWidget(changes_heading)

        self.changes_view = QPlainTextEdit(self)
        self.changes_view.setObjectName("updateChangesView")
        self.changes_view.setReadOnly(True)
        self.changes_view.setMaximumHeight(130)
        self.changes_view.setPlainText(
            "\n".join(update.commits) if update.commits else "(no commit details)"
        )
        layout.addWidget(self.changes_view)

        self.warning_label = QLabel("", self)
        self.warning_label.setObjectName("updateWarningLabel")
        self.warning_label.setStyleSheet("color: #e57373;")
        self.warning_label.setWordWrap(True)
        warnings: list[str] = []
        if update.needs_pull and update.dirty_worktree:
            warnings.append(
                "The repository has uncommitted changes. Commit or stash them before updating."
            )
        if update.needs_pull and not update.can_fast_forward:
            warnings.append(
                "The local branch has diverged from the remote branch; automatic fast-forward pull is blocked."
            )
        if warnings:
            self.warning_label.setText("\n".join(warnings))
            self.warning_label.show()
        else:
            self.warning_label.hide()
        layout.addWidget(self.warning_label)

        # Progress & build log (shown once building starts)
        self.status_label = QLabel("", self)
        self.status_label.setObjectName("updateStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        layout.addWidget(self.status_label)

        self.progress = QProgressBar(self)
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.hide()
        layout.addWidget(self.progress)

        self.log_view = QPlainTextEdit(self)
        self.log_view.setObjectName("updateLogView")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(140)
        self.log_view.hide()
        layout.addWidget(self.log_view)

        # Footer controls
        footer = QHBoxLayout()
        self.auto_check_box = QCheckBox("Check on startup", self)
        auto_enabled = True
        if store is not None:
            auto_enabled = (store.get_setting("auto_check_updates", "1") or "1") == "1"
        self.auto_check_box.setChecked(auto_enabled)
        self.auto_check_box.toggled.connect(self._on_auto_check_toggled)
        footer.addWidget(self.auto_check_box)
        footer.addStretch(1)

        self.skip_button = QPushButton("Skip This Update", self)
        self.skip_button.clicked.connect(self._on_skip)
        footer.addWidget(self.skip_button)

        self.later_button = QPushButton("Later", self)
        self.later_button.clicked.connect(self._on_later_or_cancel)
        footer.addWidget(self.later_button)

        self.update_button = QPushButton("Update and Restart", self)
        self.update_button.setDefault(True)
        self.update_button.setEnabled(not warnings)
        self.update_button.clicked.connect(self.start_update)
        footer.addWidget(self.update_button)

        layout.addLayout(footer)

    def _on_auto_check_toggled(self, checked: bool) -> None:
        if self._store is not None:
            self._store.set_setting("auto_check_updates", "1" if checked else "0")

    def _on_skip(self) -> None:
        self.skipped = True
        if self._store is not None:
            self._store.set_setting(
                "skipped_update_commit", self.update_info.target_commit
            )
        self.reject()

    def _on_later_or_cancel(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self.status_label.setText("Cancelling update...")
            self.later_button.setEnabled(False)
            self._worker.cancel()
            return
        self.reject()

    def start_update(self) -> None:
        """Start pulling and building the new version in the background."""
        if self._worker is not None and self._worker.isRunning():
            return
        self.build_result = None
        self.update_button.setEnabled(False)
        self.skip_button.setEnabled(False)
        self.later_button.setText("Cancel")
        self.later_button.setEnabled(True)
        self.status_label.setText("Starting update...")
        self.status_label.show()
        self.progress.setRange(0, 0)
        self.progress.show()
        self.log_view.clear()
        self.log_view.show()

        self._worker = UpdateBuildWorker(
            self.update_info,
            target_executable=self._target_executable,
            build_command=self._build_command,
            verbose=self._verbose,
            parent=self,
        )
        self._worker.stageChanged.connect(self.status_label.setText)
        self._worker.logLine.connect(self.log_view.appendPlainText)
        self._worker.buildFinished.connect(self._on_build_finished)
        self._worker.start()

    def _on_build_finished(self, result: UpdateBuildResult) -> None:
        self.build_result = result
        if result.success:
            self.progress.setRange(0, 100)
            self.progress.setValue(100)
            self.status_label.setText("Update built successfully. Restarting...")
            self.accept()
            return

        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.status_label.setText(f"Update failed: {result.error}")
        self.update_button.setText("Retry")
        self.update_button.setEnabled(True)
        self.skip_button.setEnabled(True)
        self.later_button.setText("Close")
        self.later_button.setEnabled(True)

    def reject(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(5000)
        super().reject()

    def closeEvent(self, event) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(5000)
        super().closeEvent(event)


def _cli_main(argv: list[str] | None = None) -> int:
    """Small CLI helper used by ``scripts/build.sh`` to emit ``build_info.json``."""
    import argparse

    parser = argparse.ArgumentParser(description="Emberleaf updater helper")
    parser.add_argument(
        "--write-build-info",
        metavar="PATH",
        help="write repository metadata JSON for frozen builds",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="repository root directory (default: current directory)",
    )
    parser.add_argument(
        "--bundle-mode",
        choices=("onefile", "onedir"),
        default="onefile",
        help="PyInstaller bundle mode",
    )
    args = parser.parse_args(argv)
    if args.write_build_info:
        write_build_info(
            Path(args.repo),
            Path(args.write_build_info),
            bundle_mode=args.bundle_mode,
        )
        return 0
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli_main())
