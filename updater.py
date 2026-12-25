"""
One-click updates from the project's GitHub releases.

The new version is downloaded and checked in `.update/` inside the app's own folder
before anything is touched, then swapped in file by file, and the app restarts. If any
step fails, the files that were there before are put back. `work/` and `.runtime/` are
never replaced.

There are two kinds of installation, and they differ in who does the swapping:

  * the source folder, run through start.sh / start.bat: the running app swaps its own
    files, then restarts through the start script, which also installs any changed
    requirements.
  * the packaged Windows build: Windows does not let a running program replace its own
    files, so the *new* version is started from `.update/` with `--finish-update`. It
    waits for the old one to exit, copies itself into place and starts the result.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

API = "https://api.github.com"
SITE = "https://github.com"
WINDOWS_ASSET = "pdf-ocr-corrector-windows-portable.zip"

# Never taken from a download, whatever it contains.
KEEP = {"work", ".runtime", ".update", ".git", ".venv", "venv"}
# Replaced as a whole folder: leftovers from an older build would be loaded by mistake.
WHOLE = {"_internal"}

CHECK_AGAIN_AFTER = 3600       # seconds; GitHub allows 60 anonymous requests an hour
OLD_VERSION_EXIT_LIMIT = 60    # seconds
TRIAL_START_LIMIT = 120        # seconds; virus scanners can make a first start slow

# Whatever a connection or a damaged download can throw. URLError and timeouts are OSErrors.
NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError)


class UpdateError(Exception):
    """An update that could not be installed. The message is shown to the user."""


def parse_version(tag: str) -> tuple[int, ...] | None:
    """`v1.2.3` as numbers, or None for anything that is not a plain version."""
    match = re.fullmatch(r"v?(\d+(?:\.\d+)*)", tag.strip())
    return tuple(int(n) for n in match[1].split(".")) if match else None


class Updater:
    def __init__(self, base: Path, version: str, repo: str, frozen: bool):
        self.base = base
        self.version = version
        self.repo = repo
        self.frozen = frozen
        self.staging = base / ".update"
        self._release: dict | None = None
        self._checked = 0.0
        self._check_lock = threading.Lock()
        self._install_lock = threading.Lock()

    # ------------------------------------------------------------ checking

    def check(self) -> dict:
        """
        What to tell the user about updates. Never raises: being offline, or GitHub
        being down, simply means there is no update to offer right now.
        """
        with self._check_lock:
            if self._release is None or time.monotonic() - self._checked > CHECK_AGAIN_AFTER:
                try:
                    self._release = self._latest_release()
                    self._checked = time.monotonic()
                except NETWORK_ERRORS:
                    self._release = None
            release = self._release or {}
        if not release:
            return {"available": False}
        return {
            "available": True,
            "current": self.version,
            "latest": release["version"],
            "url": release["url"],
            # A git checkout may hold unfinished work, and git is how it is updated.
            "installable": not (self.base / ".git").exists(),
        }

    def _latest_release(self) -> dict:
        """The newest release if it is newer than this one, otherwise {}."""
        with self._open(f"{API}/repos/{self.repo}/releases/latest", timeout=5) as resp:
            data = json.load(resp)
        if not isinstance(data, dict):
            raise ValueError("unexpected answer from GitHub")
        tag = str(data.get("tag_name") or "")
        latest, current = parse_version(tag), parse_version(self.version)
        if latest is None or current is None or latest <= current:
            return {}
        found = {"version": tag.strip().lstrip("v"), "url": data.get("html_url"),
                 "download": f"{SITE}/{self.repo}/archive/refs/tags/{tag.strip()}.zip",
                 "digest": None}
        if self.frozen:
            # Built a few minutes after the release appears, so it may not be there yet.
            asset = next((a for a in data.get("assets") or []
                          if a.get("name") == WINDOWS_ASSET and a.get("state") == "uploaded"), None)
            if asset is None:
                return {}
            found.update(download=asset["browser_download_url"], digest=asset.get("digest"))
        return found

    def _open(self, url: str, timeout: float):
        request = urllib.request.Request(url, headers={"User-Agent": "pdf-ocr-corrector"})
        context = ssl.create_default_context()
        # The downloaded Python remembers where it was first installed, so it cannot
        # find its certificates once the app's folder has been moved.
        for relative in ("ssl/cert.pem", "Library/ssl/cacert.pem"):
            certificates = self.base / ".runtime" / "env" / relative
            if certificates.exists():
                context.load_verify_locations(certificates)
        return urllib.request.urlopen(request, timeout=timeout, context=context)

    # ---------------------------------------------------------- installing

    def install(self, version: str):
        """
        Download `version` and put it in place. Returns the function that restarts the
        app, to be called once the browser has had its answer.
        """
        if not self._install_lock.acquire(blocking=False):
            raise UpdateError("the update is already being installed")
        restarting = False
        try:
            info = self.check()
            if not info["available"] or info["latest"] != version:
                raise UpdateError("that version is not available any more; reload the page")
            if not info["installable"]:
                raise UpdateError("this copy is managed with git, so update it with git pull")
            new = self._download(self._release)
            if self.frozen:
                self._require_that_it_starts(new)
                restart = lambda: self._hand_over(new)
            else:
                swap(new, self.base, self.staging / "old")
                restart = self._restart_from_source
            restarting = True
            return restart
        except PermissionError as exc:
            raise UpdateError(f"the app may not change its own folder ({exc.filename})") from exc
        except NETWORK_ERRORS + (zipfile.BadZipFile,) as exc:
            raise UpdateError(f"the download or the installation failed ({exc})") from exc
        finally:
            if not restarting:      # otherwise stay locked: this process is about to end
                self.clean_up()
                self._install_lock.release()

    def _download(self, release: dict) -> Path:
        """Fetch and unpack a release into the staging folder, and check what arrived."""
        self.clean_up()
        self.staging.mkdir()
        archive = self.staging / "download.zip"
        seen = hashlib.sha256()
        with self._open(release["download"], timeout=30) as resp, archive.open("wb") as out:
            while chunk := resp.read(1 << 20):
                seen.update(chunk)
                out.write(chunk)
            expected = resp.headers.get("Content-Length")
        if expected and archive.stat().st_size != int(expected):
            raise UpdateError("the download was cut short")
        if release["digest"] and release["digest"] != f"sha256:{seen.hexdigest()}":
            raise UpdateError("the download is damaged")

        unpacked = self.staging / "new"
        with zipfile.ZipFile(archive) as z:
            for item in z.infolist():
                path = z.extract(item, unpacked)      # also neutralises ../ and absolute paths
                mode = item.external_attr >> 16 & 0o777
                if mode and not item.is_dir():
                    os.chmod(path, mode | 0o600)      # the start scripts must stay executable
        archive.unlink()

        folders = list(unpacked.iterdir())
        new = folders[0] if len(folders) == 1 else unpacked
        needed = [Path(sys.executable).name, "_internal/VERSION"] if self.frozen else [
            "app.py", "static/index.html", "start.sh", "start.bat", "VERSION"]
        if not all((new / name).is_file() for name in needed):
            raise UpdateError("the download is not a complete copy of the app")
        if (new / needed[-1]).read_text(encoding="utf-8").strip() != release["version"]:
            raise UpdateError("the download is not the version it claims to be")
        return new

    def clean_up(self) -> None:
        shutil.rmtree(self.staging, ignore_errors=True)

    # ---------------------------------------------------------- restarting

    def _restart_from_source(self) -> None:
        sys.stdout.flush()
        if os.name == "nt":
            # A second's grace for this process to let go of its files. The start
            # script that launched it ends without reading its replaced self.
            subprocess.Popen(["cmd", "/c", r"timeout /t 3 /nobreak >nul & call .\start.bat"],
                             cwd=self.base, creationflags=subprocess.CREATE_NEW_CONSOLE)
            os._exit(0)
        os.chdir(self.base)
        # Flask's server marks its connection as one to pass on, and the port would
        # then stay taken by the very program that is about to ask for it.
        for fd in range(3, 1024):
            try:
                os.set_inheritable(fd, False)
            except OSError:
                pass      # not in use
        os.execvp("bash", ["bash", "start.sh"])

    def _require_that_it_starts(self, new: Path) -> None:
        """Try the new version while this one is still here to report a problem."""
        try:
            trial = subprocess.run(
                [str(new / Path(sys.executable).name), "--version"], stdin=subprocess.DEVNULL,
                capture_output=True, timeout=TRIAL_START_LIMIT, env=_fresh_environment(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            works = trial.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            works = False
        if not works:
            raise UpdateError("the new version does not start on this computer")

    def _hand_over(self, new: Path) -> None:
        # The helper's stdin closes when this process ends, however it ends.
        subprocess.Popen([str(new / Path(sys.executable).name), "--finish-update", str(self.base)],
                         stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, env=_fresh_environment(),
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        os._exit(0)


def finish_update(base: Path) -> None:
    """Second half of a packaged update, run by the new version from the staging folder."""
    sys.stdin.buffer.read()      # returns once the old version has exited
    program = Path(sys.executable)
    deadline = time.monotonic() + OLD_VERSION_EXIT_LIMIT
    while True:
        try:
            swap(program.parent, base, base / ".update" / "old")
            break
        except OSError:
            # Files can stay locked for a moment, by Windows or by a virus scanner.
            # If they never come free, swap() has put the old version back.
            if time.monotonic() > deadline:
                break
            time.sleep(0.5)
    subprocess.Popen([str(base / program.name)], cwd=base, env=_fresh_environment(),
                     creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


def _fresh_environment() -> dict:
    # Tells the packaged program it is being started anew, not as a helper of this one.
    return {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}


def swap(new: Path, base: Path, backup: Path) -> None:
    """Move the files of `new` into `base`. On any failure everything is put back."""
    shutil.rmtree(backup, ignore_errors=True)
    replaced: list[tuple[Path, Path]] = []
    added: list[Path] = []
    try:
        for source in _pieces(new):
            target = base / source.relative_to(new)
            if target.exists():
                old = backup / source.relative_to(new)
                old.parent.mkdir(parents=True, exist_ok=True)
                os.replace(target, old)
                replaced.append((old, target))
            target.parent.mkdir(parents=True, exist_ok=True)
            added.append(target)
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)
    except BaseException:
        for target in added:
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink(missing_ok=True)
        for old, target in replaced:
            os.replace(old, target)
        raise


def _pieces(new: Path):
    """What to replace: single files, so that files of the user's own stay, or WHOLE folders."""
    for entry in sorted(new.iterdir()):
        if entry.name in KEEP:
            continue
        if entry.is_file() or entry.name in WHOLE:
            yield entry
        else:
            yield from sorted(p for p in entry.rglob("*") if p.is_file())
