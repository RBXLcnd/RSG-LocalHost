"""Updates: asks GitHub for the latest Release, compares it with the running version and, in the
installed Windows app, can download and install it by itself.

The check is one small HTTPS request to api.github.com (no data about the user is sent besides what
any request carries). The download only ever comes from github.com/<repo>/releases/download/..., is
checked against the SHA-256 that GitHub (and the release notes) publish for that file, and is only
started when the SHA-256 is known. The installer is the same Inno Setup file as a manual update, run
with /SILENT, so the user's data in %APPDATA%\\RSG LocalHost is untouched.
Everything runs on worker threads; every failure ends as a state, never as an exception.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Signal

DEFAULT_REPO = "RBXLcnd/RSG-LocalHost"
API_URL = "https://api.github.com/repos/{repo}/releases/latest"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
TIMEOUT = 8
DOWNLOAD_TIMEOUT = 30
MAX_INSTALLER_BYTES = 400 * 1024 * 1024
ASSET_NAME = "RSG-LocalHost-Setup.exe"
SHA_IN_NOTES = re.compile(r"SHA-256 \(" + re.escape(ASSET_NAME) + r"\):\s*([0-9A-Fa-f]{64})")

NEWER, CURRENT, ERROR = "newer", "current", "error"


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    """The installer of a release: where to get it and the SHA-256 it must have."""

    version: str
    url: str
    sha256: str
    size: int


def can_self_update() -> bool:
    """True only in the installed Windows app (the packaged exe); running from source never installs."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def release_info(data: dict, repo: str, version: str) -> ReleaseInfo | None:
    """Installer asset of a release JSON, or None when it cannot be trusted enough to be installed.

    Needs the asset on github.com/<repo>/releases/download/ and a SHA-256 from GitHub's asset digest
    and/or the release notes; when both exist they must agree."""
    prefix = f"https://github.com/{repo}/releases/download/"
    for asset in data.get("assets") or []:
        if not isinstance(asset, dict) or asset.get("name") != ASSET_NAME:
            continue
        url = str(asset.get("browser_download_url") or "")
        if not url.startswith(prefix):
            return None
        digest = str(asset.get("digest") or "")
        from_api = digest.split(":", 1)[1].lower() if digest.lower().startswith("sha256:") else ""
        match = SHA_IN_NOTES.search(str(data.get("body") or ""))
        from_notes = match.group(1).lower() if match else ""
        if from_api and from_notes and from_api != from_notes:
            return None
        sha = from_api or from_notes
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            return None
        size = asset.get("size") if isinstance(asset.get("size"), int) else 0
        if size > MAX_INSTALLER_BYTES:
            return None
        return ReleaseInfo(version, url, sha, size)
    return None


def parse_version(text: str) -> tuple[int, ...] | None:
    """'v2.4.1' -> (2, 4, 1). Anything that is not numbers separated by dots -> None."""
    match = re.match(r"^v?(\d+(?:\.\d+){0,3})$", (text or "").strip())
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def is_newer(latest: str, current: str) -> bool:
    a, b = parse_version(latest), parse_version(current)
    if a is None or b is None:
        return False
    size = max(len(a), len(b))
    return a + (0,) * (size - len(a)) > b + (0,) * (size - len(b))


def effective_repo(configured: str) -> str:
    repo = (configured or "").strip()
    return repo if REPO_RE.match(repo) else DEFAULT_REPO


def fetch_latest(repo: str) -> dict:
    """Latest release JSON. Raises OSError/ValueError on any problem."""
    request = urllib.request.Request(
        API_URL.format(repo=repo),
        headers={"Accept": "application/vnd.github+json", "User-Agent": "RSG-LocalHost-update-check"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            data = json.loads(response.read(1_000_000).decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OSError(str(exc)) from None
    if not isinstance(data, dict):
        raise ValueError("unexpected answer")
    return data


class UpdateCheck(QObject):
    """Emits result(state, version, url, info). `url` is always a github.com page of the checked repo;
    `info` is a ReleaseInfo when the installer can be downloaded safely, otherwise None.

    The request runs on a daemon thread, so a slow network never delays closing the app."""

    result = Signal(str, str, str, object)

    def __init__(self, repo: str, current: str, parent=None) -> None:
        super().__init__(parent)
        self.repo = effective_repo(repo)
        self.current = current

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name="update-check").start()

    def _run(self) -> None:
        try:
            data = fetch_latest(self.repo)
            tag = str(data.get("tag_name") or "")
            url = str(data.get("html_url") or "")
            if not url.startswith(f"https://github.com/{self.repo}/"):
                url = f"https://github.com/{self.repo}/releases/latest"
            if parse_version(tag) is None:
                raise ValueError("no version in the release tag")
            state = NEWER if is_newer(tag, self.current) else CURRENT
            info = release_info(data, self.repo, tag.lstrip("v")) if state == NEWER else None
            self.result.emit(state, tag.lstrip("v"), url, info)
        except (OSError, ValueError):
            self.result.emit(ERROR, "", "", None)


def update_dir() -> Path:
    return Path(tempfile.gettempdir()) / "RSG-LocalHost-Update"


class UpdateDownload(QObject):
    """Downloads the installer of `info` and checks its SHA-256.

    progress(percent 0-100) while it runs; done(ok, path_or_error) once at the end."""

    progress = Signal(int)
    done = Signal(bool, str)

    def __init__(self, info: ReleaseInfo, parent=None) -> None:
        super().__init__(parent)
        self.info = info

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name="update-download").start()

    def _run(self) -> None:
        target = update_dir() / f"RSG-LocalHost-Setup-{self.info.version}.exe"
        partial = target.with_suffix(".part")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and _sha256(target) == self.info.sha256:
                self.progress.emit(100)
                self.done.emit(True, str(target))  # already downloaded and intact (e.g. app restarted)
                return
            request = urllib.request.Request(self.info.url, headers={"User-Agent": "RSG-LocalHost-update"})
            digest = hashlib.sha256()
            got = 0
            with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response, open(partial, "wb") as out:
                total = int(response.headers.get("Content-Length") or self.info.size or 0)
                last = -1
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > MAX_INSTALLER_BYTES:
                        raise ValueError("the file is too large")
                    digest.update(chunk)
                    out.write(chunk)
                    if total:
                        pct = min(99, got * 100 // total)
                        if pct != last:
                            last = pct
                            self.progress.emit(pct)
            if digest.hexdigest() != self.info.sha256:
                raise ValueError("the downloaded file does not match its SHA-256")
            os.replace(partial, target)
            self.progress.emit(100)
            self.done.emit(True, str(target))
        except (OSError, ValueError) as exc:
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass
            self.done.emit(False, str(exc))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def launch_installer(path: str) -> bool:
    """Start the verified installer detached from this process. The caller must quit right after.

    /SILENT shows only a small progress window; /relaunch=1 makes the installer start the app again."""
    if not can_self_update() or not Path(path).is_file():
        return False
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(
            [path, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS", "/relaunch=1"],
            creationflags=flags,
            close_fds=True,
        )
    except OSError:
        return False
    return True
