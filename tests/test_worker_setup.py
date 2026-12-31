import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cache import Cache
from worker_setup import TASK_NAMESPACE, atomic_write, scheduled_task_xml, validate_url


class WorkerSetupTest(unittest.TestCase):
    def test_windows_task_preserves_paths_and_runs_as_current_user(self):
        script = Path("NAS Projects") / "计算端" / "worker_setup.py"
        python = Path("User Name") / "venv" / "Scripts" / "pythonw.exe"
        sid = "S-1-5-21-123-456-789-1001"
        root = ET.fromstring(scheduled_task_xml(python, script, sid))
        ns = {"t": TASK_NAMESPACE}
        self.assertEqual(root.findtext(".//t:Command", namespaces=ns), str(python))
        self.assertEqual(root.findtext(".//t:Arguments", namespaces=ns), f'"{script}" run --background')
        self.assertEqual(root.findtext(".//t:WorkingDirectory", namespaces=ns), str(script.parent))
        self.assertEqual(root.findtext(".//t:LogonTrigger/t:UserId", namespaces=ns), sid)
        self.assertEqual(root.findtext(".//t:LogonType", namespaces=ns), "InteractiveToken")

    def test_cache_lock_rejects_second_worker_and_can_be_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Cache(directory, 1024)
            with cache.exclusive():
                with self.assertRaises(OSError), cache.exclusive():
                    self.fail("Two workers acquired the same cache lock")
            with cache.exclusive():
                self.assertTrue((Path(directory) / ".worker.lock").exists())

    def test_installer_config_is_private_and_replaced_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "worker.json"
            atomic_write(destination, b"old")
            atomic_write(destination, b"updated")
            self.assertEqual(destination.read_bytes(), b"updated")
            if os.name != "nt":
                self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def test_url_requires_http_origin(self):
        self.assertEqual(validate_url("https://nas.local:8091/media/"), "https://nas.local:8091/media")
        for value in ("file:///tmp/test", "http://", "http://user:secret@nas.local", "http://nas:wrong"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_url(value)
