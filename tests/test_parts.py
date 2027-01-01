"""Tests against a local HTTP server that requires Basic Auth.

Run with: python -m unittest discover tests
"""

import base64
import contextlib
import io
import os
import runpy
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import keyring  # noqa: E402
from keyring.backend import KeyringBackend  # noqa: E402
from keyring.credentials import SimpleCredential  # noqa: E402
from PyQt6.QtCore import QThread  # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QLineEdit, QMessageBox  # noqa: E402

import main_gui  # noqa: E402
from core import parts  # noqa: E402

GOOD = parts.Login("tester", "g\u00f6ed-\u20ac-geheim")  # not encodable as latin-1
BAD = parts.Login("tester", "fout-geheim")
MODIFIED = "Sun, 02 Aug 2026 18:26:38 GMT"


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.data = {}

    def get_password(self, service, username):
        return self.data.get((service, username))

    def set_password(self, service, username, password):
        self.data[(service, username)] = password

    def delete_password(self, service, username):
        del self.data[(service, username)]

    def get_credential(self, service, username):
        for (stored_service, user), password in self.data.items():
            if stored_service == service and username in (None, user):
                return SimpleCredential(user, password)
        return None


class Handler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        server = self.server
        name = self.path.rsplit("/", 1)[-1]
        auth = self.headers.get("Authorization")
        server.seen.append((self.command, name, auth))
        expected = "Basic " + base64.b64encode(
            f"{GOOD.user}:{GOOD.password}".encode("utf-8")).decode()
        if name in server.redirects:
            self.send_response(302)
            self.send_header("Location", server.redirects[name])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        status = server.statuses.get(name, 200)
        if server.protected and auth != expected:
            status = 401
        elif name not in server.files:
            status = 404
        if status != 200:
            self.send_response(status)
            if status == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="parts"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = server.files[name]
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Last-Modified", MODIFIED)
        self.end_headers()
        if self.command == "HEAD":
            return
        if name in server.truncated:
            body = body[: len(body) // 2]
        self.wfile.write(body)
        self.close_connection = True

    def log_message(self, *args):
        pass


class PartsTestCase(unittest.TestCase):
    def start_server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.protected = True
        server.files = {n: n.encode() * 50000 for n in parts.PART_NAMES}
        server.truncated, server.statuses = set(), {}
        server.redirects, server.seen = {}, []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        self.server = self.start_server()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.patch(parts, "BASE_URL", self.base)

        self.keyring = MemoryKeyring()
        previous = keyring.get_keyring()
        keyring.set_keyring(self.keyring)
        self.addCleanup(keyring.set_keyring, previous)

        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(parts.ENV_USER, None)
        os.environ.pop(parts.ENV_PASS, None)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, "downloads")
        os.mkdir(self.dir)
        for name in parts.PART_NAMES:
            with open(self.path(name), "wb") as fh:
                fh.write(b"old")

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def path(self, name):
        return os.path.join(self.dir, name)

    def read(self, name):
        with open(self.path(name), "rb") as fh:
            return fh.read()

    def assert_updated(self, *names):
        for name in names:
            self.assertEqual(self.read(name), self.server.files[name])
        self.assert_no_part_files()

    def assert_old(self, *names):
        for name in names:
            self.assertEqual(self.read(name), b"old")
        self.assert_no_part_files()

    def assert_no_part_files(self):
        self.assertEqual([n for n in os.listdir(self.dir) if n.endswith(".part")], [])

    def assert_no_secrets(self, text):
        for login in (GOOD, BAD):
            raw = f"{login.user}:{login.password}".encode("utf-8")
            self.assertNotIn(login.password, text)
            self.assertNotIn(base64.b64encode(raw).decode(), text)

    def downloads_seen(self):
        return [name for method, name, _ in self.server.seen if method == "GET"]


class ModuleTests(PartsTestCase):
    def download(self, name="splash.img", login=GOOD):
        parts.download_file(parts.part_files()[name], self.path(name), login,
                            lambda done, total: None)

    def test_production_url_is_https(self):
        fresh = runpy.run_path(os.path.join(ROOT, "core", "parts.py"), run_name="parts_x")
        self.assertEqual(fresh["BASE_URL"], "https://updates.simplephone.nl")

    def test_good_login(self):
        self.download()
        self.assert_updated("splash.img")

    def test_failures_keep_the_old_file(self):
        with self.assertRaises(parts.LoginRejected) as caught:
            self.download(login=BAD)
        self.assert_no_secrets(str(caught.exception))
        self.server.truncated.add("splash.img")
        with self.assertRaisesRegex(parts.DownloadError, "lost during"):
            self.download()
        self.server.statuses["splash.img"] = 403
        with self.assertRaisesRegex(parts.DownloadError, "403"):
            self.download()
        self.server.statuses["splash.img"] = 500
        with self.assertRaisesRegex(parts.DownloadError, "500"):
            self.download()
        del self.server.files["software.zip"]
        with self.assertRaisesRegex(parts.DownloadError, "404"):
            self.download("software.zip")
        self.assert_old(*parts.PART_NAMES)

    def test_timeout(self):
        import requests
        with mock.patch("requests.request", side_effect=requests.exceptions.ReadTimeout):
            with self.assertRaisesRegex(parts.ServerUnreachable, "in time"):
                self.download()
        self.assert_old("splash.img")

    def test_login_only_goes_to_our_server(self):
        other = self.start_server()
        other.protected = False
        other_url = f"http://127.0.0.1:{other.server_port}/splash.img"
        parts.download_file(other_url, self.path("splash.img"), GOOD, lambda *a: None)
        self.server.redirects["splash.img"] = other_url
        self.download()
        self.assertEqual([auth for _, _, auth in other.seen], [None, None])
        self.assertIsNotNone(self.server.seen[-1][2])
        for url in ("http://updates.simplephone.nl/x",
                    "https://updates.simplephone.nl.example.com/x",
                    "https://updates.simplephone.nl@example.com/x",
                    "https://updates.simplephone.nl:8443/x"):
            with mock.patch.object(parts, "BASE_URL", "https://updates.simplephone.nl"):
                self.assertIsNone(parts._auth_for(url, GOOD), url)

    def test_lookup_order_and_replacing(self):
        self.assertIsNone(parts.find_login())
        self.assertTrue(parts.save_login(BAD))
        self.assertTrue(parts.save_login(parts.Login("other", "x")))
        self.assertEqual(len(self.keyring.data), 1)
        self.assertEqual(parts.find_login().user, "other")
        os.environ[parts.ENV_USER] = GOOD.user
        self.assertEqual(parts.find_login().user, "other")  # both are needed
        os.environ[parts.ENV_PASS] = GOOD.password
        self.assertEqual(parts.find_login(), GOOD)
        self.assert_no_secrets(repr(GOOD))

    def test_update_check(self):
        for name in parts.PART_NAMES:
            self.download(name)
        self.server.seen.clear()
        self.assertEqual(parts.check_for_updates(self.dir, GOOD), ([], []))
        os.utime(self.path("splash.img"), (0, 0))  # server has a newer one
        self.server.files["recovery.img"] += b"x"  # other size
        os.remove(self.path("software.zip"))       # missing
        self.assertEqual(parts.check_for_updates(self.dir, GOOD),
                         (list(parts.PART_NAMES), []))
        del self.server.files["software.zip"]
        new, problems = parts.check_for_updates(self.dir, GOOD)
        self.assertEqual(new, ["splash.img", "recovery.img"])
        self.assertIn("404", problems[0])
        self.assertEqual(self.downloads_seen(), [])


class GuiTests(PartsTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.patch(main_gui, "UPDATE_FILES", parts.part_files())
        self.patch(main_gui.ROMInstallerGUI, "start_device_detector", lambda s: None)
        self.answers = []   # logins typed into the dialog; None = Cancel
        self.dialogs = []
        self.questions = []
        self.answer = QMessageBox.StandardButton.Yes

        def fake_exec(dialog):
            self.assertIs(QThread.currentThread(), self.app.thread())
            self.assertEqual(dialog.password_edit.echoMode(), QLineEdit.EchoMode.Password)
            self.dialogs.append(dialog.layout().itemAt(0).widget().text())
            login = self.answers.pop(0)
            if login is None:
                return QDialog.DialogCode.Rejected
            dialog.user_edit.setText(login.user)
            dialog.password_edit.setText(login.password)
            return QDialog.DialogCode.Accepted

        def fake_question(_parent, title, text, *_args):
            self.assertIs(QThread.currentThread(), self.app.thread())
            self.questions.append((title, text))
            return self.answer

        self.patch(main_gui.LoginDialog, "exec", fake_exec)
        self.patch(QMessageBox, "question", fake_question)
        self.information = mock.Mock()
        self.patch(QMessageBox, "information", self.information)

        with mock.patch.object(main_gui.ROMInstallerGUI, "start_update_check"):
            self.window = main_gui.ROMInstallerGUI()
        self.window.device_manager.download_dir = self.dir
        self.addCleanup(self.window.deleteLater)

    def wait(self):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self.app.processEvents()
            worker = self.window._download_worker
            if not self.window._worker_pool and not (worker and worker.isRunning()):
                self.app.processEvents()
                if (not self.window._worker_pool
                        and self.window.btn_update_files.isEnabled()):
                    self.assert_no_secrets(self.window.log_text.toPlainText())
                    return self.window.log_text.toPlainText()
            time.sleep(0.005)
        self.fail("the window is still busy")

    def update(self):
        self.window.on_update_files()
        return self.wait()

    def test_server_without_password(self):
        self.server.protected = False
        self.assertIn("All flash files updated", self.update())
        self.assertEqual(self.dialogs, [])
        self.assert_updated(*parts.PART_NAMES)

    def test_asks_and_stores_only_an_accepted_login(self):
        self.answers = [BAD, None]
        self.update()
        self.assertEqual(self.keyring.data, {})
        self.assertIn("requires", self.dialogs[0])
        self.assertIn("incorrect", self.dialogs[1])
        self.answers = [GOOD]
        self.assertIn("All flash files updated", self.update())
        self.assertEqual(parts.find_login(), GOOD)
        self.assert_updated(*parts.PART_NAMES)

    def test_rejected_stored_login_stops_everything(self):
        parts.save_login(BAD)
        self.answers = [None]
        self.assertIn("incorrect", self.update())
        self.assertEqual(self.downloads_seen(), ["splash.img"])  # no retry, no others
        self.assertEqual(parts.find_login(), BAD)
        self.assert_old(*parts.PART_NAMES)
        self.answers = [GOOD]
        self.update()
        self.assertEqual(parts.find_login(), GOOD)
        self.assert_updated(*parts.PART_NAMES)

    def test_other_errors_keep_login_and_files(self):
        parts.save_login(GOOD)
        del self.server.files["recovery.img"]
        self.server.truncated.add("software.zip")
        log = self.update()
        self.assertIn("404", log)
        self.assertIn("lost during", log)
        self.assertIn("Not all flash files", log)
        self.assertEqual(self.dialogs, [])
        self.assertEqual(parts.find_login(), GOOD)
        self.assert_updated("splash.img")
        self.assert_old("recovery.img", "software.zip")

    def test_change_login_button(self):
        parts.save_login(BAD)
        self.answer = QMessageBox.StandardButton.No
        self.answers = [GOOD]
        self.window.btn_change_login.click()
        self.wait()
        self.assertEqual(parts.find_login(), GOOD)
        self.assertEqual(self.downloads_seen(), [])
        self.server.protected = False
        self.window.btn_change_login.click()
        self.wait()
        self.information.assert_called_once()
        self.assertEqual(parts.find_login(), GOOD)

    def test_update_notification(self):
        parts.save_login(GOOD)
        self.answer = QMessageBox.StandardButton.No
        self.window.start_update_check()
        self.wait()
        self.assertEqual(self.questions[0][0], "New files available")
        self.assertEqual(self.downloads_seen(), [])
        self.answer = QMessageBox.StandardButton.Yes
        self.window.start_update_check()
        self.wait()
        self.assert_updated(*parts.PART_NAMES)
        self.questions.clear()
        self.window.start_update_check()
        self.assertIn("up to date", self.wait())
        self.assertEqual(self.questions, [])

    def test_update_check_never_gets_in_the_way(self):
        self.window.start_update_check()
        self.assertIn("Change Download Login", self.wait())
        self.server.shutdown()
        self.server.server_close()
        self.window.start_update_check()
        self.assertIn("Could not check", self.wait())
        self.assertEqual((self.dialogs, self.questions), ([], []))


class InstallerTests(PartsTestCase):
    def run_installer(self, inputs, passwords=()):
        """Run installer.py for real, with adb and fastboot replaced."""
        self.commands = []
        out = io.StringIO()

        def check_output(cmd, **_kwargs):
            self.commands.append(cmd)
            return b"List of devices attached\nABC\tdevice\n"

        def run(cmd, **_kwargs):
            self.commands.append(cmd)
            return mock.Mock(returncode=0)

        code = 0
        cwd = os.getcwd()
        os.chdir(os.path.dirname(self.dir))
        try:
            with mock.patch("builtins.input", side_effect=list(inputs)), \
                    mock.patch("getpass.getpass", side_effect=list(passwords)), \
                    mock.patch("subprocess.run", run), \
                    mock.patch("subprocess.check_output", check_output), \
                    contextlib.redirect_stdout(out):
                runpy.run_path(os.path.join(ROOT, "installer.py"), run_name="__main__")
        except SystemExit as exc:
            code = exc.code
        finally:
            os.chdir(cwd)
        self.assert_no_secrets(out.getvalue())
        return code, out.getvalue()

    def test_good_login_then_flashes(self):
        code, out = self.run_installer(
            ["1", BAD.user, GOOD.user, "", "", "", ""], [BAD.password, GOOD.password])
        self.assertEqual(code, 0, out)
        self.assertIn("incorrect", out)
        self.assertEqual(parts.find_login(), GOOD)
        self.assert_updated(*parts.PART_NAMES)
        self.assertTrue(any("sideload" in c for c in self.commands))

    def test_rejected_stored_login(self):
        parts.save_login(BAD)
        code, out = self.run_installer(["1", ""])
        self.assertEqual((code, self.commands), (1, []))
        self.assertIn("incorrect", out)
        self.assertEqual(self.downloads_seen(), ["splash.img"])
        self.assert_old(*parts.PART_NAMES)

    def test_failed_download_never_flashes(self):
        parts.save_login(GOOD)
        for break_it, message in (
                (lambda: self.server.truncated.add("recovery.img"), "lost during"),
                (lambda: self.server.files.pop("recovery.img"), "404")):
            break_it()
            code, out = self.run_installer(["1"])
            self.assertEqual((code, self.commands), (1, []))
            self.assertIn(message, out)
            self.assert_old("recovery.img", "software.zip")
            self.assertEqual(parts.find_login(), GOOD)

    def test_server_without_password(self):
        self.server.protected = False
        code, out = self.run_installer(["1", "", "", "", ""])
        self.assertEqual(code, 0, out)
        self.assertIn("NEW FILES AVAILABLE", out)
        self.assert_updated(*parts.PART_NAMES)


if __name__ == "__main__":
    unittest.main()
