"""PILOT-080: a base that moves while the checks run blocks the PR merge.

External review (P0-2): the base-ahead decision -- and the ``--admin`` audit it
produces -- used to be computed once in the preflight, up to ``--check-timeout``
(900s) before ``gh pr merge --admin``.  ``--match-head-commit`` pins the pull
request head but not the base, so a base that advanced during that window was
merged on a stale audit.  This file pins the fix:

* ``pr_remote_merge`` re-fetches ``origin/<base>`` after the checks and before
  ``gh pr merge``, compares it with the preflight ``base_tip``, and raises
  ``MergeBlocked("base-toctou")`` when it moved -- exit 2, ``MERGE_BLOCKED``,
  zero ``MERGE`` events, zero ``remote_merged``, no ``gh pr merge``;
* the preflight records ``base_tip`` even when the base did not advance, and a
  tip it cannot resolve refuses the PR merge outright (exit 2, zero writes);
* the re-check fails closed when either tip is empty (``base-unresolved``), so
  a transport failure on either side can never be read as "unchanged"; only a
  base ref the remote proves absent (``ref-absent``) is a resolved state, and
  absent -> present during the checks is still a base move;
* a successful PR merge records ``admin`` / ``base_tip`` / ``owner_approved`` in
  the ``MERGE`` payload (the owner gate's pass sets ``owner_approved``).

The fixture is a throw-away repository plus a bare ``origin`` under the
runner's ``TMP`` sandbox and an offline ``gh`` stub injected through
``TOWERCTL_GH``; the stub can advance the bare ``origin``'s ``main`` (or break
it away) from inside ``pr checks``, which is exactly the race the gate exists
for.

Run from the tower root (``tower-dsh``)::

    python -B -m unittest tools.tests.test_admin_toctou -v
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1]
TCLI = TOOLS_DIR / "towerctl.py"
TASK = "PILOT-081"
ENVELOPE = "ENV-PILOT-081"
BASE = "main"
BRANCH = "feature/toctou"
ENVELOPE_REL = f"merge-envelopes/{ENVELOPE}.json"
FIXED = "2026-11-30T00:00:00+08:00"
PR_URL = "https://example.invalid/pull/80"
OWNER_LOGIN = "mac-gh"
PRIMARY_LOGIN = "ctl-gh"
AUTHOR_LOGIN = "dev-gh"
SUPERVISOR = "sup-toctou"

GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "Tower Test",
    "GIT_AUTHOR_EMAIL": "tower@example.invalid",
    "GIT_COMMITTER_NAME": "Tower Test",
    "GIT_COMMITTER_EMAIL": "tower@example.invalid",
}

# The offline ``gh`` stub.  ``pr checks`` publishes a staged commit as the bare
# origin's ``main`` (once, guarded by a marker file), which reproduces "the base
# advanced while the checks were running"; ``pr merge`` then advances ``main`` to
# the envelope head so the follow-up fast-forward has somewhere real to go.
GH_STUB = '''"""Offline ``gh`` stub for test_admin_toctou.py."""
import json
import os
import subprocess
import sys


def remember(argv):
    path = os.environ.get("AT_GH_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(argv) + "\\n")


def publish_main(sha):
    origin = os.environ.get("AT_ORIGIN")
    if not origin or not sha:
        return
    subprocess.run(["git", "--git-dir", origin, "update-ref",
                    "refs/heads/main", sha], check=True, capture_output=True)


def move_base_once():
    marker = os.environ.get("AT_MOVE_MARKER")
    move_to = os.environ.get("AT_MOVE_BASE")
    if not marker or not move_to or os.path.exists(marker):
        return
    publish_main(move_to)
    with open(marker, "w", encoding="utf-8") as handle:
        handle.write(move_to)


def break_origin_once():
    """Rename the bare origin away, so the next fetch is a transport failure."""
    marker = os.environ.get("AT_BREAK_MARKER")
    origin = os.environ.get("AT_BREAK_ORIGIN")
    if not marker or not origin or os.path.exists(marker):
        return
    os.rename(origin, origin + ".gone")
    with open(marker, "w", encoding="utf-8") as handle:
        handle.write("gone")


def approval():
    return {"number": 80, "url": os.environ.get("AT_PR_URL", ""),
            "author": {"login": "dev-gh"},
            "reviews": [{"author": {"login": "mac-gh"}, "state": "APPROVED"}]}


def main(argv):
    remember(argv)
    if argv[:2] == ["auth", "status"]:
        print("Logged in to github.com account mac-gh")
        return 0
    if argv[:2] == ["pr", "create"]:
        print(os.environ.get("AT_PR_URL", ""))
        return 0
    if argv[:2] == ["pr", "view"]:
        print(json.dumps(approval()))
        return 0
    if argv[:2] == ["pr", "checks"]:
        move_base_once()
        break_origin_once()
        return 0
    if argv[:2] == ["pr", "merge"]:
        publish_main(os.environ.get("AT_BRANCH_SHA"))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class AdminToctouCase(unittest.TestCase):
    """A real ``merge --mode pr`` flow against a local bare origin."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(
            prefix="towerctl-toctou-", ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "tower"
        self.repo = self.root / "pilot" / "repo"
        self.origin = self.tmp / "origin.git"
        self.stub = self.tmp / "gh_stub.py"
        self.log = self.tmp / "gh-argv.jsonl"
        self.marker = self.tmp / "base-moved"
        self.stub.write_text(GH_STUB, encoding="utf-8")
        for directory in ("primary", "supervision/envelopes", "ledger", "tasks"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        self.init_repo()
        self.write_state()
        self.promote()
        self.write_envelope()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- fixture ---------------------------------------------------------
    def write_state(self) -> None:
        write_json(self.root / "primary" / "CURRENT_STATE.json", {
            "schema": "tower/current-state@1", "role": "primary",
            "primary": {"id": "ctl-toctou"}, "owner": {"name": "mac"},
            "phase": "TEST"})
        write_json(self.root / "supervision" / "CURRENT_STATE.json", {
            "schema": "tower/supervision-state@1", "role": "supervision",
            "phase": "TEST", "supervisor": {"id": SUPERVISOR}})
        write_json(self.root / "primary" / "TASK_BOARD.json",
                   {"schema": "tower/task-board@1", "tasks": []})
        write_json(self.root / "shared" / "AUTHORITY_MODEL.json", {
            "schema": "tower/authority-model@1",
            "roles": {"owner": {"name": "mac",
                                "github_login": OWNER_LOGIN},
                      "primary_control_tower": {"github_login": PRIMARY_LOGIN}}})
        for name in ("primary.jsonl", "supervision.jsonl"):
            (self.root / "ledger" / name).write_text("", encoding="utf-8")
        evidence = self.root / "tasks" / TASK / "evidence" / "proof.txt"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("toctou proof\n", encoding="utf-8")
        write_json(self.root / "tasks" / TASK / "record.json", {
            "schema": "tower/task@1", "id": TASK, "title": "base toctou",
            "status": "delivered", "authority": "workspace_write",
            "scope": ["admin toctou"],
            "allowed_paths": ["tools/tower_merge.py"],
            "forbidden": ["merge"], "acceptance": ["tests pass"],
            "depends_on": [], "worktree": f"pilot/worktrees/{TASK}",
            "executor": "exec-toctou",
            "dispatch": {"executor": "exec-toctou",
                         "worktree": f"pilot/worktrees/{TASK}",
                         "base_sha": self.base_sha, "at": FIXED},
            "evidence": [{
                "id": "E-001",
                "path": f"tasks/{TASK}/evidence/proof.txt",
                "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                "bytes": evidence.stat().st_size,
                "at": FIXED}],
            "review": None, "decision": None, "closeout": None,
            "created_at": FIXED, "updated_at": FIXED, "next": ""})

    def promote(self) -> None:
        """Bind the implementation head to a PASS review, then accept (058+)."""
        env = {**os.environ, **GIT_IDENTITY}
        env["PYTHONIOENCODING"] = "utf-8"
        for argv in (["checkback", "--task", TASK, "--reviewer", "rev-toctou",
                      "--verdict", "PASS", "--head", self.impl_sha,
                      "--base", self.base_sha],
                     ["acceptance-add", "--task", TASK, "--id", "A-01",
                      "--kind", "auto", "--status", "passed"],
                     ["accept", "--task", TASK, "--decision", "D-081"]):
            cp = subprocess.run(
                [sys.executable, "-B", str(TCLI), "--root", str(self.root), *argv],
                capture_output=True, text=True, encoding="utf-8", env=env,
                timeout=120)
            self.assertEqual(cp.returncode, 0, msg=cp.stdout + cp.stderr)

    def git(self, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, **GIT_IDENTITY}
        cp = subprocess.run(["git", "-C", str(self.repo), *args],
                            capture_output=True, text=True, encoding="utf-8",
                            env=env)
        if cp.returncode != 0:
            raise AssertionError(f"git {args}: {cp.stdout}{cp.stderr}")
        return cp

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("-c", "commit.gpgsign=false", "commit", "-m", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def init_repo(self) -> None:
        bare = subprocess.run(["git", "init", "--bare", str(self.origin)],
                              capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(bare.returncode, 0, msg=bare.stderr)
        self.repo.mkdir(parents=True)
        self.git("init")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        smoke = self.repo / "tests" / "test_smoke.py"
        smoke.parent.mkdir()
        smoke.write_text(
            "import unittest\n\n\nclass SmokeTest(unittest.TestCase):\n"
            "    def test_smoke(self):\n        self.assertTrue(True)\n",
            encoding="utf-8")
        self.base_sha = self.commit("base")
        self.git("checkout", "-b", BRANCH)
        (self.repo / "feature.txt").write_text("implementation\n", encoding="utf-8")
        self.impl_sha = self.commit("implementation")
        write_json(self.repo / ENVELOPE_REL, {"envelope_id": ENVELOPE})
        self.env_sha = self.commit("envelope")
        self.git("checkout", BASE)
        self.git("remote", "add", "origin", str(self.origin).replace("\\", "/"))
        self.git("push", "origin", BASE)

    def write_envelope(self) -> None:
        write_json(self.root / "supervision" / "envelopes" / f"{ENVELOPE}.json", {
            "schema": "tower/merge-envelope@1", "envelope_id": ENVELOPE,
            "task": TASK, "repository": "pilot/repo", "branch": BRANCH,
            "base": BASE, "envelope_path": ENVELOPE_REL,
            "implementation_head_sha": self.impl_sha,
            "envelope_head_sha": self.env_sha, "status": "DRAFT"})
        write_json(self.root / "supervision" / "MERGE_QUEUE.json", {
            "schema": "tower/merge-queue@1", "updated_at": FIXED,
            "entries": [{"envelope_id": ENVELOPE, "task": TASK,
                         "branch": BRANCH, "base": BASE, "status": "WAITING",
                         "added_at": FIXED}]})

    def stage_base_move(self) -> str:
        """A base commit visible to the bare origin, but not on ``main`` yet."""
        self.git("checkout", "-b", "base-move")
        (self.repo / "base-move.txt").write_text("moved during checks\n",
                                                 encoding="utf-8")
        moved = self.commit("base moved during checks")
        self.git("push", "origin", "base-move")
        self.git("checkout", BASE)
        return moved

    def point_origin_at(self, target: Path) -> None:
        """Make every ``origin`` operation a transport failure."""
        self.git("remote", "set-url", "origin", str(target).replace("\\", "/"))

    def delete_origin_base(self) -> None:
        cp = subprocess.run(
            ["git", "--git-dir", str(self.origin), "update-ref", "-d",
             f"refs/heads/{BASE}"],
            capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(cp.returncode, 0, msg=cp.stderr)

    # -- commands and state ----------------------------------------------
    def run_merge(self, *extra: str, move_base: str | None = None,
                  break_origin: bool = False) -> subprocess.CompletedProcess:
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("AT_")}
        env.update(GIT_IDENTITY)
        env["PYTHONIOENCODING"] = "utf-8"
        env.update({
            "TOWERCTL_GH": f"{sys.executable} {self.stub}",
            "AT_GH_LOG": str(self.log),
            "AT_PR_URL": PR_URL,
            "AT_ORIGIN": str(self.origin).replace("\\", "/"),
            "AT_BRANCH_SHA": self.env_sha,
            "AT_MOVE_MARKER": str(self.marker),
        })
        if move_base is not None:
            env["AT_MOVE_BASE"] = move_base
        if break_origin:
            env["AT_BREAK_ORIGIN"] = str(self.origin)
            env["AT_BREAK_MARKER"] = str(self.tmp / "origin-gone")
        return subprocess.run(
            [sys.executable, "-B", str(TCLI), "--root", str(self.root),
             "merge", "--envelope", ENVELOPE, "--role", "supervisor",
             "--supervisor", SUPERVISOR, "--mode", "pr", *extra],
            capture_output=True, text=True, encoding="utf-8", env=env,
            timeout=180)

    def envelope(self) -> dict:
        return read_json(self.root / "supervision" / "envelopes"
                         / f"{ENVELOPE}.json")

    def entry(self) -> dict:
        queue = read_json(self.root / "supervision" / "MERGE_QUEUE.json")
        return next(item for item in queue["entries"]
                    if item["envelope_id"] == ENVELOPE)

    def events(self, event_type: str | None = None) -> list[dict]:
        path = self.root / "ledger" / "supervision.jsonl"
        rows = [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [row for row in rows
                if event_type is None or row.get("type") == event_type]

    def merge_payload(self) -> dict:
        return self.events("MERGE")[-1]["payload"]

    def merge_argv(self) -> list[str]:
        return next(call for call in self.gh_calls() if call[:2] == ["pr", "merge"])

    def gh_calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in
                self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def merge_ledger(self) -> list[dict]:
        path = self.root / "supervision" / "registries" / "merge-ledger.json"
        if not path.exists():
            return []
        return read_json(path).get("entries", [])

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").stdout.strip()

    # -- 1. the base advances during the checks --------------------------
    def test_base_moved_during_checks_blocks_with_zero_merge(self) -> None:
        moved = self.stage_base_move()
        self.assertNotEqual(moved, self.base_sha)

        cp = self.run_merge(move_base=moved)

        self.assertEqual(cp.returncode, 2, msg=cp.stdout + cp.stderr)
        text = json.dumps(json.loads(cp.stdout), ensure_ascii=False)
        self.assertIn("base-toctou", text)
        self.assertIn(self.base_sha, text)
        self.assertIn(moved, text)

        envelope = self.envelope()
        self.assertEqual(envelope["status"], "CORRECTION_REQUIRED")
        for key in ("remote_merged", "pr_number", "pr_url", "merge_commit"):
            self.assertNotIn(key, envelope)
        self.assertEqual(self.entry()["status"], "CORRECTION_REQUIRED")

        blocked = self.events("MERGE_BLOCKED")
        self.assertEqual(len(blocked), 1, blocked)
        self.assertEqual(blocked[0]["payload"]["phase"], "base-toctou")
        self.assertEqual(blocked[0]["payload"]["reason"], "base-moved")
        # Zero merge: no MERGE event, no merge-ledger entry, no gh pr merge.
        self.assertFalse(self.events("MERGE"))
        self.assertEqual(self.merge_ledger(), [])
        self.assertFalse([call for call in self.gh_calls()
                          if call[:2] == ["pr", "merge"]])
        self.assertEqual(self.head(), self.base_sha)

    # -- 2. the base did not move: the merge lands and attests -----------
    def test_unchanged_base_merges_with_audited_merge_payload(self) -> None:
        cp = self.run_merge()

        self.assertEqual(cp.returncode, 0, msg=cp.stdout + cp.stderr)
        envelope = self.envelope()
        self.assertEqual(envelope["status"], "MERGED")
        self.assertEqual(envelope["merge_commit"], self.env_sha)
        self.assertEqual(envelope["owner_approved"], True)
        self.assertEqual(self.entry()["status"], "MERGED")
        self.assertEqual(self.head(), self.env_sha)
        self.assertNotIn("--admin", self.merge_argv())

        payload = self.merge_payload()
        self.assertIs(payload["admin"], False)
        self.assertEqual(payload["base_tip"], self.base_sha)
        self.assertIs(payload["owner_approved"], True)
        record = self.merge_ledger()[-1]
        self.assertEqual(record["base_tip"], self.base_sha)
        self.assertNotIn("admin", record)

    # -- 3. base_tip is recorded even when the base did not advance ------
    def test_preflight_records_base_tip_without_base_ahead(self) -> None:
        cp = self.run_merge()

        self.assertEqual(cp.returncode, 0, msg=cp.stdout + cp.stderr)
        envelope = self.envelope()
        # The preflight fact is persisted; the base-ahead audit keys are not,
        # because the base never advanced.
        self.assertEqual(envelope["base_tip"], self.base_sha)
        for key in ("base_sync", "base_ahead_paths", "admin"):
            self.assertNotIn(key, envelope)

    # -- 4. an unresolvable preflight tip refuses the merge outright -----
    def test_preflight_unresolved_tip_refuses_with_zero_writes(self) -> None:
        self.point_origin_at(self.tmp / "missing-origin.git")

        cp = self.run_merge()

        self.assertEqual(cp.returncode, 2, msg=cp.stdout + cp.stderr)
        text = json.dumps(json.loads(cp.stdout), ensure_ascii=False)
        self.assertIn("trusted tip", text)
        # Zero writes: the preflight runs before MERGING and before any gh call.
        self.assertEqual(self.envelope()["status"], "DRAFT")
        self.assertEqual(self.entry()["status"], "WAITING")
        self.assertFalse(self.events("MERGE_START"))
        self.assertFalse(self.events("MERGE"))
        self.assertEqual(self.merge_ledger(), [])
        self.assertEqual(self.gh_calls(), [])

    # -- 5. an unresolvable re-check tip blocks, never "unchanged" -------
    def test_recheck_unresolved_tip_blocks_with_zero_merge(self) -> None:
        cp = self.run_merge(break_origin=True)

        self.assertEqual(cp.returncode, 2, msg=cp.stdout + cp.stderr)
        envelope = self.envelope()
        self.assertEqual(envelope["status"], "CORRECTION_REQUIRED")
        for key in ("remote_merged", "pr_number", "pr_url", "merge_commit"):
            self.assertNotIn(key, envelope)
        blocked = self.events("MERGE_BLOCKED")
        self.assertEqual(len(blocked), 1, blocked)
        self.assertEqual(blocked[0]["payload"]["phase"], "base-toctou")
        self.assertEqual(blocked[0]["payload"]["reason"], "base-unresolved")
        self.assertIn("unresolved", blocked[0]["payload"]["detail"])
        self.assertFalse(self.events("MERGE"))
        self.assertEqual(self.merge_ledger(), [])
        self.assertFalse([call for call in self.gh_calls()
                          if call[:2] == ["pr", "merge"]])

    # -- 6. a base ref the remote proves absent is still no bypass -------
    def test_absent_base_appearing_during_checks_is_a_move(self) -> None:
        moved = self.stage_base_move()
        self.delete_origin_base()

        cp = self.run_merge(move_base=moved)

        self.assertEqual(cp.returncode, 2, msg=cp.stdout + cp.stderr)
        blocked = self.events("MERGE_BLOCKED")
        self.assertEqual(len(blocked), 1, blocked)
        self.assertEqual(blocked[0]["payload"]["phase"], "base-toctou")
        self.assertEqual(blocked[0]["payload"]["reason"], "base-moved")
        self.assertIn("ref-absent", blocked[0]["payload"]["detail"])
        self.assertIn(moved, blocked[0]["payload"]["detail"])
        self.assertEqual(self.envelope()["status"], "CORRECTION_REQUIRED")
        self.assertFalse(self.events("MERGE"))
        self.assertEqual(self.merge_ledger(), [])


if __name__ == "__main__":
    unittest.main()
