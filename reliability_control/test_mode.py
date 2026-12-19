import json, subprocess, sys, tempfile, unittest
from pathlib import Path
HERE = Path(__file__).resolve().parent

class ModeTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        for f in ("mode.py",):
            Path(self.dir, f).write_text((HERE / f).read_text())
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "mode.py", *args], cwd=self.dir, capture_output=True, text=True)
    def test_default_smart(self):
        self.assertEqual(json.loads(self.run_cli("get").stdout)["mode"], "smart")
    def test_three_modes_and_log(self):
        for m in ("forced", "off", "smart"):
            self.assertEqual(self.run_cli("set", m, "test").returncode, 0)
            self.assertEqual(json.loads(self.run_cli("get").stdout)["mode"], m)
        lines = Path(self.dir, "mode-log.jsonl").read_text().strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(json.loads(lines[0])["to"], "forced")
    def test_invalid_rejected(self):
        r = self.run_cli("set", "bogus")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(json.loads(self.run_cli("get").stdout)["mode"], "smart")
    def test_corrupt_fallback(self):
        Path(self.dir, "mode.json").write_text("not json")
        self.assertEqual(json.loads(self.run_cli("get").stdout)["mode"], "smart")
    def test_persistence_new_process(self):
        self.run_cli("set", "forced", "test")
        self.assertEqual(json.loads(self.run_cli("get").stdout)["mode"], "forced")

if __name__ == "__main__":
    unittest.main()
