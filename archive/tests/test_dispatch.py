import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "dispatch", Path(__file__).resolve().parents[2] / "deploy/dispatch.py"
)
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)


class Dispatch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.files = {k: self.root / (k + ".gz") for k in d.PACKETS}
        self.enter_patch(patch.multiple(d, STATE=self.root, PACKETS=self.files))
        self.api = self.enter_patch(
            patch.object(d, "api", return_value={"workflow_run_id": 11})
        )
        self.ack = self.enter_patch(patch.object(d, "acknowledge"))

    def enter_patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def test_empty_and_packet(self):
        for kind, f in self.files.items():
            self.api.reset_mock()
            d.tick(kind)
            self.api.assert_not_called()
            f.write_bytes(b"sealed")
            d.tick(kind)
            d.tick(kind)
            self.api.assert_called_once_with(
                f"workflows/{kind}-delta.yml/dispatches",
                dict(ref="main", inputs={"draft_test": False, "verify_only": False}),
            )
            self.ack.side_effect = lambda *_: f.unlink()
            d.tick(kind)
            self.assertFalse((self.root / (kind + ".json")).exists())
            self.ack.side_effect = None

    def test_failure_and_retry(self):
        self.files["archive"].write_bytes(b"first")
        self.api.side_effect = OSError
        with self.assertRaises(OSError):
            d.tick("archive")
        self.assertFalse((self.root / "archive.json").exists())
        self.api.side_effect = None
        with patch.object(d.time, "time", return_value=100):
            d.tick("archive")
        with patch.object(d.time, "time", return_value=1100):
            self.api.return_value = {"status": "in_progress"}
            d.tick("archive")
            self.api.assert_called_with("runs/11")
            self.api.return_value = {"status": "completed"}
            d.tick("archive")
            self.assertEqual(
                self.api.call_args.args[0], "workflows/archive-delta.yml/dispatches"
            )

    def test_asr_ack_and_next_packet(self):
        f = self.files["asr"]
        f.write_bytes(b"one")
        d.tick("asr")

        def replace(*_):
            tmp = self.root / "two"
            tmp.write_bytes(b"two")
            tmp.replace(f)

        self.ack.side_effect = replace
        d.tick("asr")
        self.assertEqual(self.api.call_count, 2)

    def test_probe_is_draft_only(self):
        d.dispatch("asr", True)
        self.assertEqual(
            self.api.call_args.args[1]["inputs"],
            dict(verify_only=True, draft_test=True),
        )
