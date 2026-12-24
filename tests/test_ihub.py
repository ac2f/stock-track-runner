"""ihub uyumu: durum bildirimi, duzgun durma, denemede gercek sunucuya baglanmama."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, SRC)

import runner as R  # noqa: E402


class FakeService:
    def iyi(self, message):
        self.last = ("iyi", message)

    def dikkat(self, message):
        self.last = ("dikkat", message)


class ReportTest(unittest.TestCase):
    def check(self, expected, **status):
        service = FakeService()
        R.report(service, status)
        self.assertEqual(service.last[0], expected, service.last)

    def test_states(self):
        self.check("iyi", connected=True, shopName="Merkez")
        self.check("dikkat", connected=False)
        self.check("dikkat", connected=True, error="Anahtar yok")
        self.check("dikkat", connected=True, dayRootWarning="gun klasoru kapali")
        self.check("iyi", connected=True, note="dukkan kapali")
        self.check("dikkat", connected=True, shops=[{"connected": True}, {"connected": False}])


class ProcessTest(unittest.TestCase):
    def test_status_second_copy_and_clean_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, state = os.path.join(tmp, "app"), os.path.join(tmp, "durum")
            shutil.copytree(SRC, app)
            env = dict(os.environ, IHUB_YALITILMIS="1", IHUB_DURUM_DIZINI=state, IHUB_BASLATMA_NO="deneme-1")
            command = [sys.executable, os.path.join(app, "runner.py")]
            p = subprocess.Popen(command, env=env)
            try:
                status = {}
                deadline = time.time() + 20
                while status.get("durum") != "dikkat" and time.time() < deadline:
                    time.sleep(0.2)
                    try:
                        with open(os.path.join(state, "durum.json"), encoding="utf-8") as f:
                            status = json.load(f)
                    except (OSError, ValueError):
                        pass
                # Eklenti ayari okunmadigi icin anahtar yok: aga cikilmadi.
                self.assertIn("Anahtar yok", status.get("mesaj", ""))
                self.assertEqual(subprocess.run(command, env=env, timeout=20).returncode, 75)
                with open(os.path.join(state, "dur.istek"), "w", encoding="utf-8") as f:
                    f.write("deneme-1")
                self.assertEqual(p.wait(10), 0)
            finally:
                p.kill()
                p.wait()


if __name__ == "__main__":
    unittest.main()
