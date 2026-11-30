"""Ledger verification and event replay into lifecycle state."""
from __future__ import annotations

import re
from pathlib import Path
from tower_common import (
    PACKAGE_ID_RE, _read_json_object, emit, git, is_safe_id, rel,
    resolve_repository,
)
from tower_ledger import (
    GENESIS_PREV_HASH, LEDGER_FILES, event_hash, ledger_rows, legacy_anchor,
    parse_ledger_row,
)


def ledger_payloads_by_task(root: Path, event_type: str) -> dict[str, list[dict]]:
    """Payloads of ``event_type`` events in the primary ledger, keyed by task.

    PILOT-043 reads the same projection twice (``COMPLETION_ADDED`` for the
    deliver/completion audit and ``DISPATCH`` for the ``base_sha`` audit), so
    the grouping lives in one read-only helper.
    """
    grouped: dict[str, list[dict]] = {}
    for event in ledger_events_in_seq_order(root, "primary"):
        if event.get("type") != event_type:
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        task = payload.get("task")
        if isinstance(task, str) and task:
            grouped.setdefault(task, []).append(payload)
    return grouped


CHECKBACK_STATUSES = ("delivered", "reviewed", "rework", "accepted")


def verify_ledger_file(root: Path, name: str) -> dict:
    """Validate one ledger file: presence, JSON, seq, hashes and prev links.

    A missing ledger is a *failed* verification, not an empty one; an existing
    empty file is a valid empty chain.  Any read error becomes one
    ``ledger unreadable`` error, so the CLI emits exactly one JSON payload.
    """
    path = root / "ledger" / LEDGER_FILES[name]
    result = {
        "path": rel(root, path),
        "exists": False,
        "events": 0,
        "legacy_unhashed": 0,
        "errors": [],
    }
    if not path.exists():
        result["errors"].append(f"ledger missing: {rel(root, path)}")
        return result
    result["exists"] = True
    try:
        rows = ledger_rows(path)
    except OSError as exc:
        result["errors"].append(
            f"ledger unreadable: {rel(root, path)}: {exc}")
        return result
    expected_seq = 1
    expected_prev = GENESIS_PREV_HASH
    chain_started = False
    for row_no, raw in enumerate(rows, 1):
        event = parse_ledger_row(raw)
        if event is None:
            result["errors"].append(f"row {row_no}: not a valid JSON object")
            expected_prev = legacy_anchor(raw)
            expected_seq += 1
            continue
        result["events"] += 1
        seq = event.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            result["errors"].append(f"row {row_no}: seq missing or not an integer")
        elif seq != expected_seq:
            result["errors"].append(
                f"row {row_no}: seq {seq} != expected {expected_seq}")
        expected_seq += 1
        if "hash" in event:
            chain_started = True
            if event.get("prev_hash") != expected_prev:
                result["errors"].append(
                    f"row {row_no}: prev_hash {event.get('prev_hash')!r} != expected {expected_prev!r}")
            if event.get("hash") != event_hash(event):
                result["errors"].append(f"row {row_no}: hash mismatch (event tampered)")
            recorded = event.get("hash")
            expected_prev = recorded if isinstance(recorded, str) and recorded \
                else legacy_anchor(raw)
        else:
            if chain_started:
                result["errors"].append(
                    f"row {row_no}: unhashed event after the hash chain started")
            else:
                result["legacy_unhashed"] += 1
            expected_prev = legacy_anchor(raw)
    return result


def ledger_precondition_breaks(root: Path) -> list[tuple[str, str]]:
    """``(ledger name, first error)`` for every ledger that fails verification.

    PILOT-039 v2: ``merge``/``merge-check`` verify *both* ledgers and a missing
    ledger is a failure (PILOT-036: absence is not integrity); an existing
    ledger is verified in full, hash included.
    """
    breaks: list[tuple[str, str]] = []
    for name in ("primary", "supervision"):
        report = verify_ledger_file(root, name)
        if report["errors"]:
            breaks.append((name, report["errors"][0]))
    return breaks


def ledger_break_phrase(name: str, first: str) -> str:
    """``<name> ledger chain missing/broken: <first error>`` for gate text."""
    kind = "missing" if first.startswith("ledger missing:") else "broken"
    return f"{name} ledger chain {kind}: {first}"


EMPTY_SUPERVISION_LEDGER = ("supervision ledger is empty but envelope/queue "
                            "history exists")


def supervision_artifacts(root: Path) -> list[str]:
    """Supervision artifacts that imply history the ledger should back.

    PILOT-040: envelopes, queue entries and merge-ledger entries are legitimate
    only when ``ledger/supervision.jsonl`` records how they got there;
    unreadable artifacts are skipped, never counted as history.
    """
    artifacts: list[str] = []
    envelope_dir = root / "supervision" / "envelopes"
    if envelope_dir.is_dir():
        for child in sorted(envelope_dir.iterdir()):
            if child.is_file() and child.suffix == ".json":
                artifacts.append(rel(root, child))
    queue_path = root / "supervision" / "MERGE_QUEUE.json"
    _, queue = _read_json_object(queue_path)
    if isinstance(queue, dict):
        entries = queue.get("entries")
        if isinstance(entries, list) and entries:
            artifacts.append(f"{rel(root, queue_path)} entries={len(entries)}")
    merge_ledger_path = (root / "supervision" / "registries"
                         / "merge-ledger.json")
    _, merge_ledger = _read_json_object(merge_ledger_path)
    if isinstance(merge_ledger, dict):
        entries = merge_ledger.get("entries")
        if isinstance(entries, list) and entries:
            artifacts.append(f"{rel(root, merge_ledger_path)} "
                             f"entries={len(entries)}")
    return artifacts


def supervision_ledger_event_count(root: Path) -> int | None:
    """Parseable events in ``ledger/supervision.jsonl``; ``None`` if unreadable.

    A whitespace-only file is zero events and a non-object row is not an event;
    ``None`` means the file cannot be read (a 039 chain failure).
    """
    path = root / "ledger" / LEDGER_FILES["supervision"]
    if not path.is_file():
        return None
    try:
        rows = ledger_rows(path)
    except OSError:
        return None
    return sum(1 for raw in rows if parse_ledger_row(raw) is not None)


def cmd_verify_ledger(root: Path, args) -> None:
    names = ["primary", "supervision"] if args.ledger == "all" else [args.ledger]
    files = {}
    errors = []
    for name in names:
        report = verify_ledger_file(root, name)
        files[name] = report
        errors.extend(f"{name}: {err}" for err in report["errors"])
    emit({"ok": not errors, "files": files, "errors": errors},
         0 if not errors else 2)


TASK_LIFECYCLE_STATUS = {
    "TASK_NEW": "ready",
    "DISPATCH": "dispatched",
    "DELIVER": "delivered",
    "ACCEPT": "accepted",
    "CLOSEOUT": "closed",
    # PILOT-071: an owner-only tombstone for a card that will never merge.  It
    # is a terminal task state (no envelope, no MERGE) but deliberately not
    # "closed": the card was not accepted, so review/acceptance stay untouched.
    "TASK_SUPERSEDE": "superseded",
}


ENVELOPE_ABANDONED_STATUS = "ABANDONED"


ENVELOPE_LIFECYCLE_STATUS = {
    "ENVELOPE_NEW": "DRAFT",
    "QUEUE_ADD": "WAITING",
    "MERGE": "MERGED",
    "ENVELOPE_ABANDON": ENVELOPE_ABANDONED_STATUS,
    "POST_MERGE_VERIFIED": "POST_MERGE_VERIFIED",
}


ENVELOPE_CORRECTION_EVENTS = {"MERGE_BLOCKED", "POST_MERGE_FAILED"}


ENVELOPE_MERGING_STATUS = "MERGING"


ENVELOPE_REOPEN_STATUSES = frozenset({"WAITING", "CORRECTION_REQUIRED",
                                      "MERGED", "POST_MERGE_VERIFIED"})


ENVELOPE_MERGEABLE_STATUSES = frozenset({"WAITING", "CORRECTION_REQUIRED"})


ENVELOPE_TERMINAL_STATUSES = frozenset({"MERGED", "POST_MERGE_VERIFIED"})


# PILOT-062: the statuses a failed envelope may be tombstoned from.  A
# ``MERGE_BLOCKED`` event folds to ``CORRECTION_REQUIRED``; ``MERGING`` is the
# post-``MERGE_START`` internal state, and the literal ``MERGE_BLOCKED`` is
# accepted for a hand-written queue/envelope.
ENVELOPE_ABANDONABLE_STATUSES = frozenset({
    "WAITING", "CORRECTION_REQUIRED", "MERGE_BLOCKED", ENVELOPE_MERGING_STATUS})


# PILOT-074: verified is not "the merge landed"; 074+ needs MERGED, legacy
# envelopes are backfilled with MERGE_HISTORICAL instead.
PILOT_074 = 74
MERGE_FACT_EVENTS = ("MERGE", "MERGE_HISTORICAL")
MERGE_HISTORICAL_EVENT = "MERGE_HISTORICAL"
VERIFIED_WITHOUT_MERGE = "verified_without_merge"
# PILOT-080: a 081+ verified envelope must attest *how* it merged; 080 and
# earlier are the bootstrap.
PILOT_081 = 81
MERGE_UNATTESTED = "merge_unattested"


def card_number(value) -> int | None:
    """Trailing integer of a task/envelope id (``PILOT-074`` -> ``74``)."""
    match = re.search(r"(\d+)$", str(value or ""))
    return int(match.group(1)) if match else None


def envelope_number(env: dict) -> int | None:
    """Highest card number the envelope claims; the max blocks a re-label."""
    numbers = [number for number in
               (card_number((env or {}).get("task")),
                card_number((env or {}).get("envelope_id")))
               if number is not None]
    return max(numbers) if numbers else None


def is_legacy_envelope(env: dict) -> bool:
    """True for a pre-074 (or unnumbered legacy) envelope."""
    number = envelope_number(env)
    return number is None or number < PILOT_074


def envelope_transition_allowed(event_type: str, envelope_id) -> frozenset | None:
    """Legal from-states; 074+ verified may only come from ``MERGED``."""
    allowed = ENVELOPE_TRANSITIONS.get(event_type)
    number = card_number(envelope_id)
    if (event_type == "POST_MERGE_VERIFIED" and number is not None
            and number >= PILOT_074):
        return frozenset({"MERGED"})
    return allowed


TASK_TRANSITIONS = {
    "TASK_NEW": frozenset({None, "ready", "dispatched", "delivered",
                           "reviewed", "rework"}),
    # PILOT-055 (owner choice A): a second DISPATCH replaces the executor of an
    # already-dispatched card; only ``dispatched`` joins the table, so a
    # delivered/reviewed/closed card still cannot be re-dispatched.
    "DISPATCH": frozenset({"ready", "rework", "dispatched"}),
    "DELIVER": frozenset({"dispatched", "delivered", "rework"}),
    # PILOT-058 adds ``accepted``: a re-envelope can move the reviewed head, so
    # a re-review of an accepted card is legal (and re-opens it to ``reviewed``).
    "CHECKBACK": frozenset(CHECKBACK_STATUSES),
    "ACCEPT": frozenset({"reviewed"}),
    "CLOSEOUT": frozenset({"accepted"}),
    # PILOT-071: only a delivered or rework card may be superseded.  The
    # tombstone is terminal: ``superseded`` is not a source state here, so a
    # second TASK_SUPERSEDE is an illegal transition and no later lifecycle
    # event (accept/close) can leave it.
    "TASK_SUPERSEDE": frozenset({"delivered", "rework"}),
}


ENVELOPE_TRANSITIONS = {
    "ENVELOPE_NEW": frozenset({None, "DRAFT", "WAITING",
                               "CORRECTION_REQUIRED"}),
    "QUEUE_ADD": frozenset({"DRAFT"}),
    # PILOT-060: a merge that wrote ``MERGE_START`` and then failed retries from
    # the internal ``MERGING`` state; nothing else may start a merge.
    "MERGE_START": frozenset({"WAITING", "CORRECTION_REQUIRED",
                              ENVELOPE_MERGING_STATUS}),
    "MERGE": frozenset({ENVELOPE_MERGING_STATUS}),
    "POST_MERGE_VERIFIED": frozenset({"MERGED", "CORRECTION_REQUIRED"}),
    "MERGE_BLOCKED": frozenset({"WAITING", ENVELOPE_MERGING_STATUS,
                                "CORRECTION_REQUIRED"}),
    "POST_MERGE_FAILED": frozenset({"MERGED", "CORRECTION_REQUIRED"}),
    # PILOT-062: the tombstone.  Only a live, non-terminal envelope may be
    # abandoned -- ``DRAFT`` (never queued) and every terminal status stay
    # outside the table, so replay keeps refusing those skips.
    "ENVELOPE_ABANDON": frozenset(ENVELOPE_ABANDONABLE_STATUSES),
}


def ledger_events_in_seq_order(root: Path, name: str) -> list[dict]:
    """Parsed ledger events sorted by ``seq`` (file order breaks ties)."""
    rows = []
    for index, raw in enumerate(ledger_rows(root / "ledger" / LEDGER_FILES[name])):
        event = parse_ledger_row(raw)
        if event is None:
            continue
        seq = event.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            rows.append(((0, seq, index), event))
        else:
            rows.append(((1, 0, index), event))
    return [event for _, event in sorted(rows, key=lambda pair: pair[0])]


def ledger_events_naming(root: Path, name: str, event_type: str,
                         envelope_id) -> list[dict]:
    """Payloads of ``event_type`` events in ``ledger/<name>.jsonl`` naming it.

    Read-only; non-object rows are ignored, exactly like :func:`ledger_has_event`.
    """
    payloads = []
    for event in ledger_events_in_seq_order(root, name):
        if event.get("type") != event_type:
            continue
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("envelope") == envelope_id:
            payloads.append(payload)
    return payloads


def ledger_has_event(root: Path, name: str, event_type: str,
                     envelope_id) -> bool:
    """True iff one ``event_type`` event in ``ledger/<name>.jsonl`` names it."""
    return bool(ledger_events_naming(root, name, event_type, envelope_id))


def ledger_has_queue_add(root: Path, envelope_id) -> bool:
    """True iff one ``QUEUE_ADD`` event in ``ledger/supervision.jsonl`` names it."""
    return ledger_has_event(root, "supervision", "QUEUE_ADD", envelope_id)


def _sorted_states(states) -> list:
    """Sort allowed from-states for a drift row: ``None`` first, then names."""
    return sorted(states, key=lambda state: (state is not None, state or ""))


def _illegal_transition(target: str, event_type: str, allowed,
                        actual: str | None) -> dict:
    """One drift row for an event whose source state is outside the table."""
    return {"kind": "illegal_transition", "target": target,
            "event": event_type, "expected": _sorted_states(allowed),
            "actual": actual}


def replay_task_statuses(root: Path,
                         transitions: list[dict] | None = None) -> dict[str, str]:
    """Fold ``ledger/primary.jsonl`` by task into the expected status.

    With ``transitions``, out-of-table events append ``illegal_transition``
    rows; the last-writer-wins fold and unknown events are untouched.
    """
    states: dict[str, str] = {}
    for event in ledger_events_in_seq_order(root, "primary"):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        task = payload.get("task")
        if not isinstance(task, str) or not task:
            continue
        event_type = event.get("type")
        if event_type == "CHECKBACK":
            next_state = "reviewed" if payload.get("verdict") == "PASS" else "rework"
        elif event_type in TASK_LIFECYCLE_STATUS:
            next_state = TASK_LIFECYCLE_STATUS[event_type]
        else:
            # Unknown / non-lifecycle event: ignored, exactly as before.
            continue
        if transitions is not None:
            allowed = TASK_TRANSITIONS.get(event_type)
            previous = states.get(task)
            if allowed is not None and previous not in allowed:
                transitions.append(
                    _illegal_transition(task, event_type, allowed, previous))
        states[task] = next_state
    return states


def _replay_event(states: dict[str, str], envelope: str, event_type: str,
                  payload: dict, previous: str | None, started: set[str],
                  recovered: set[str]) -> tuple[str | None, list[dict]]:
    """PILOT-075: one event's fold target, merge flags and transition rows.

    A recovered ``MERGE`` may follow ``CORRECTION_REQUIRED`` after a started
    merge, and its ``POST_MERGE_FAILED`` keeps ``MERGED`` so verification can
    retry; an ordinary correction-to-merge still yields ``illegal_transition``.
    """
    if event_type == "MERGE_START":
        started.add(envelope)
    elif event_type == "MERGE":
        if payload.get("recovered") is True:
            recovered.add(envelope)
        else:
            recovered.discard(envelope)
    next_state = (ENVELOPE_MERGING_STATUS if event_type == "MERGE_START"
                  else ENVELOPE_LIFECYCLE_STATUS.get(event_type))
    if event_type in ENVELOPE_CORRECTION_EVENTS:
        next_state = "CORRECTION_REQUIRED"
        if (event_type == "POST_MERGE_FAILED" and envelope in recovered
                and states.get(envelope) == "MERGED"):
            next_state = "MERGED"
    if next_state is None:
        return None, []
    allowed = envelope_transition_allowed(event_type, envelope)
    if allowed is None or previous in allowed:
        return next_state, []
    if (event_type == "MERGE" and previous == "CORRECTION_REQUIRED"
            and payload.get("recovered") is True and envelope in started):
        return next_state, []
    return next_state, [_illegal_transition(envelope, event_type, allowed,
                                            previous)]


def _fold_envelope_state(states: dict[str, str], internal: dict[str, str],
                         envelope: str, event_type: str, next_state: str) -> None:
    """Fold one envelope lifecycle event without resetting a live envelope.

    ``states`` is the folded status and ``internal`` the transition source
    (``MERGE_START`` pins ``MERGING`` without settling).  A re-envelope of an
    envelope in :data:`ENVELOPE_REOPEN_STATUSES` only re-records its head, so a
    corrected envelope still replays to ``CORRECTION_REQUIRED``.
    """
    if (event_type == "ENVELOPE_NEW"
            and states.get(envelope) in ENVELOPE_REOPEN_STATUSES):
        return
    internal[envelope] = next_state
    if event_type != "MERGE_START":
        states[envelope] = next_state


def replay_envelope_statuses(root: Path,
                             transitions: list[dict] | None = None) -> dict[str, str]:
    """Fold ``ledger/supervision.jsonl`` by envelope into expected status.

    ``MERGE_START`` pins ``MERGING`` without settling the folded status; with
    ``transitions``, out-of-table sources append their rows (PILOT-075 narrows
    one in :func:`_replay_event`).
    """
    states: dict[str, str] = {}
    internal: dict[str, str] = {}
    started: set[str] = set()
    recovered: set[str] = set()
    for event in ledger_events_in_seq_order(root, "supervision"):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        envelope = payload.get("envelope")
        if not isinstance(envelope, str) or not envelope:
            continue
        event_type = event.get("type")
        next_state, rows = _replay_event(
            states, envelope, event_type, payload, internal.get(envelope),
            started, recovered)
        if next_state is None:
            continue
        if transitions is not None:
            transitions.extend(rows)
        _fold_envelope_state(states, internal, envelope, event_type, next_state)
    verified_without_merge_drift(root, states, transitions)
    return states


def _merge_fact_row(envelope_id, expected, actual) -> dict:
    """One ``verified_without_merge`` drift row (same shape as other drifts)."""
    return {"kind": VERIFIED_WITHOUT_MERGE, "target": envelope_id,
            "expected": expected, "actual": actual}


def verified_without_merge_drift(root: Path, states: dict[str, str],
                                 issues: list[dict] | None = None) -> list[dict]:
    """PILOT-074/080: verified envelopes with a missing/unattested merge fact.

    The ``MERGE``/``MERGE_HISTORICAL`` commit must agree with the envelope
    (both halves for base-side and 074+), a base-side commit must have the
    implementation as second parent, and a 081+ MERGE must attest admin or
    owner approval.  Rows are appended to ``issues``.
    """
    rows = _verified_merge_fact_rows(root, states)
    if issues is not None:
        issues.extend(rows)
    return rows


def _verified_merge_fact_rows(root: Path, states: dict[str, str]) -> list[dict]:
    facts: dict[str, list[dict]] = {}
    for event in ledger_events_in_seq_order(root, "supervision"):
        payload = event.get("payload")
        if not isinstance(payload, dict) or event.get("type") not in MERGE_FACT_EVENTS:
            continue
        envelope = payload.get("envelope")
        if isinstance(envelope, str) and envelope:
            facts.setdefault(envelope, []).append(payload)
    rows: list[dict] = []
    for envelope_id in sorted(states):
        if states[envelope_id] != "POST_MERGE_VERIFIED":
            continue
        rows.extend(_merge_fact_errors(
            root, envelope_id, facts.get(envelope_id) or []))
    return rows


def _merge_fact_errors(root: Path, envelope_id, payloads: list[dict]) -> list[dict]:
    if not is_safe_id(envelope_id, PACKAGE_ID_RE):
        return []
    _, envelope = _read_json_object(root / "supervision" / "envelopes" / f"{envelope_id}.json")
    env = envelope if isinstance(envelope, dict) else {}
    attestation = _merge_attestation_errors(env, envelope_id, payloads)
    commits = [payload["merge_commit"].strip() for payload in payloads
               if isinstance(payload.get("merge_commit"), str) and payload["merge_commit"].strip()]
    event_commit = commits[-1] if commits else ""
    env_commit = env.get("merge_commit")
    env_commit = env_commit.strip() if isinstance(env_commit, str) else ""
    if not payloads:
        return [_merge_fact_row(envelope_id, "MERGE or MERGE_HISTORICAL event", "no merge event")] + attestation
    if _strict_merge_fact(env, envelope_id):
        fact_ok = (all(commit == env_commit for commit in commits)
                   and event_commit == env_commit != "")
    else:
        fact_ok = bool(event_commit) != bool(env_commit) or event_commit == env_commit != ""
    if not fact_ok:
        return [_merge_fact_row(envelope_id, "ledger merge_commit == envelope merge_commit",
                                f"ledger={event_commit!r} envelope={env_commit!r}")] + attestation
    return _merge_parent_errors(root, envelope_id, env, event_commit or env_commit) + attestation


def _merge_attestation_errors(env: dict, envelope_id, payloads: list[dict]) -> list[dict]:
    """PILOT-080: a 081+ verified envelope must attest how its MERGE landed.

    The pass is ``admin=true`` (audited state-only ``--admin``) or
    ``owner_approved=true`` (077+ owner gate); a recovered out-of-band merge and
    a ``MERGE_HISTORICAL`` backfill carry neither.  080 and earlier bootstrap.
    """
    number = envelope_number(env) or card_number(envelope_id) or 0
    if number < PILOT_081:
        return []
    if any(p.get("admin") is True or p.get("owner_approved") is True for p in payloads):
        return []
    return [{"kind": MERGE_UNATTESTED, "target": envelope_id,
             "expected": "MERGE with admin=true or owner_approved=true",
             "actual": "no MERGE event" if not payloads else "unattested"}]


def _strict_merge_fact(env: dict, envelope_id) -> bool:
    """True when both halves must name the same commit (base-side / 074+)."""
    return (env.get("base_side") is True
            or (card_number(envelope_id) or 0) >= PILOT_074)


def _merge_parent_errors(root: Path, envelope_id, env: dict, commit: str) -> list[dict]:
    if env.get("base_side") is not True:
        return []
    try:
        repo = resolve_repository(root, env.get("repository"))
    except SystemExit:
        return []
    if not repo.exists():
        return []
    resolved = git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}")
    if resolved.returncode != 0:
        return [_merge_fact_row(envelope_id, "resolvable merge commit", "unresolvable")]
    impl = env.get("implementation_head_sha")
    if not isinstance(impl, str) or not impl.strip():
        return [_merge_fact_row(envelope_id, "implementation_head_sha", "missing")]
    impl_sha = git(repo, "rev-parse", "--verify", f"{impl.strip()}^{{commit}}")
    if impl_sha.returncode != 0:
        return []
    parents = git(repo, "rev-list", "--parents", "-n", "1", resolved.stdout.strip()).stdout.split()
    if len(parents) < 3:
        return [_merge_fact_row(envelope_id, "merge commit with a second parent", "no second parent")]
    if parents[2] != impl_sha.stdout.strip():
        return [_merge_fact_row(envelope_id, impl_sha.stdout.strip(), parents[2])]
    return []
