"""PILOT-081 evidence probe: the narrowed state-only base-sync whitelist.

Run from the PILOT-081 worktree root (or anywhere)::

    python -B scratch/whitelist_probe.py

It imports the worktree's ``tools/tower_cli.py`` and prints the classification
of the allowed set (must have zero code paths -> merge is state-only) and of
every governance artifact that used to ride ``--admin`` (must all be code
paths -> ``base_sync_audit`` exits 2).  Exit code 0 means every expectation
held; 1 means the whitelist regressed.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

WORKTREE = Path(__file__).resolve().parents[1]
TOWER = WORKTREE / "tower-dsh"
sys.path.insert(0, str(TOWER / "tools"))

import tower_cli  # noqa: E402

PREFIX = "tower-dsh/"
ENVELOPE = "ENV-REVIEW-058"
THIS_ENVELOPE = "tower-dsh/supervision/envelopes/ENV-REVIEW-058.json"

ALLOWED = [
    "tower-dsh/ledger/primary.jsonl",
    "tower-dsh/ledger/supervision.jsonl",
    "tower-dsh/supervision/MERGE_QUEUE.json",
    "tower-dsh/primary/CURRENT_STATE.json",
    "tower-dsh/supervision/CURRENT_STATE.json",
    "tower-dsh/primary/registries/merge-ledger.json",
    "tower-dsh/supervision/registries/merge-ledger.json",
    THIS_ENVELOPE,
]
REFUSED = [
    "tower-dsh/tasks/PILOT-081/TASK.md",
    "tower-dsh/tasks/PILOT-081/REVIEW.json",
    "tower-dsh/tasks/PILOT-081/ACCEPTANCE.json",
    "tower-dsh/tasks/PILOT-081/evidence/diff.txt",
    "tower-dsh/state/AUTHORITY.json",
    "tower-dsh/state/SHAPE-BASELINE.json",
    "tower-dsh/pilot/PILOT-081.spec.json",
    "tower-dsh/pilot/worktrees/PILOT-081/tower-dsh/tools/tower_cli.py",
    "tower-dsh/merge-envelopes/ENV-PILOT-081.json",
    "tower-dsh/command/campaigns/C-2026-Q4-04.md",
    "tower-dsh/supervision/envelopes/ENV-OTHER-999.json",
    "tower-dsh/ledger/sub/evil.jsonl",
]


def classify(paths, envelope=ENVELOPE):
    return tower_cli.classify_base_paths(paths, PREFIX, envelope)


def main() -> int:
    ok = True
    out = {"state_only_prefixes": list(tower_cli.STATE_ONLY_PREFIXES)}

    state, code = classify(ALLOWED)
    out["allowed"] = {"state": state, "code": code,
                      "verdict": "state-only (merge may use audited --admin)"}
    if code:
        ok = False

    state, code = classify(REFUSED)
    out["refused"] = {"state": state, "code": code,
                     "verdict": "code/docs (base_sync_audit exits 2)"}
    if state or code != REFUSED:
        ok = False

    gated = {}
    for envelope in ("", "ENV-OTHER-999", "ENV-PILOT-080", "../ENV-REVIEW-058"):
        state, code = classify([THIS_ENVELOPE], envelope)
        gated[envelope or "(none)"] = {"state": state, "code": code}
        if state or code != [THIS_ENVELOPE]:
            ok = False
    out["envelope_gate"] = gated

    out["result"] = "PASS" if ok else "FAIL"
    print(json.dumps(out, indent=2))
    print(f"\nPILOT-081 whitelist probe: {out['result']}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
