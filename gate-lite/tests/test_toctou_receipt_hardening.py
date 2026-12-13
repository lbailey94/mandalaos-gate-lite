"""Adversarial workspace hashing and fail-closed receipt checks."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from continuity_receipt import keys  # noqa: E402
from gate_lite.orchestrator import (  # noqa: E402
    Orchestrator,
    ReceiptRejected,
    WorkspaceHashError,
    tree_hash,
)


def make_orchestrator(state: Path) -> tuple[Orchestrator, str]:
    agent_did, _ = keys.generate(keys.deterministic_seed("dogfood-agent"))
    gate_did, gate_key = keys.generate(keys.deterministic_seed("gate-test"))
    orch = Orchestrator(state, gate_id="gate-test", gate_key=gate_key, gate_did=gate_did)
    orch.add_tenant("dogfood", [agent_did])
    return orch, agent_did


class TestWorkspaceHashHardening(unittest.TestCase):
    def test_symlink_escape_is_refused_without_following(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = Path("/etc/passwd")
            self.assertTrue(outside.is_file())
            (root / "kept.txt").write_text("inside", encoding="utf-8")
            (root / "escape").symlink_to(outside)
            with self.assertRaises(WorkspaceHashError) as caught:
                tree_hash(root)
            self.assertIn("outside workspace root", str(caught.exception))
            self.assertIn("escape", str(caught.exception))

    def test_symlink_inside_workspace_is_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "real.txt"
            target.write_text("payload", encoding="utf-8")
            (root / "alias.txt").symlink_to(target)
            with self.assertRaises(WorkspaceHashError) as caught:
                tree_hash(root)
            self.assertIn("inside workspace", str(caught.exception))

    def test_file_digest_order_is_stable_across_write_order_and_renames(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first"
            second = Path(tmp) / "second"
            for directory, names in ((first, ("b.txt", "a.txt")), (second, ("a.txt", "b.txt"))):
                directory.mkdir()
                for name in names:
                    (directory / name).write_text(name, encoding="utf-8")
            self.assertEqual(tree_hash(first), tree_hash(second))
            (first / "a.txt").rename(first / "m.txt")
            renamed = tree_hash(first)
            self.assertNotEqual(renamed, tree_hash(second))
            self.assertEqual(renamed, tree_hash(first))

    def test_unreadable_entry_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hidden = root / "hidden.txt"
            hidden.write_text("secret", encoding="utf-8")
            (root / "visible.txt").write_text("ok", encoding="utf-8")
            hidden.chmod(0)
            if os.access(hidden, os.R_OK):
                real_open = os.open

                def denied(path, flags, *args, **kwargs):
                    if Path(path) == hidden:
                        raise PermissionError(13, "Permission denied", str(path))
                    return real_open(path, flags, *args, **kwargs)

                with patch("gate_lite.orchestrator.os.open", denied):
                    with self.assertRaises(WorkspaceHashError) as caught:
                        tree_hash(root)
            else:
                with self.assertRaises(WorkspaceHashError) as caught:
                    tree_hash(root)
            self.assertIn("unreadable workspace entry: hidden.txt", str(caught.exception))


class TestReceiptFailClosed(unittest.TestCase):
    def _terminated_bundle(self, orch: Orchestrator, agent: str) -> tuple[str, Path]:
        issued = orch.pass_("dogfood", agent, minutes=10)
        orch.exec_("dogfood", issued["slot_id"], "echo ok", token=issued["token"])
        terminated = orch.terminate("dogfood", issued["slot_id"])
        task_id = terminated["task_id"]
        return task_id, orch.receipts_dir / f"{task_id}.json"

    def test_honest_receipt_verdict_is_trusted(self):
        with tempfile.TemporaryDirectory() as tmp:
            orch, agent = make_orchestrator(Path(tmp))
            task_id, _path = self._terminated_bundle(orch, agent)
            verdict = orch.receipt_verdict(task_id)
            self.assertEqual(verdict["verdict"], "TRUSTED")

    def test_tampered_signature_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            orch, agent = make_orchestrator(Path(tmp))
            task_id, path = self._terminated_bundle(orch, agent)
            bundle = json.loads(path.read_text(encoding="utf-8"))
            bundle["receipts"][-1]["sig"]["value"] = "A" * 40
            path.write_text(json.dumps(bundle), encoding="utf-8")
            with self.assertRaises(ReceiptRejected) as caught:
                orch.receipt_verdict(task_id)
            self.assertIn("bad_signature", caught.exception.codes)
            self.assertNotEqual(caught.exception.verdict, "TRUSTED")

    def test_digest_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            orch, agent = make_orchestrator(Path(tmp))
            task_id, path = self._terminated_bundle(orch, agent)
            bundle = json.loads(path.read_text(encoding="utf-8"))
            bundle["receipts"][1]["prev"] = "sha256:" + "ab" * 32
            path.write_text(json.dumps(bundle), encoding="utf-8")
            with self.assertRaises(ReceiptRejected) as caught:
                orch.receipt_verdict(task_id)
            self.assertIn("digest_mismatch", caught.exception.codes)
            self.assertNotEqual(caught.exception.verdict, "TRUSTED")


if __name__ == "__main__":
    unittest.main()
