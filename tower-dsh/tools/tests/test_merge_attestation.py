"""PILOT-080: 081+ verified envelopes must attest how their merge happened.

077/078/079 merged directly with an out-of-band ``gh pr merge --admin``; the
ledger only recorded ``recovered=true`` and no ``admin`` fact, so the tower
could not tell an audited merge from a bypass.  This file pins the reading
side of the fix:

* an 081+ envelope that reaches ``POST_MERGE_VERIFIED`` must carry a ``MERGE``
  fact attesting ``admin=true`` (audited state-only ``--admin``) or
  ``owner_approved=true`` (PILOT-076 owner gate); otherwise ``state-verify``
  reports ``merge_unattested`` drift;
* 080 and earlier are the bootstrap: their out-of-band recovered merges keep
  replaying clean;
* an explicit ``admin=false`` is not an attestation.

Each test builds a throw-away tower under the runner's ``TMP`` sandbox; the
ledger chain is written through ``tower_envelope.append_supervision_ledger``,
so every event is hash-chained exactly like the real tower.

Run from the tower root (``tower-dsh``)::

    python -B -m unittest tools.tests.test_merge_attestation -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import tower_envelope  # noqa: E402  (needs TOOLS_DIR on sys.path)

TCLI = TOOLS_DIR / "towerctl.py"
TOWER = "tower-dsh"
BASE = "main"
FIXED = "2026-11-30T00:00:00+08:00"
SUPERVISOR = "sup-attest"
MERGE_COMMIT = "a" * 40
IMPL_HEAD = "b" * 40
ENVELOPE_HEAD = "c" * 40


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class MergeAttestationCase(unittest.TestCase):
    """A minimal tower with one verified envelope and a hash-chained ledger."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(
            prefix="towerctl-attest-", ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name) / TOWER
        for directory in ("ledger", "primary", "state",
                          "supervision/envelopes"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        for name in ("primary.jsonl", "supervision.jsonl"):
            (self.root / "ledger" / name).write_text("", encoding="utf-8")
        self.write_tower_state()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- fixture ---------------------------------------------------------
    def write_tower_state(self) -> None:
        write_json(self.root / "primary" / "CURRENT_STATE.json", {
            "schema": "tower/current-state@1", "tower_id": TOWER,
            "role": "primary", "phase": "TEST", "owner": {"name": "mac"},
            "primary": {"id": "ctl-attest"}})
        write_json(self.root / "supervision" / "CURRENT_STATE.json", {
            "schema": "tower/supervision-state@1", "tower_id": TOWER,
            "role": "supervision", "phase": "TEST",
            "supervisor": {"id": SUPERVISOR}})
        write_json(self.root / "primary" / "TASK_BOARD.json",
                   {"schema": "tower/task-board@1", "tasks": []})
        write_json(self.root / "supervision" / "MERGE_QUEUE.json",
                   {"schema": "tower/merge-queue@1", "entries": []})

    def identity(self, card: str) -> tuple[str, str]:
        return f"ENV-PILOT-{card}", f"PILOT-{card}"

    def write_envelope(self, card: str) -> str:
        envelope_id, task = self.identity(card)
        write_json(self.root / "supervision" / "envelopes"
                   / f"{envelope_id}.json", {
                       "schema": "tower/merge-envelope@1",
                       "envelope_id": envelope_id, "task": task,
                       "repository": "..", "branch": "feature/attest",
                       "base": BASE,
                       "envelope_path": f"merge-envelopes/{envelope_id}.json",
                       "implementation_head_sha": IMPL_HEAD,
                       "envelope_head_sha": ENVELOPE_HEAD,
                       "base_side": False, "tests_baseline": 1,
                       "status": "POST_MERGE_VERIFIED",
                       "merge_commit": MERGE_COMMIT})
        write_json(self.root / "supervision" / "MERGE_QUEUE.json", {
            "schema": "tower/merge-queue@1", "entries": [{
                "envelope_id": envelope_id, "task": task,
                "branch": "feature/attest", "base": BASE,
                "status": "POST_MERGE_VERIFIED", "added_at": FIXED,
                "merge_commit": MERGE_COMMIT}]})
        return envelope_id

    def append(self, event_type: str, envelope_id: str, **payload) -> dict:
        payload.setdefault("envelope", envelope_id)
        return tower_envelope.append_supervision_ledger(
            self.root, event_type, "supervision", payload)

    def verified_out_of_band(self, card: str, **attestation) -> str:
        """The 077-079 shape: blocked, then recovered without an admin fact."""
        envelope_id, task = self.identity(card)
        self.write_envelope(card)
        self.append("ENVELOPE_NEW", envelope_id, task=task, head=IMPL_HEAD)
        self.append("QUEUE_ADD", envelope_id, task=task)
        self.append("MERGE_START", envelope_id, supervisor=SUPERVISOR)
        self.append("MERGE_BLOCKED", envelope_id, reason="checks")
        self.append("MERGE", envelope_id, merge_commit=MERGE_COMMIT,
                    recovered=True, **attestation)
        self.append("POST_MERGE_VERIFIED", envelope_id, tests_count=1)
        return envelope_id

    # -- commands and accessors -----------------------------------------
    def state_verify(self) -> tuple[subprocess.CompletedProcess, dict]:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        cp = subprocess.run(
            [sys.executable, "-B", str(TCLI), "--root", str(self.root),
             "state-verify"],
            capture_output=True, text=True, encoding="utf-8", env=env,
            timeout=120)
        return cp, json.loads(cp.stdout)

    def drift_kinds(self, payload: dict) -> list[str]:
        return sorted(item["kind"] for item in payload["drift"])

    def merge_payload(self, envelope_id: str) -> dict:
        rows = [json.loads(line) for line in
                (self.root / "ledger" / "supervision.jsonl")
                .read_text(encoding="utf-8").splitlines() if line.strip()]
        return next(row["payload"] for row in rows
                    if row.get("type") == "MERGE"
                    and row["payload"].get("envelope") == envelope_id)

    # -- 1. 080 is the bootstrap: an out-of-band recovery does not drift --
    def test_080_out_of_band_recovery_is_bootstrap(self) -> None:
        envelope_id = self.verified_out_of_band("080")

        cp, payload = self.state_verify()

        self.assertEqual(cp.returncode, 0, msg=cp.stdout + cp.stderr)
        self.assertEqual(payload["drift"], [])
        self.assertNotIn("admin", self.merge_payload(envelope_id))

    # -- 2. the same shape on 081 is merge_unattested --------------------
    def test_081_out_of_band_recovery_is_merge_unattested(self) -> None:
        envelope_id = self.verified_out_of_band("081")

        cp, payload = self.state_verify()

        self.assertEqual(cp.returncode, 2, msg=cp.stdout)
        self.assertEqual(self.drift_kinds(payload), ["merge_unattested"])
        row = payload["drift"][0]
        self.assertEqual(row["target"], envelope_id)
        self.assertIn("admin=true", row["expected"])
        self.assertIn("owner_approved=true", row["expected"])
        self.assertEqual(row["actual"], "unattested")

    # -- 3. admin=true attests an audited --admin merge ------------------
    def test_081_admin_attested_merge_passes(self) -> None:
        self.verified_out_of_band("081", admin=True)

        cp, payload = self.state_verify()

        self.assertEqual(cp.returncode, 0, msg=cp.stdout + cp.stderr)
        self.assertEqual(payload["drift"], [])

    # -- 4. owner_approved=true attests the 077+ owner gate --------------
    def test_081_owner_approved_attested_merge_passes(self) -> None:
        self.verified_out_of_band("081", owner_approved=True)

        cp, payload = self.state_verify()

        self.assertEqual(cp.returncode, 0, msg=cp.stdout + cp.stderr)
        self.assertEqual(payload["drift"], [])

    # -- 5. an explicit negative fact is not an attestation --------------
    def test_081_explicit_admin_false_is_unattested(self) -> None:
        envelope_id = self.verified_out_of_band("081", admin=False)

        cp, payload = self.state_verify()

        self.assertEqual(cp.returncode, 2, msg=cp.stdout)
        self.assertEqual(self.drift_kinds(payload), ["merge_unattested"])
        self.assertEqual(payload["drift"][0]["target"], envelope_id)


if __name__ == "__main__":
    unittest.main()
