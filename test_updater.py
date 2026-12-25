"""
Tests for the one-click updater, against a stand-in for GitHub on this computer.

Run:  .runtime/env/bin/python -m unittest test_updater
"""

import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import updater
from updater import UpdateError, Updater, parse_version

REPO = "someone/app"


def release_zip(version="0.3.0", top="app-0.3.0/", **changes) -> bytes:
    files = {"app.py": "new app", "static/index.html": "new page", "start.sh": "new start",
             "start.bat": "new bat", "VERSION": version + "\n", "samples/README.md": "new readme"}
    files.update(changes.pop("extra", {}))
    for name in changes.pop("without", []):
        del files[name]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, text in files.items():
            info = zipfile.ZipInfo(top + name)
            info.external_attr = (0o755 if name == "start.sh" else 0o644) << 16
            z.writestr(info, text)
    return out.getvalue()


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    release: dict = {}
    download = b""
    announced_length = None

    def do_GET(self):
        if self.path == f"/repos/{REPO}/releases/latest":
            body = json.dumps(self.release).encode()
        elif self.path in (f"/{REPO}/archive/refs/tags/v0.3.0.zip", "/asset.zip"):
            body = self.download
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(self.announced_length or len(body))
                         if self.path.endswith(".zip") else str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        for name in ("API", "SITE"):
            patch = mock.patch.object(updater, name, self.url)
            patch.start()
            self.addCleanup(patch.stop)
        FakeGitHub.release = {"tag_name": "v0.3.0", "html_url": "https://example.org/notes"}
        FakeGitHub.download = release_zip()
        FakeGitHub.announced_length = None

        self.base = Path(tempfile.mkdtemp(prefix="updater test "))
        self.addCleanup(shutil.rmtree, self.base, True)
        for name, text in {"app.py": "old app", "static/index.html": "old page",
                           "start.sh": "old start", "start.bat": "old bat", "VERSION": "0.2.1",
                           "work/doc/original.pdf": "my document", ".runtime/env/tool": "runtime",
                           "samples/mine.pdf": "my own file"}.items():
            path = self.base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def updater(self, version="0.2.1", frozen=False) -> Updater:
        return Updater(self.base, version, REPO, frozen)

    def contents(self) -> dict:
        return {p.relative_to(self.base).as_posix(): p.read_text()
                for p in self.base.rglob("*") if p.is_file()}

    def assert_refused(self, message: str, up: Updater | None = None):
        before = self.contents()
        up = up or self.updater()
        with self.assertRaisesRegex(UpdateError, message):
            up.install("0.3.0")
        self.assertEqual(self.contents(), before, "a refused update must change nothing")
        self.assertFalse(up.staging.exists())
        self.assertTrue(up._install_lock.acquire(blocking=False), "it must be possible to retry")


class TestChecking(Base):
    def test_versions_compare_as_numbers(self):
        self.assertGreater(parse_version("v0.10.0"), parse_version("0.9.9"))
        for bad in ("", "latest", "v1.x", "v1/../../x", "1.0-beta"):
            self.assertIsNone(parse_version(bad), bad)

    def test_only_a_newer_version_is_offered(self):
        info = self.updater().check()
        self.assertEqual((info["available"], info["latest"], info["installable"]),
                         (True, "0.3.0", True))
        for current in ("0.3.0", "0.10.0", "1.0"):
            self.assertFalse(self.updater(current).check()["available"], current)

    def test_no_connection_means_no_offer_and_a_later_retry(self):
        up = self.updater()
        with mock.patch.object(updater, "API", "http://127.0.0.1:1"):
            self.assertEqual(up.check(), {"available": False})
        self.assertTrue(up.check()["available"])

    def test_odd_answers_mean_no_offer(self):
        for odd in ({}, [], {"tag_name": None}, {"tag_name": "nightly"}):
            FakeGitHub.release = odd
            self.assertEqual(self.updater().check(), {"available": False}, odd)

    def test_the_windows_build_waits_for_its_download(self):
        self.assertFalse(self.updater(frozen=True).check()["available"])
        FakeGitHub.release["assets"] = [{"name": updater.WINDOWS_ASSET, "state": "uploaded",
                                         "browser_download_url": self.url + "/asset.zip"}]
        self.assertTrue(self.updater(frozen=True).check()["available"])


class TestInstalling(Base):
    def test_new_files_go_in_and_the_users_files_stay(self):
        FakeGitHub.download = release_zip(extra={
            "work/doc/original.pdf": "not yours to touch", ".runtime/env/tool": "nor this",
            "added.py": "added"})
        restart = self.updater().install("0.3.0")
        self.assertTrue(callable(restart))
        now = self.contents()
        self.assertEqual(now["app.py"], "new app")
        self.assertEqual(now["static/index.html"], "new page")
        self.assertEqual(now["VERSION"].strip(), "0.3.0")
        self.assertEqual(now["added.py"], "added")
        self.assertEqual(now["work/doc/original.pdf"], "my document")
        self.assertEqual(now[".runtime/env/tool"], "runtime")
        self.assertEqual(now["samples/mine.pdf"], "my own file")
        if os.name == "posix":
            self.assertTrue(os.access(self.base / "start.sh", os.X_OK))

    def test_a_second_click_does_not_start_a_second_update(self):
        up = self.updater()
        up.install("0.3.0")
        with self.assertRaisesRegex(UpdateError, "already being installed"):
            up.install("0.3.0")

    def test_a_git_checkout_is_left_alone(self):
        (self.base / ".git").mkdir()
        up = self.updater()
        self.assertFalse(up.check()["installable"])
        self.assert_refused("git pull", up)

    def test_only_the_version_that_was_offered(self):
        with self.assertRaisesRegex(UpdateError, "not available any more"):
            self.updater().install("0.4.0")

    def test_bad_downloads_change_nothing(self):
        good = release_zip()
        for label, download, message in (
            ("wrong version", release_zip("0.2.9"), "not the version it claims"),
            ("a file missing", release_zip(without=["app.py"]), "not a complete copy"),
            ("not a zip", b"<html>sign in to this wifi</html>", "failed"),
            ("half a zip", good[:len(good) // 2], "failed"),
        ):
            with self.subTest(label):
                FakeGitHub.download = download
                self.assert_refused(message)

    def test_a_connection_lost_halfway_changes_nothing(self):
        FakeGitHub.announced_length = len(FakeGitHub.download) + 1000
        self.assert_refused("cut short|failed")

    def test_paths_leading_outside_the_folder_stay_inside(self):
        FakeGitHub.download = release_zip(extra={"../../../escaped.txt": "x"})
        try:
            self.updater().install("0.3.0")
        except UpdateError:
            pass
        self.assertFalse(any((p / "escaped.txt").exists() for p in self.base.parents))

    def test_a_failure_halfway_puts_every_file_back(self):
        real, copied = shutil.copy2, []

        def copy_three_then_fail(source, target, **kwargs):
            if len(copied) == 3:
                raise OSError("disk full")
            copied.append(target)
            return real(source, target, **kwargs)

        with mock.patch.object(updater.shutil, "copy2", copy_three_then_fail):
            self.assert_refused("disk full")
        self.assertEqual(len(copied), 3)

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0,
                     "needs folder permissions")
    def test_a_folder_that_cannot_be_written_to(self):
        os.chmod(self.base, 0o555)
        self.addCleanup(os.chmod, self.base, 0o755)
        self.assert_refused("may not change its own folder")


class TestWindowsBuild(Base):
    """The packaged build, as far as that can be tested without packaging it."""

    def setUp(self):
        super().setUp()
        self.program = Path(sys.executable).name
        for name, text in {self.program: "old program", "_internal/VERSION": "0.2.1",
                           "_internal/python311.dll": "left over"}.items():
            path = self.base / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
        FakeGitHub.download = release_zip(top="pdf-ocr-corrector/", extra={
            self.program: "new program", "_internal/VERSION": "0.3.0",
            "_internal/python312.dll": "new library"})
        digest = hashlib.sha256(FakeGitHub.download).hexdigest()
        FakeGitHub.release["assets"] = [{
            "name": updater.WINDOWS_ASSET, "state": "uploaded", "digest": f"sha256:{digest}",
            "browser_download_url": self.url + "/asset.zip"}]
        # The stand-in program is only text, so trying it out is simulated.
        self.trial = mock.patch.object(updater.subprocess, "run",
                                       return_value=mock.Mock(returncode=0)).start()
        self.addCleanup(mock.patch.stopall)

    def test_a_version_that_does_not_start_is_refused(self):
        self.trial.return_value.returncode = 1
        self.assert_refused("does not start", self.updater(frozen=True))
        self.trial.side_effect = updater.subprocess.TimeoutExpired("x", 1)
        self.assert_refused("does not start", self.updater(frozen=True))

    def test_the_running_version_only_downloads(self):
        up = self.updater(frozen=True)
        up.install("0.3.0")
        self.assertEqual((self.base / self.program).read_text(), "old program")
        self.assertEqual(
            (up.staging / "new/pdf-ocr-corrector" / self.program).read_text(), "new program")

    def test_a_damaged_download_is_refused(self):
        FakeGitHub.release["assets"][0]["digest"] = "sha256:" + "0" * 64
        self.assert_refused("damaged", self.updater(frozen=True))

    def finish(self, new: Path):
        with mock.patch.object(updater.sys, "stdin", mock.Mock(buffer=io.BytesIO())), \
                mock.patch.object(updater.sys, "executable", str(new / self.program)), \
                mock.patch.object(updater.subprocess, "Popen") as popen:
            updater.finish_update(self.base)
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0], [str(self.base / self.program)])

    def test_the_new_version_swaps_itself_in_and_starts(self):
        up = self.updater(frozen=True)
        up.install("0.3.0")
        self.finish(up.staging / "new/pdf-ocr-corrector")
        self.assertEqual((self.base / self.program).read_text(), "new program")
        self.assertFalse((self.base / "_internal/python311.dll").exists(),
                         "libraries of the old build must not stay behind")
        self.assertEqual((self.base / "work/doc/original.pdf").read_text(), "my document")

    def test_files_that_stay_locked_leave_the_old_version_running(self):
        up = self.updater(frozen=True)
        up.install("0.3.0")
        with mock.patch.object(updater, "OLD_VERSION_EXIT_LIMIT", 0), \
                mock.patch.object(updater.shutil, "copytree", side_effect=PermissionError("locked")):
            self.finish(up.staging / "new/pdf-ocr-corrector")
        self.assertEqual((self.base / self.program).read_text(), "old program")
        self.assertTrue((self.base / "_internal/python311.dll").exists())


@unittest.skipUnless(os.name == "posix", "restarting works differently on Windows")
class TestRestart(Base):
    def test_the_port_is_free_for_the_restarted_app(self):
        """Flask's server socket is inheritable, so it used to survive the restart."""
        (self.base / "start.sh").write_text(f'exec "{sys.executable}" check.py\n')
        (self.base / "check.py").write_text(
            "import os, socket\n"
            "print(socket.socket().connect_ex(('127.0.0.1', int(os.environ['PORT']))) != 0)\n")
        code = (
            "import os, socket, sys; from pathlib import Path; from updater import Updater\n"
            "s = socket.create_server(('127.0.0.1', 0)); s.set_inheritable(True)\n"
            "os.environ['PORT'] = str(s.getsockname()[1])\n"
            "Updater(Path(sys.argv[1]), '1', 'r', False)._restart_from_source()\n")
        out = subprocess.run([sys.executable, "-c", code, str(self.base)], timeout=60,
                             cwd=Path(updater.__file__).parent, capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "True", out.stderr)


class TestRoutes(Base):
    def setUp(self):
        super().setUp()
        import app
        self.app = app
        patch = mock.patch.object(app, "UPDATER", self.updater())
        patch.start()
        self.addCleanup(patch.stop)
        app.app.config["SERVING_PORT"] = 8765
        self.client = app.app.test_client()

    def test_other_websites_cannot_trigger_an_update(self):
        for request in ({}, {"data": '{"version": "0.3.0"}', "content_type": "text/plain"},
                        {"data": {"version": "0.3.0"}}):
            self.assertEqual(self.client.post("/api/update", **request).status_code, 400)
        self.assertEqual((self.base / "app.py").read_text(), "old app")

    def test_the_reason_for_a_failure_reaches_the_page(self):
        FakeGitHub.download = b"nonsense"
        res = self.client.post("/api/update", json={"version": "0.3.0"})
        self.assertEqual(res.status_code, 502)
        self.assertIn("failed", res.get_json()["message"])

    def test_success_answers_first_and_then_restarts_on_the_same_port(self):
        self.assertTrue(self.client.get("/api/update").get_json()["available"])
        with mock.patch.object(self.app.threading, "Timer") as timer, \
                mock.patch.dict(os.environ):
            res = self.client.post("/api/update", json={"version": "0.3.0"})
            self.assertEqual(os.environ["PDFOCR_PORT"], "8765")
        self.assertEqual(res.get_json(), {"restarting": True})
        timer.return_value.start.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
