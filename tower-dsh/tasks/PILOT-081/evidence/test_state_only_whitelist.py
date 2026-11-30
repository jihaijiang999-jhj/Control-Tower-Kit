"""PILOT-081: the state-only base-sync whitelist, positive and negative.

P0-4: 068/073 had widened ``--allow-state-ahead`` until the governance
artifacts themselves could ride an audited ``--admin`` merge, bypassing PR code
review: ``tasks/`` (TASK.md, REVIEW, ACCEPTANCE, evidence), ``state/``
(AUTHORITY.json, SHAPE-BASELINE.json), ``pilot/`` (specs included),
``merge-envelopes/`` and ``command/campaigns/**``.

After PILOT-081 the *only* base-sync state is:

* ``ledger/<name>.jsonl`` -- direct children only (the append-only ledgers of
  PILOT-079); ``ledger/sub/evil.jsonl`` is a new unguarded artifact and stays
  code,
* ``supervision/MERGE_QUEUE.json``,
* ``primary/CURRENT_STATE.json`` and ``supervision/CURRENT_STATE.json``,
* ``primary/registries/**`` and ``supervision/registries/**``,
* this request's own ``supervision/envelopes/<args.envelope>.json``.

Everything else is code/docs: ``base_sync_audit`` exits 2 for it even with
``--allow-state-ahead``.  Another card's envelope is explicitly *not* state.
The 081 card itself bootstraps with a direct admin (PILOT-082 adds the owner
gate); this module asserts the classification and the exit code, not a bypass.

Run from the tower root (``tower-dsh``)::

    python -B -m unittest tools.tests.test_state_only_whitelist -v
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for _path in (str(TOOLS_DIR), str(TESTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import test_base_sync as base_sync  # noqa: E402  (shares the git kit)
import tower_cli  # noqa: E402

ENVELOPE = base_sync.ENVELOPE
PREFIX = "tower-dsh/"
# The regression fixtures that used to live in ``test_base_sync`` (moved here
# by PILOT-081 to keep that module under the shape-check 600-line budget).
ENVELOPE_PATH = base_sync.ENVELOPE_PATH
LIVE_ENVELOPE_PATH = base_sync.LIVE_ENVELOPE_PATH
OTHER_ENVELOPE_PATH = base_sync.OTHER_ENVELOPE_PATH
ROOT_ENVELOPE_PATH = base_sync.ROOT_ENVELOPE_PATH
SPEC_PATH = base_sync.SPEC_PATH
CAMPAIGN_PATH = base_sync.CAMPAIGN_PATH

ALLOWED_PATHS = [
    "tower-dsh/ledger/primary.jsonl",
    "tower-dsh/ledger/supervision.jsonl",
    "tower-dsh/supervision/MERGE_QUEUE.json",
    "tower-dsh/primary/CURRENT_STATE.json",
    "tower-dsh/supervision/CURRENT_STATE.json",
    "tower-dsh/primary/registries/merge-ledger.json",
    "tower-dsh/supervision/registries/merge-ledger.json",
    "tower-dsh/supervision/envelopes/ENV-REVIEW-058.json",
]
# Every governance artifact the old whitelist used to let through.
REFUSED_PATHS = [
    "tower-dsh/tasks/PILOT-081/TASK.md",
    "tower-dsh/tasks/PILOT-081/REVIEW.json",
    "tower-dsh/tasks/PILOT-081/REVIEW.md",
    "tower-dsh/tasks/PILOT-081/ACCEPTANCE.json",
    "tower-dsh/tasks/PILOT-081/evidence/diff.txt",
    "tower-dsh/state/AUTHORITY.json",
    "tower-dsh/state/SHAPE-BASELINE.json",
    "tower-dsh/pilot/PILOT-081.spec.json",
    "tower-dsh/pilot/PILOT-081.md",
    "tower-dsh/pilot/worktrees/PILOT-081/tower-dsh/tools/tower_cli.py",
    "tower-dsh/merge-envelopes/ENV-PILOT-081.json",
    "tower-dsh/command/campaigns/C-2026-Q4-04.md",
    "tower-dsh/supervision/envelopes/ENV-OTHER-999.json",
    "tower-dsh/supervision/envelopes/ENV-PILOT-080.json",
]


class StateOnlyWhitelistCase(unittest.TestCase):
    """The allowed set is exactly six prefixes plus this card's envelope."""

    def classify(self, paths: list[str], envelope_id: str = ENVELOPE):
        return tower_cli.classify_base_paths(paths, PREFIX, envelope_id)

    def test_allowed_paths_have_zero_code_paths(self) -> None:
        state, code = self.classify(ALLOWED_PATHS)
        self.assertEqual(code, [])
        self.assertEqual(state, ALLOWED_PATHS)

    def test_governance_artifacts_are_code_paths(self) -> None:
        state, code = self.classify(REFUSED_PATHS)
        self.assertEqual(state, [])
        self.assertEqual(code, REFUSED_PATHS)

    def test_whitelist_constant_is_exactly_the_narrow_set(self) -> None:
        self.assertEqual(tower_cli.STATE_ONLY_PREFIXES,
                         ("ledger/",
                          "supervision/MERGE_QUEUE.json",
                          "primary/CURRENT_STATE.json",
                          "supervision/CURRENT_STATE.json",
                          "primary/registries/",
                          "supervision/registries/"))

    def test_this_card_envelope_is_the_only_envelope(self) -> None:
        path = "tower-dsh/supervision/envelopes/ENV-REVIEW-058.json"
        # This card: state (0 code).
        state, code = self.classify([path], ENVELOPE)
        self.assertEqual((state, code), ([path], []))
        # No id at all: code.
        state, code = self.classify([path], "")
        self.assertEqual((state, code), ([], [path]))
        # Any other id (older or future card): code.
        for other in ("ENV-OTHER-999", "ENV-PILOT-080", "ENV-PILOT-082"):
            state, code = self.classify([path], other)
            self.assertEqual((state, code), ([], [path]), other)
        # An unsafe id can never spell a path.
        for bad in ("../ENV-REVIEW-058", "ENV-REVIEW-058/../x",
                    "ENV-REVIEW-058/../../tools/x"):
            state, code = self.classify([path], bad)
            self.assertEqual((state, code), ([], [path]), bad)

    def test_tasks_state_and_pilot_are_code(self) -> None:
        paths = [path for path in REFUSED_PATHS
                 if path.startswith(PREFIX + "tasks/")
                 or path.startswith(PREFIX + "state/")
                 or path.startswith(PREFIX + "pilot/")]
        self.assertTrue(paths)
        state, code = self.classify(paths)
        self.assertEqual((state, code), ([], paths))

    def test_review_and_acceptance_are_code(self) -> None:
        paths = ["tower-dsh/tasks/PILOT-081/REVIEW.json",
                 "tower-dsh/tasks/PILOT-081/ACCEPTANCE.json",
                 "tower-dsh/tasks/PILOT-081/ACCEPTANCE.md",
                 "tower-dsh/tasks/PILOT-081/REVIEW.md"]
        state, code = self.classify(paths)
        self.assertEqual((state, code), ([], paths))

    def test_file_entries_match_exactly_not_by_prefix(self) -> None:
        refused = ["tower-dsh/supervision/MERGE_QUEUE.json.bak",
                   "tower-dsh/primary/CURRENT_STATE.json.orig",
                   "tower-dsh/supervision/CURRENT_STATE.json.tmp",
                   "tower-dsh/primary/registries-old/merge-ledger.json",
                   "tower-dsh/supervision/registries-old/merge-ledger.json",
                   "tower-dsh/ledger/primary.py",
                   "tower-dsh/ledger/README.md"]
        state, code = self.classify(refused)
        self.assertEqual(state, [])
        self.assertEqual(code, refused)

    def test_ledger_is_a_direct_child_only(self) -> None:
        # PILOT-081 review: ``ledger/`` is a prefix, so ``ledger/sub/...`` must
        # not sneak in.  The ledger guard only reads direct *.jsonl children.
        allowed = ["tower-dsh/ledger/primary.jsonl",
                   "tower-dsh/ledger/supervision.jsonl"]
        nested = ["tower-dsh/ledger/sub/evil.jsonl",
                  "tower-dsh/ledger/sub/deeper/evil.jsonl",
                  "tower-dsh/ledger/.jsonl",
                  "tower-dsh/ledger/../evil.jsonl"]
        state, code = self.classify(allowed + nested)
        self.assertEqual(state, allowed)
        self.assertEqual(code, nested)

    def test_paths_outside_the_tower_prefix_are_code(self) -> None:
        paths = ["ledger/primary.jsonl",
                 "supervision/MERGE_QUEUE.json",
                 "supervision/envelopes/ENV-REVIEW-058.json",
                 "control-tower/tasks/T/REVIEW.json",
                 "merge-envelopes/ENV-PILOT-081.json"]
        state, code = self.classify(paths)
        self.assertEqual(state, [])
        self.assertEqual(code, paths)


class StateOnlyAuditExitCodeCase(base_sync._BaseSyncKit):
    """End-to-end: governance base advances exit 2 even with the flag."""

    def refused_code_advance(self, path: str) -> list[str]:
        self.promote_reviewed_envelope()
        self.advance_base(path)
        cp = self.run_merge("--allow-state-ahead")
        self.assertEqual(cp.returncode, 2, msg=cp.stdout + cp.stderr)
        blob = cp.stdout + cp.stderr
        self.assertIn(path, blob)
        self.assertIn("--admin is never allowed", blob)
        self.assertIn("git rebase origin/main", blob)
        self.assertFalse(self.gh_log.exists())
        return json.loads(cp.stdout)["errors"]

    def test_review_and_acceptance_base_advance_exits_2(self) -> None:
        # tasks/ is code again: a REVIEW/ACCEPTANCE write cannot ride --admin.
        paths = ["tower-dsh/tasks/PILOT-081/REVIEW.json",
                 "tower-dsh/tasks/PILOT-081/ACCEPTANCE.json"]
        self.promote_reviewed_envelope()
        self.advance_base_paths(paths)
        cp = self.run_merge("--allow-state-ahead")
        self.assertEqual(cp.returncode, 2, msg=cp.stdout + cp.stderr)
        errors = json.loads(cp.stdout)["errors"]
        self.assertIn(paths[0], errors[0])
        self.assertIn(paths[1], errors[0])
        self.assertIn("--admin is never allowed", cp.stdout)
        self.assertFalse(self.gh_log.exists())

    def test_other_envelope_base_advance_exits_2(self) -> None:
        # Another card's envelope is state for that card, code for this one.
        errors = self.refused_code_advance(base_sync.OTHER_ENVELOPE_PATH)
        self.assertIn(base_sync.OTHER_ENVELOPE_PATH, errors[0])

    def test_state_baseline_base_advance_exits_2(self) -> None:
        errors = self.refused_code_advance("tower-dsh/state/SHAPE-BASELINE.json")
        self.assertIn("SHAPE-BASELINE.json", errors[0])

    def test_nested_ledger_base_advance_exits_2(self) -> None:
        # Only a direct ``ledger/<name>.jsonl`` is state; a nested file is a new
        # unguarded artifact and base_sync_audit must refuse the PR merge.
        errors = self.refused_code_advance("tower-dsh/ledger/sub/evil.jsonl")
        self.assertIn("ledger/sub/evil.jsonl", errors[0])


class BasePathClassificationCase(unittest.TestCase):
    """PILOT-081: the old base_sync split, re-expected for the narrow set.

    These cases moved out of ``test_base_sync`` (shape-check budget); every
    068/073 widening is now asserted as code/docs while the ledger, queue,
    CURRENT_STATE and registry entries stay state.
    """

    def test_state_paths_and_code_paths_split(self) -> None:
        state_paths = ["tower-dsh/ledger/primary.jsonl",
                       "tower-dsh/ledger/supervision.jsonl",
                       "tower-dsh/supervision/MERGE_QUEUE.json",
                       "tower-dsh/primary/CURRENT_STATE.json",
                       "tower-dsh/supervision/CURRENT_STATE.json",
                       "tower-dsh/primary/registries/merge-ledger.json",
                       "tower-dsh/supervision/registries/merge-ledger.json",
                       LIVE_ENVELOPE_PATH]
        code_paths = ["tower-dsh/tools/tower_merge.py",
                      "tower-dsh/arch/ADR-0009-delivery-trust.md",
                      "tower-dsh/EVENT_CATALOG.json",
                      "tower-dsh/tasks/PILOT-067/TASK.md",
                      "tower-dsh/state/PROFILE-TOWER-DSH.md",
                      "tower-dsh/merge-envelopes/ENV-PILOT-068.json",
                      "tower-dsh/pilot/PILOT-071.spec.json",
                      "tower-dsh/pilot/PILOT-073.spec.json",
                      "tower-dsh/command/campaigns/C-2026-Q4-04.md",
                      "tower-dsh/pilot/PILOT-067.md",
                      "tower-dsh/pilot/PILOT-073.spec.json.bak",
                      "tower-dsh/pilot/worktrees/PILOT-071/tower-dsh/tools/tower_cli.py",
                      "tower-dsh/command/campaigns.md",
                      "tower-dsh/README.md",
                      OTHER_ENVELOPE_PATH,
                      "control-tower/README.md",
                      "merge-envelopes/ENV-PILOT-068.json"]
        state, code = tower_cli.classify_base_paths(
            state_paths + code_paths, PREFIX, ENVELOPE)
        self.assertEqual(state, state_paths)
        self.assertEqual(code, code_paths)

    def test_whitelist_wins_only_inside_the_tower_prefix(self) -> None:
        # A ``ledger/`` directory outside the tower root is not tower state.
        state, code = tower_cli.classify_base_paths(
            ["ledger/primary.jsonl", "primary/CURRENT_STATE.json"], "")
        self.assertEqual(state, ["ledger/primary.jsonl",
                                 "primary/CURRENT_STATE.json"])
        self.assertEqual(code, [])
        state, code = tower_cli.classify_base_paths(
            ["control-tower/ledger/primary.jsonl"], PREFIX)
        self.assertEqual(state, [])
        self.assertEqual(code, ["control-tower/ledger/primary.jsonl"])
        # ... and a root-level envelope is code even for the matching id.
        state, code = tower_cli.classify_base_paths(
            [ROOT_ENVELOPE_PATH, "control-tower/supervision/envelopes/ENV.json"],
            PREFIX, "ENV")
        self.assertEqual(state, [])
        self.assertEqual(code, [ROOT_ENVELOPE_PATH,
                                "control-tower/supervision/envelopes/ENV.json"])

    def test_governance_artifacts_are_code_now(self) -> None:
        # PILOT-081: every 068/073 widening is reversed -- specs, campaigns,
        # task cards, review/acceptance and other envelopes are code/docs.
        paths = [SPEC_PATH, CAMPAIGN_PATH, ENVELOPE_PATH, OTHER_ENVELOPE_PATH,
                 "tower-dsh/tasks/PILOT-081/REVIEW.json",
                 "tower-dsh/tasks/PILOT-081/ACCEPTANCE.json",
                 "tower-dsh/state/AUTHORITY.json"]
        state, code = tower_cli.classify_base_paths(paths, PREFIX, ENVELOPE)
        self.assertEqual(state, [])
        self.assertEqual(code, paths)

    def test_envelope_is_gated_on_the_request_envelope_id(self) -> None:
        path = LIVE_ENVELOPE_PATH
        state, code = tower_cli.classify_base_paths([path], PREFIX, ENVELOPE)
        self.assertEqual((state, code), ([path], []))
        # No envelope id (the default) can never allow one.
        state, code = tower_cli.classify_base_paths([path], PREFIX)
        self.assertEqual((state, code), ([], [path]))
        # Another request's envelope id does not allow this file.
        state, code = tower_cli.classify_base_paths(
            [path], PREFIX, "ENV-OTHER-999")
        self.assertEqual((state, code), ([], [path]))
        # ... and an unsafe/compound id never matches.
        for bad in ("ENV-REVIEW-058/../x", "../ENV-REVIEW-058", ""):
            state, code = tower_cli.classify_base_paths([path], PREFIX, bad)
            self.assertEqual((state, code), ([], [path]), bad)

    def test_exact_file_and_directory_entries_are_not_prefixes(self) -> None:
        allowed = ["tower-dsh/primary/CURRENT_STATE.json",
                   "tower-dsh/supervision/MERGE_QUEUE.json"]
        refused = ["tower-dsh/primary/CURRENT_STATE.json.bak",
                   "tower-dsh/supervision/MERGE_QUEUE.json.orig",
                   "tower-dsh/primary/registries-old/merge-ledger.json",
                   "tower-dsh/ledger/primary.py"]
        state, code = tower_cli.classify_base_paths(allowed + refused,
                                                    PREFIX, ENVELOPE)
        self.assertEqual(state, allowed)
        self.assertEqual(code, refused)


if __name__ == "__main__":
    unittest.main()
