"""Argument parser, command table and process entry point."""
from __future__ import annotations

import tower_arch_check
import argparse
import json
import os
import re
import spec_coverage
import spec_lint
import subprocess
import tower_post_merge
from pathlib import Path
from tower_common import (
    DEFAULT_ROOT, PACKAGE_ID_RE, TASK_ID_RE, MergeBlocked, _force_utf8_stdio,
    check_package_id, emit, fail, git, git_ok, is_safe_id, jdump, jload, now,
    repo_relative, resolve_repository,
)
from tower_ledger import (
    LedgerLockTimeout, append_supervision_ledger, cmd_task_ids_init,
    cmd_task_ids_reserve,
)
from tower_ledger_replay import (
    ENVELOPE_ABANDONABLE_STATUSES, ENVELOPE_ABANDONED_STATUS,
    ENVELOPE_MERGEABLE_STATUSES, ENVELOPE_TERMINAL_STATUSES,
    cmd_verify_ledger, is_legacy_envelope, ledger_events_naming, ledger_has_event,
    replay_envelope_statuses,
)
from tower_task import (
    ACCEPTANCE_KINDS, ACCEPTANCE_STATUSES, cmd_spec_approve, cmd_task_new,
    cmd_task_supersede,
)
from tower_authority_cmd import (
    authority_state_check, cmd_authority_require, cmd_authority_set,
)
from tower_profile import cmd_profile_check
from tower_shape import cmd_shape_check
from tower_campaign import cmd_campaign_check
from tower_dispatch import cmd_dispatch
from tower_delivery import cmd_completion_add, cmd_deliver
from tower_envelope import (
    append_recovery_events, cmd_checkback, cmd_envelope_new, cmd_queue_add,
    load_queue, load_supervision, merge_commit_errors, recover_actor,
    recover_merge_commit, save_queue,
)
from tower_handoff import (
    cmd_handoff_accept, cmd_handoff_activate, cmd_handoff_check, cmd_handoff_claim,
    cmd_handoff_new, cmd_handoff_receipt, cmd_handoff_status,
)
from tower_merge import cmd_merge, cmd_merge_check
from tower_arch import cmd_arch_graph
from tower_arch_check import cmd_arch_check
from tower_post_merge import (
    cmd_accept, cmd_acceptance_add, cmd_close, cmd_phase, cmd_post_merge,
    cmd_status, cmd_supervision_init, cmd_supervision_phase,
    cmd_supervision_status, cmd_task_next,
)
from tower_views import cmd_init, cmd_startup, cmd_wiring
from tower_lookup import cmd_check, cmd_hash, cmd_where
from tower_status import (
    STATUS_EVENTS, cmd_brief, cmd_status_archive, cmd_status_index,
    cmd_status_rollup, cmd_status_snapshot,
)
from tower_state_verify import cmd_state_verify


def cmd_spec_lint(root: Path, args) -> None:
    commands = set(cli_commands())
    strict = bool(getattr(args, "strict", False))
    if getattr(args, "dir", None) is None:
        # Default scan: specs/*.md plus root-level tower/policy@1 documents.
        result = spec_lint.lint_root(root, commands=commands, strict=strict)
        emit(result, 0 if result["ok"] else 2)
        return
    directory = Path(args.dir)
    if not directory.is_absolute():
        directory = root / directory
    result = spec_lint.lint_dir(
        directory,
        root=root,
        commands=commands,
        dir_label=args.dir,
        strict=strict,
    )
    emit(result, 0 if result["ok"] else 2)


def cmd_spec_coverage(root: Path, args) -> None:
    result = spec_coverage.evaluate(
        root,
        bindings_path=getattr(args, "bindings", None),
        tests_dir=getattr(args, "tests_dir", None),
    )
    emit(result, 0 if result["ok"] else 2)


ENVELOPE_ABANDON_EVENT = "ENVELOPE_ABANDON"

# PILOT-073: a recovery starts from a live envelope and may also *finish* a
# half-written one (the files already MERGED); nothing else can be recovered.
RECOVERABLE_STATUSES = frozenset(ENVELOPE_MERGEABLE_STATUSES | {"MERGED"})


def abandon_actor(root: Path, args) -> str:
    """The supervisor allowed to tombstone an envelope: mirrors ``merge``.

    Healthy authority, never the primary, pinned or registered supervisor.
    """
    authority = authority_state_check(root)
    if authority["errors"]:
        fail(authority["errors"])
    pinned = (authority["merge_authority"]
              if authority["status"] == "configured" else "")
    primary_id = (jload(root / "primary" / "CURRENT_STATE.json").get("primary")
                  or {}).get("id")
    supervisor = ((load_supervision(root).get("supervisor") or {}).get("id")
                  or "")
    expected = pinned or supervisor
    by = (getattr(args, "by", None) or "").strip() or expected
    if not by:
        fail(["no supervisor identity: pass --by or register a merge authority"])
    if by == primary_id:
        fail([f"primary cannot abandon an envelope: --by {by!r} equals "
              f"primary.id {primary_id!r}"])
    if expected and by != expected:
        fail([f"only {expected!r} may abandon envelopes, request {by!r}"])
    return str(by)


def abandon_target(root: Path, envelope_id: str) -> tuple[dict, dict, dict]:
    """Read envelope/queue and reject a state that cannot be abandoned.

    Read-only, so a refusal writes nothing.  A half-written ``ABANDONED`` side
    is accepted (a retry finishes it); terminal and ``DRAFT`` states are not.
    """
    path = root / "supervision" / "envelopes" / f"{envelope_id}.json"
    if not path.exists():
        fail([f"envelope not found: {envelope_id}"])
    env = jload(path)
    declared = env.get("envelope_id")
    if declared != envelope_id:
        fail([f"envelope identity matches request: file declares {declared!r}, "
              f"request {envelope_id!r}"])
    queue = load_queue(root)
    entry = next((e for e in queue.get("entries") or []
                  if isinstance(e, dict)
                  and e.get("envelope_id") == envelope_id), None)
    status, queued = env.get("status"), entry.get("status") if entry else None
    if status in ENVELOPE_TERMINAL_STATUSES or queued in ENVELOPE_TERMINAL_STATUSES:
        fail([f"envelope already {status or queued}; a merged envelope cannot "
              "be abandoned"])
    if entry is None:
        fail([f"envelope not queued: {envelope_id}"])
    if (ENVELOPE_ABANDONED_STATUS not in (status, queued)
            and (status not in ENVELOPE_ABANDONABLE_STATUSES
                 or queued not in ENVELOPE_ABANDONABLE_STATUSES)):
        fail([f"envelope status {status!r} / queue status {queued!r} cannot be "
              "abandoned (only WAITING/CORRECTION_REQUIRED/MERGE_BLOCKED/"
              "MERGING)"])
    return env, queue, entry


def cmd_envelope_abandon(root: Path, args) -> None:
    """Tombstone a failed envelope: queue + envelope + ledger, no deletes.

    Queue first, then the envelope, then the append-only ``ENVELOPE_ABANDON``
    event: every crash window is finishable, and a repeat writes nothing.
    """
    envelope_id = check_package_id(args.envelope, "envelope")
    reason = (args.reason or "").strip()
    if not reason:
        fail(["--reason must be a non-empty string"])
    by = abandon_actor(root, args)
    env, queue, entry = abandon_target(root, envelope_id)
    recorded = ledger_has_event(root, "supervision", ENVELOPE_ABANDON_EVENT,
                                envelope_id)
    if (env.get("status") == ENVELOPE_ABANDONED_STATUS
            and entry.get("status") == ENVELOPE_ABANDONED_STATUS and recorded):
        emit({"ok": True, "envelope": envelope_id,
              "status": ENVELOPE_ABANDONED_STATUS, "already": True})
        return
    entry["status"] = ENVELOPE_ABANDONED_STATUS
    save_queue(root, queue)
    env["status"] = ENVELOPE_ABANDONED_STATUS
    jdump(root / "supervision" / "envelopes" / f"{envelope_id}.json", env)
    if not recorded:
        append_supervision_ledger(root, ENVELOPE_ABANDON_EVENT, "supervision",
                                  {"envelope": envelope_id, "reason": reason,
                                   "by": by, "at": now()})
    emit({"ok": True, "envelope": envelope_id,
          "status": ENVELOPE_ABANDONED_STATUS, "by": by,
          "repaired": bool(recorded)})


def envelope_recover_layer_parsers(
        parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """PILOT-073: the ``envelope-recover`` surface for an out-of-band merge.

    Registered through the command-layer chain like abandon/review, so
    ``build_parser`` keeps its frozen PILOT-044 shape.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        recover = action.add_parser("envelope-recover")
        recover.add_argument("--envelope", required=True)
        recover.add_argument("--merge-commit", dest="merge_commit", required=True,
                             help="commit that landed on origin/<base>")
        recover.add_argument("--reason", required=True,
                             help="why the merge bypassed the merge gate")
        recover.add_argument("--by", default=None,
                             help="pinned supervisor id (default: the pin)")
        recover.add_argument("--historical", action="store_true",
                             help="PILOT-074: backfill the merge fact of a "
                                  "pre-074 POST_MERGE_VERIFIED envelope")
    return parser


def cmd_envelope_recover(root: Path, args) -> None:
    """PILOT-074 entry point: ``--historical`` selects the legacy backfill."""
    if getattr(args, "historical", False):
        cmd_envelope_recover_historical(root, args)
        return
    cmd_envelope_recover_merge(root, args)


def cmd_envelope_recover_merge(root: Path, args) -> None:
    """PILOT-073: record an out-of-band merge the ledger never saw.

    071's code landed on ``origin/main`` through a direct owner ``gh --admin``
    while the envelope stayed ``WAITING``: no ``MERGE`` event exists, so
    post-merge and the 069 supersede dead-ended.  Only the pinned merge
    authority may recover, and the named commit must resolve, be on the
    *freshly fetched* ``origin/<base>`` and contain the envelope's
    implementation head.  Success appends a recovered ``MERGE_START`` (unless
    the half state already carries one) and then ``MERGE`` (``merge_commit``,
    ``recovered=true``, ``by``, ``reason``), sets the envelope and queue to
    ``MERGED`` and never writes ``POST_MERGE_VERIFIED``.

    PILOT-075: an envelope whose recovered ``MERGE`` already landed (074: a
    ``CORRECTION_REQUIRED`` after a failed post-merge) is normalised in place --
    the envelope and queue become ``MERGED`` with the recorded commit and no
    second ``MERGE`` is written; the replay admits that one recovered source.

    PILOT-077: a ``CORRECTION_REQUIRED`` envelope whose ``MERGE`` predates the
    failures (076: a real merge, then ``POST_MERGE_FAILED`` rows and no
    recovered tail) replays to ``CORRECTION_REQUIRED``.  Flipping only the files
    leaves ``state-verify`` red, so recovery appends one recovered
    ``MERGE_START``/``MERGE`` tail after the failures, with the same commit the
    recorded ``MERGE`` names, to make the replay agree.  When the replay already
    says ``MERGED`` nothing is appended.

    A crash between those writes leaves a half state (files ``MERGED`` with no
    ledger, or only the recovered ``MERGE_START``); a retry finishes it with
    ``repaired=true`` and never duplicates an event.  Only the complete shape
    (files ``MERGED`` plus ``MERGE``) is refused as a duplicate.  Every refusal
    is read-only: exit 2 with zero writes.
    """
    envelope_id = check_package_id(args.envelope, "envelope")
    reason = (args.reason or "").strip()
    if not reason:
        fail(["--reason must be a non-empty string"])
    by = recover_actor(root, args)
    path, env, queue, entry, starts, merges = recover_target(root, envelope_id)
    replay = replay_envelope_statuses(root).get(envelope_id)
    reopened = bool(merges) and replay == "CORRECTION_REQUIRED"
    base = str(env.get("base") or "main")
    repo = resolve_repository(root, env.get("repository"))
    merge_commit = recover_merge_commit(repo, env, args.merge_commit, base)
    # A half state may already name the commit; a different one is not a repair
    # but a rewrite of history, and is refused before any write.
    recorded = [env.get("merge_commit"), entry.get("merge_commit")]
    recorded += [event.get("merge_commit") for event in merges]
    for value in recorded:
        if value not in (None, "") and value != merge_commit:
            fail([f"envelope {envelope_id} already records merge commit "
                  f"{value!r}, not {merge_commit!r}; recovery cannot rewrite "
                  "a merge"])
    if (env.get("status") == "MERGED" and entry.get("status") == "MERGED"
            and merges and not reopened):
        fail([f"envelope {envelope_id} already records a MERGE; nothing to "
              "recover"])
    repaired = bool(env.get("status") == "MERGED"
                    or entry.get("status") == "MERGED" or starts or merges)
    # The file writes are idempotent: a retry rewrites the same MERGED shape.
    entry["status"] = "MERGED"
    entry["merge_commit"] = merge_commit
    save_queue(root, queue)
    env.update({"status": "MERGED", "merge_commit": merge_commit})
    env.setdefault("merged_at", now())
    env.setdefault("supervisor", by)
    env.update({"recovered": True, "recovered_by": by, "recovery_reason": reason})
    jdump(path, env)
    if reopened:
        append_reopened_merge(root, envelope_id, starts, merge_commit, by, reason)
    else:
        append_recovery_events(root, envelope_id, starts, merges, merge_commit,
                               by, reason)
    emit({"ok": True, "envelope": envelope_id, "status": "MERGED",
          "merge_commit": merge_commit, "recovered": True, "by": by,
          "repaired": repaired, "reopened": reopened})


def append_reopened_merge(root: Path, envelope_id: str, starts: list[dict],
                          merge_commit: str, by: str, reason: str) -> None:
    """PILOT-077: put a recovered ``MERGE`` tail after the folding failures.

    The envelope already records its ``MERGE``, but a later
    ``POST_MERGE_FAILED`` still folds the replay to ``CORRECTION_REQUIRED``.
    One recovered ``MERGE_START``/``MERGE`` pair after that failure makes the
    ledger agree with the files; a retry that only lost the ``MERGE`` appends
    just that event.
    """
    if not any(event.get("recovered") is True for event in starts):
        append_supervision_ledger(root, "MERGE_START", "supervision",
                                  {"envelope": envelope_id, "supervisor": by,
                                   "recovered": True})
    append_supervision_ledger(root, "MERGE", "supervision",
                              {"envelope": envelope_id,
                               "merge_commit": merge_commit,
                               "recovered": True, "by": by, "reason": reason})


def cmd_envelope_recover_historical(root: Path, args) -> None:
    """PILOT-074: backfill the merge fact a pre-074 verified envelope lacks.

    Only a pre-074 ``POST_MERGE_VERIFIED`` envelope with no merge event (and no
    ``merge_commit``) qualifies.  The named commit is proved before any write:
    non-empty, resolvable, on ``origin/<base>`` and carrying the implementation
    head as its second parent.  Success records ``MERGE_HISTORICAL`` and the
    envelope/queue ``merge_commit``; the status, ``admin`` and the verified
    verdict are deliberately left untouched.  A retry finishes a half-write
    without appending a second event, and a different commit is refused as a
    history rewrite.
    """
    envelope_id = check_package_id(args.envelope, "envelope")
    reason = (args.reason or "").strip()
    if not reason:
        fail(["--reason must be a non-empty string"])
    by = recover_actor(root, args)
    path, env, queue, entry, historical = historical_target(root, envelope_id)
    base = str(env.get("base") or "main")
    repo = resolve_repository(root, env.get("repository"))
    errors = merge_commit_errors(repo, env, args.merge_commit, base)
    if errors:
        fail(errors)
    commit = args.merge_commit.strip()
    previous = [env.get("merge_commit"), entry.get("merge_commit")]
    if historical:
        previous.append(historical[0].get("merge_commit"))
    recorded = [value for value in previous
                if isinstance(value, str) and value.strip()]
    if any(value != commit for value in recorded):
        fail([f"envelope {envelope_id} already records merge commit "
              f"{recorded!r}, not {commit!r}; a backfill cannot rewrite history"])
    entry["merge_commit"] = commit
    save_queue(root, queue)
    env["merge_commit"] = commit
    jdump(path, env)
    if not historical:
        append_supervision_ledger(root, "MERGE_HISTORICAL", "supervision",
                                  {"envelope": envelope_id,
                                   "merge_commit": commit, "recovered": True,
                                   "historical": True, "by": by,
                                   "reason": reason})
    emit({"ok": True, "envelope": envelope_id, "status": env.get("status"),
          "merge_commit": commit, "historical": True, "recovered": True,
          "by": by, "repaired": bool(historical)})


def historical_target(root: Path, envelope_id: str):
    """Envelope/queue pair a historical backfill may touch; read-only refusals.

    The source and both halves must be ``POST_MERGE_VERIFIED``, the card must
    be pre-074 and no real ``MERGE`` may exist yet (that is post-merge's
    business).  One existing ``MERGE_HISTORICAL`` is the half-write a retry
    completes; a second one is ambiguous and is refused rather than guessed at.
    """
    path = root / "supervision" / "envelopes" / f"{envelope_id}.json"
    if not path.exists():
        fail([f"envelope not found: {envelope_id}"])
    env = jload(path)
    if env.get("envelope_id") != envelope_id:
        fail([f"envelope identity matches request: file declares "
              f"{env.get('envelope_id')!r}, request {envelope_id!r}"])
    if not is_legacy_envelope(env):
        fail([f"envelope {envelope_id} is not pre-074; a 074+ verification "
              "goes through post-merge and cannot be backfilled"])
    if env.get("status") != "POST_MERGE_VERIFIED":
        fail([f"envelope {envelope_id} status {env.get('status')!r} cannot be "
              "backfilled; source must be POST_MERGE_VERIFIED"])
    queue = load_queue(root)
    entry = next((item for item in queue.get("entries") or []
                  if isinstance(item, dict)
                  and item.get("envelope_id") == envelope_id), None)
    if entry is None:
        fail([f"envelope not queued: {envelope_id}"])
    if entry.get("status") != "POST_MERGE_VERIFIED":
        fail([f"queue status {entry.get('status')!r} cannot be backfilled; "
              "both halves must be POST_MERGE_VERIFIED"])
    if ledger_events_naming(root, "supervision", "MERGE", envelope_id):
        fail([f"envelope {envelope_id} already has a MERGE event; post-merge "
              "verifies it, the historical backfill only fills a missing fact"])
    historical = ledger_events_naming(root, "supervision", "MERGE_HISTORICAL",
                                      envelope_id)
    if len(historical) > 1:
        fail([f"envelope {envelope_id} has {len(historical)} MERGE_HISTORICAL "
              "events; refusing to guess which one to trust"])
    return path, env, queue, entry, historical


def recover_target(root: Path, envelope_id: str):
    """Envelope/queue pair plus its recovered events; read-only refusals.

    ``WAITING``/``CORRECTION_REQUIRED`` is a fresh recovery, ``MERGED`` is the
    half-write a retry completes.  More than one ``MERGE`` may exist only when
    every one of them records the same commit (PILOT-077 replays the recovered
    tail of a merged envelope); disagreeing or empty commits are ambiguous and
    are refused rather than guessed at.
    """
    path = root / "supervision" / "envelopes" / f"{envelope_id}.json"
    if not path.exists():
        fail([f"envelope not found: {envelope_id}"])
    env = jload(path)
    declared = env.get("envelope_id")
    if declared != envelope_id:
        fail([f"envelope identity matches request: file declares {declared!r}, "
              f"request {envelope_id!r}"])
    queue = load_queue(root)
    entry = next((e for e in queue.get("entries") or []
                  if isinstance(e, dict)
                  and e.get("envelope_id") == envelope_id), None)
    if entry is None:
        fail([f"envelope not queued: {envelope_id}"])
    for label, status in (("envelope", env.get("status")),
                          ("queue", entry.get("status"))):
        if status not in RECOVERABLE_STATUSES:
            fail([f"{label} status {status!r} cannot be recovered (only "
                  "WAITING/CORRECTION_REQUIRED, or MERGED to finish a "
                  "half-write)"])
    starts = ledger_events_naming(root, "supervision", "MERGE_START",
                                  envelope_id)
    merges = ledger_events_naming(root, "supervision", "MERGE", envelope_id)
    commits = [str(event.get("merge_commit") or "").strip() for event in merges]
    if merges and (not all(commits) or len(set(commits)) > 1):
        fail([f"envelope {envelope_id} has {len(merges)} MERGE events whose "
              "merge_commit values are empty or disagree; refusing to guess "
              "which one to trust"])
    return path, env, queue, entry, starts, merges


def envelope_abandon_layer_parsers(
        parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """PILOT-062: the ``envelope-abandon`` tombstone surface.

    Registered here, not in ``build_parser``: the PILOT-044 parser keeps its
    size, exactly like the review and acceptance layers.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        abandon = action.add_parser("envelope-abandon")
        abandon.add_argument("--envelope", required=True)
        abandon.add_argument("--reason", required=True)
        abandon.add_argument("--by", default=None,
                             help="supervisor id (default: pinned merge authority)")
    return parser


def supersede_layer_parsers(
        parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """PILOT-071: the owner-only ``task-supersede`` lifecycle exit.

    Registered through the command-layer chain like the abandon/review layers,
    so ``build_parser`` keeps its frozen PILOT-044 shape.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        supersede = action.add_parser("task-supersede")
        supersede.add_argument("--task", required=True)
        supersede.add_argument("--by-task", dest="by_task", required=True)
        supersede.add_argument("--reason", required=True)
        supersede.add_argument("--by", required=True)
    return parser


def status_layer_parsers(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Register the PILOT-046 status commands on the PILOT-045 parser."""
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        snapshot = action.add_parser("status-snapshot")
        snapshot.add_argument("--task", required=True)
        snapshot.add_argument("--event", required=True,
                              choices=list(STATUS_EVENTS))
        snapshot.add_argument("--note")
        snapshot.add_argument("--tests", type=int)
        snapshot.add_argument("--at")
        action.add_parser("status-index")
        rollup = action.add_parser("status-rollup")
        rollup.add_argument("--week", required=True)
        archive = action.add_parser("status-archive")
        archive.add_argument("--before", required=True)
    return parser


def position_layer_parsers(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Register the PILOT-047 ``where`` command on the command-layer parser."""
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        where = action.add_parser("where")
        where.add_argument("--json", action="store_true",
                           help="machine view: tower/position@1 JSON only")
        where.add_argument("--md", action="store_true",
                           help="Markdown wrapper around the human view")
    return parser


def arch_layer_parsers(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Register the PILOT-048 ``arch-check`` / ``arch-graph`` subcommands."""
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        action.add_parser("arch-check")
        graph = action.add_parser("arch-graph")
        graph.add_argument("--json", action="store_true",
                           help="machine view: tower/arch-graph@1 JSON only")
    return parser


def profile_layer_parsers(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Register the PILOT-052 ``profile-check`` subcommand."""
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        check = action.add_parser("profile-check")
        check.add_argument("--file", default=None,
                           help="PROFILE path (default: state/PROFILE-TOWER-DSH.md)")
        check.add_argument("--object", default=None,
                           help="object id, read as state/PROFILE-<id>.md")
    return parser


COMMAND_LAYER_HANDLERS = {
    "campaign-check": cmd_campaign_check, "brief": cmd_brief,
    "status-snapshot": cmd_status_snapshot, "status-index": cmd_status_index,
    "status-rollup": cmd_status_rollup, "status-archive": cmd_status_archive,
    "where": cmd_where, "arch-check": cmd_arch_check,
    "arch-graph": cmd_arch_graph, "profile-check": cmd_profile_check,
    "acceptance-add": cmd_acceptance_add,
    "envelope-abandon": cmd_envelope_abandon,
    "envelope-recover": cmd_envelope_recover,
    "task-supersede": cmd_task_supersede}


TASK_IDS_HANDLERS = {"task-ids-init": cmd_task_ids_init,
                     "task-ids-reserve": cmd_task_ids_reserve}


def authority_has_roles(root: Path) -> bool:
    """PILOT-076: the authority model declares its ``roles`` block."""
    try:
        model = jload(root / "shared" / "AUTHORITY_MODEL.json")
    except (OSError, ValueError):
        return False
    return isinstance(model, dict) and isinstance(model.get("roles"), dict)


def authority_github_logins(root: Path) -> tuple:
    """PILOT-076: ``(owner, primary)`` GitHub logins from the authority model."""
    try:
        roles = jload(root / "shared" / "AUTHORITY_MODEL.json").get("roles") or {}
    except (OSError, ValueError):
        return "", ""

    def login(role: str) -> str:
        entry = roles.get(role) if isinstance(roles, dict) else None
        value = entry.get("github_login") if isinstance(entry, dict) else None
        return value.strip() if isinstance(value, str) else ""

    return login("owner"), login("primary_control_tower")


def authority_login_errors(logins: tuple) -> list[str]:
    """PILOT-076: both GitHub logins are required and must differ."""
    owner, primary = logins
    errors = [f"shared/AUTHORITY_MODEL.json: roles.{role}.github_login is not "
              "configured"
              for role, value in (("owner", owner),
                                  ("primary_control_tower", primary)) if not value]
    if owner and owner == primary:
        errors.append(f"shared/AUTHORITY_MODEL.json: owner.github_login "
                      f"{owner!r} equals primary_control_tower.github_login")
    return errors


def cmd_authority_check_with_model(root: Path, args) -> None:
    """PILOT-076: ``authority-check`` plus the model's GitHub login rules."""
    result = authority_state_check(root)
    errors = list(result["errors"])
    checks = list(result["checks"])
    if authority_has_roles(root):
        login_errors = authority_login_errors(authority_github_logins(root))
        errors += login_errors
        checks.append({"name": "authority github logins", "ok": not login_errors,
                       "detail": "; ".join(login_errors)
                       or "distinct owner/primary logins"})
    emit({"ok": not errors, "status": result["status"],
          "requirement": "required" if result["required"] else "optional",
          "required": result["required"], "checks": checks},
         0 if not errors else 2)


def authority_owner_name(root: Path) -> str:
    """PILOT-076: the registered owner name (model first, primary state next)."""
    nodes = []
    for path in (root / "shared" / "AUTHORITY_MODEL.json",
                 root / "primary" / "CURRENT_STATE.json"):
        try:
            nodes.append(jload(path))
        except (OSError, ValueError):
            nodes.append({})
    model_owner = ((nodes[0] or {}).get("roles") or {}).get("owner") or {}
    state_owner = (nodes[1] or {}).get("owner") or {}
    return str((model_owner or state_owner).get("name") or "").strip()


def pr_view_login(value) -> str:
    """PILOT-076: one ``gh pr view`` login field (object or bare string)."""
    value = value.get("login") if isinstance(value, dict) else value
    return value.strip() if isinstance(value, str) else ""


def pr_view_approved(stdout: str):
    """PILOT-076: ``(author, APPROVED logins)`` from ``gh pr view --json``."""
    try:
        data = json.loads(stdout)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    reviews = data.get("reviews")
    approved = [pr_view_login(item.get("author")) for item in
                (reviews if isinstance(reviews, list) else [])
                if isinstance(item, dict)
                and str(item.get("state") or "").upper() == "APPROVED"]
    return pr_view_login(data.get("author")), approved


def owner_approval_errors(logins: tuple, stdout: str) -> list[str]:
    """PILOT-076: why ``gh pr view`` output is not the owner's approval."""
    view = pr_view_approved(stdout)
    if view is None:
        return ["owner approval: gh pr view output is not JSON"]
    owner, primary = logins
    author, approved = view
    errors = [f"shared/AUTHORITY_MODEL.json: roles.{role}.github_login is not "
              "configured"
              for role, value in (("owner", owner), ("primary", primary))
              if not value]
    if owner and owner == primary:
        errors.append(f"owner approval: owner {owner!r} equals the primary login")
    if author == owner:
        errors.append("self-approval: the pull-request author is the owner "
                      "account")
    if owner not in approved:
        errors.append(f"owner approval: no APPROVED review by {owner!r}")
    if primary in approved:
        errors.append("owner approval: the primary control tower may not approve")
    return errors


def git_author_name(root: Path) -> str:
    """PILOT-076: the tower repository's git author name ('' = unpinned).

    The repo-local ``user.name`` is the identity a commit of the tower state
    would be made as; a global-only or template identity is not the tower's, so
    it is treated as unknown and the check is skipped.
    """
    cp = git(root, "config", "--local", "user.name")
    return cp.stdout.strip() if cp.returncode == 0 else ""


def same_person(actor: str, author: str) -> bool:
    """PILOT-076: ``actor`` names the same person as a git author string."""
    tokens = [token for token in re.split(r"[^0-9a-z_.-]+", author.casefold())
              if token]
    return actor.casefold() in tokens


def stamp_authority_identity(root: Path, args) -> Path:
    """PILOT-076: resolve the authority identity once, before dispatch.

    The merge gate consumes ``args.owner_approval`` and the ``accept`` /
    ``post-merge`` writes consume ``args.by``, exactly like the PILOT-067
    base-sync audit is handed to ``merge`` through ``args``.  Both writers also
    require the git author to be the same person as the owner (an unknown git
    author, e.g. a host without ``user.name``, keeps the old behaviour).
    """
    args.authority_logins = authority_github_logins(root)
    args.owner_approval = lambda stdout: owner_approval_errors(
        args.authority_logins, stdout)
    if args.cmd in ("accept", "post-merge"):
        owner = authority_owner_name(root)
        requested = (getattr(args, "by", None) or "").strip()
        if owner and requested and requested != owner:
            fail([f"{args.cmd}: --by {requested!r} != registered owner "
                  f"{owner!r}"])
        actor = requested or owner
        author = git_author_name(root)
        if actor and author and not same_person(actor, author):
            fail([f"{args.cmd}: git author {author!r} != registered owner "
                  f"{actor!r}"])
        args.by = actor
    return root


# PILOT-077: the post-merge test run freezes the tower state it verifies.
# ``TOWER_POST_MERGE`` marks every child of the run, and
# ``TOWER_POST_MERGE_ROOT`` names the live tower the entry layer protects.
POST_MERGE_ENV = "TOWER_POST_MERGE"
POST_MERGE_ROOT_ENV = "TOWER_POST_MERGE_ROOT"
POST_MERGE_STATE_FILES = ("supervision/MERGE_QUEUE.json",
                          "ledger/supervision.jsonl", "primary/TASK_BOARD.json")


def isolated_child_env(root: Path | None) -> dict[str, str]:
    """The child environment of an isolated post-merge test run."""
    child_env = dict(os.environ)
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    child_env[POST_MERGE_ENV] = "1"
    child_env[POST_MERGE_ROOT_ENV] = str(root) if root is not None else ""
    return child_env


def snapshot_state(root: Path, env: dict) -> dict[str, bytes | None]:
    """Byte snapshot of the tower state the verification tests must only read.

    Every ``supervision/envelopes/*.json`` file, the merge queue, the
    supervision ledger, the task board and the verified task's own record are
    captured; ``None`` records a file that did not exist yet.
    """
    paths = [root / name for name in POST_MERGE_STATE_FILES]
    paths += sorted((root / "supervision" / "envelopes").glob("*.json"))
    task = env.get("task")
    if isinstance(task, str) and is_safe_id(task, TASK_ID_RE):
        paths.append(root / "tasks" / task / "record.json")
    return {path.relative_to(root).as_posix():
            path.read_bytes() if path.is_file() else None for path in paths}


def restore_state(root: Path, snapshot: dict[str, bytes | None]) -> list[str]:
    """Rewrite the snapshot bytes and drop envelope files the tests added.

    Returns the tower-root-relative paths that actually had to be changed, so
    a caller can report whether a child tried to write state it must only read.
    """
    changed = []
    for key, data in snapshot.items():
        path = root / key
        if data is not None and (not path.is_file() or path.read_bytes() != data):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            changed.append(key)
        elif data is None and path.is_file():
            path.unlink()
            changed.append(key)
    for path in (root / "supervision" / "envelopes").glob("*.json"):
        if path.relative_to(root).as_posix() not in snapshot:
            path.unlink()
            changed.append(path.relative_to(root).as_posix())
    return changed


def isolated_test_run(argv, cwd, root, env) -> subprocess.CompletedProcess:
    """Run one post-merge suite on a frozen tower-state snapshot.

    The snapshot is taken before the child starts and restored in a
    ``finally`` block, so the suites observe one stable ``MERGED`` state and
    the failure path writes ``CORRECTION_REQUIRED`` onto clean state instead of
    onto whatever a test left behind.
    """
    snapshot = snapshot_state(root, env) if root is not None else {}
    try:
        return subprocess.run(
            argv, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=isolated_child_env(root))
    finally:
        restore_state(root, snapshot) if root is not None else None


# The domain layer owns *when* the two post-merge suites run; the entry layer
# owns *how* their state is isolated, so the runner is installed here.
tower_post_merge.TEST_RUNNER = isolated_test_run


# Commands that only read the tower.  While post-merge runs its suites, the
# live tower state is a frozen snapshot, so the entry layer lets these through
# and refuses every other command that resolves to that root.
POST_MERGE_READ_ONLY_COMMANDS = frozenset({
    "arch-check", "arch-graph", "authority-check", "brief", "campaign-check",
    "check", "handoff-status", "hash", "profile-check", "shape-check",
    "spec-coverage", "spec-lint", "startup", "state-verify", "status",
    "supervision-status", "verify-ledger", "where", "wiring",
})


def post_merge_isolation_errors(root: Path, args) -> list[str]:
    """PILOT-077: why this command would write the tower under test.

    ``post-merge`` runs its suites with ``TOWER_POST_MERGE=1`` and names the
    live tower in ``TOWER_POST_MERGE_ROOT``.  A command that resolves to that
    root may then only read it -- the fixture roots the suites build are
    unaffected -- and overwriting the shape baseline stays a write even though
    ``shape-check`` is otherwise read-only.
    """
    if os.environ.get(POST_MERGE_ENV) != "1":
        return []
    live = os.environ.get(POST_MERGE_ROOT_ENV) or ""
    if not live or Path(live).resolve() != Path(root).resolve():
        return []
    if args.cmd in POST_MERGE_READ_ONLY_COMMANDS:
        if args.cmd == "shape-check" and getattr(args, "write_baseline", False):
            return [f"{args.cmd}: post-merge isolation forbids rewriting the "
                    "shape baseline of the live tower"]
        return []
    return [f"{args.cmd}: post-merge isolation keeps the live tower {root} "
            "read-only while its tests run (TOWER_POST_MERGE=1)"]


def command_handlers() -> dict:
    """The dispatch table: the layered handlers over the base command map."""
    return {**COMMAND_LAYER_HANDLERS, **TASK_IDS_HANDLERS,
        "init": cmd_init, "wiring": cmd_wiring, "startup": cmd_startup,
        "status": cmd_status, "phase": cmd_phase, "task-new": cmd_task_new, "check": cmd_check,
        "spec-approve": cmd_spec_approve,
        "task-next": cmd_task_next,
        "hash": cmd_hash, "dispatch": cmd_dispatch, "deliver": cmd_deliver,
        "completion-add": cmd_completion_add,
        "checkback": cmd_checkback, "accept": cmd_accept, "close": cmd_close,
        "supervision-init": cmd_supervision_init, "supervision-status": cmd_supervision_status,
        "supervision-phase": cmd_supervision_phase,
        "handoff-new": cmd_handoff_new, "handoff-check": cmd_handoff_check,
        "handoff-claim": cmd_handoff_claim, "handoff-accept": cmd_handoff_accept,
        "handoff-receipt": cmd_handoff_receipt, "handoff-activate": cmd_handoff_activate,
        "handoff-status": cmd_handoff_status,
        "envelope-new": cmd_envelope_new, "queue-add": cmd_queue_add,
        "merge-check": cmd_merge_check, "merge": cmd_merge_with_base_sync, "post-merge": cmd_post_merge,
        "verify-ledger": cmd_verify_ledger,
        "state-verify": cmd_state_verify,
        "authority-check": cmd_authority_check_with_model,
        "authority-set": cmd_authority_set,
        "authority-require": cmd_authority_require,
        "spec-lint": cmd_spec_lint,
        "spec-coverage": cmd_spec_coverage, "shape-check": cmd_shape_check,
    }


def dispatch_command(root: Path, args) -> None:
    """Enforce the root and isolation contract, then run the command handler."""
    if not root.exists():
        fail([f"root not found: {root}"])
    errors = post_merge_isolation_errors(root, args)
    if errors:
        fail(errors)
    try:
        command_handlers()[args.cmd](root, args)
    except LedgerLockTimeout as exc:
        fail([str(exc)])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Tower/DSH file-backed control-plane CLI")
    p.add_argument("--root", default=str(DEFAULT_ROOT))
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init")
    sub.add_parser("wiring")
    sub.add_parser("startup")
    sub.add_parser("status")
    sub.add_parser("supervision-init")
    sub.add_parser("supervision-status")
    sub.add_parser("handoff-status")
    vl = sub.add_parser("verify-ledger")
    vl.add_argument("--ledger", default="all",
                    choices=["primary", "supervision", "all"])

    sub.add_parser("state-verify")
    shp = sub.add_parser("shape-check")
    shp.add_argument("--write-baseline", action="store_true")
    sub.add_parser("authority-check")
    aset = sub.add_parser("authority-set")
    aset.add_argument("--supervisor", required=True,
                      help="registered supervisor id that becomes merge authority")
    aset.add_argument("--decision", required=True,
                      help="decision id recorded in state and ledger")
    aset.add_argument("--by", required=True,
                      help="must equal primary/CURRENT_STATE.json owner.name")
    aset.add_argument("--note")

    areq = sub.add_parser("authority-require")
    areq.add_argument("--decision", required=True,
                      help="decision id recorded in the policy and ledger")
    areq.add_argument("--by", required=True,
                      help="must equal primary/CURRENT_STATE.json owner.name")
    sl = sub.add_parser("spec-lint")
    sl.add_argument("--dir", default=None,
                    help="lint one directory (default: root specs/ plus root policy docs)")
    sl.add_argument("--strict", action="store_true",
                    help="enable strict structural checks (opt-in)")

    sc = sub.add_parser("spec-coverage")
    sc.add_argument("--bindings", default=None,
                    help="bindings module (default: tools/tests/clause_bindings.py)")
    sc.add_argument("--tests-dir", default=None,
                    help="test directory to scan (default: tools/tests)")

    hn = sub.add_parser("handoff-new")
    hn.add_argument("--package", required=True)
    hn.add_argument("--task", help="task id to capture (default: derived selection)")
    hn.add_argument("--envelope", help="merge-queue envelope id (default: derived selection)")

    hc = sub.add_parser("handoff-check")
    hc.add_argument("--package", required=True)

    hcl = sub.add_parser("handoff-claim")
    hcl.add_argument("--package", required=True)
    hcl.add_argument("--controller", required=True)

    ha = sub.add_parser("handoff-accept")
    ha.add_argument("--package", required=True)
    ha.add_argument("--controller", required=True)

    hr = sub.add_parser("handoff-receipt")
    hr.add_argument("--package", required=True)
    hr.add_argument("--controller", required=True)
    hr.add_argument("--note")

    hv = sub.add_parser("handoff-activate")
    hv.add_argument("--package", required=True)
    hv.add_argument("--controller", required=True)

    sp = sub.add_parser("supervision-phase")
    sp.add_argument("--phase", required=True)
    sp.add_argument("--next")

    en = sub.add_parser("envelope-new")
    en.add_argument("--task", required=True)
    en.add_argument("--file", required=True)

    qa = sub.add_parser("queue-add")
    qa.add_argument("--envelope", required=True)

    mc = sub.add_parser("merge-check")
    mc.add_argument("--envelope", required=True)

    mg = sub.add_parser("merge")
    mg.add_argument("--envelope", required=True)
    mg.add_argument("--role", required=True, choices=["supervisor"])
    mg.add_argument("--supervisor", required=True)
    mg.add_argument("--mode", default="local", choices=["local", "pr"],
                    help="local merge (default) or PR-mode merge through gh")
    mg.add_argument("--remote", default="origin",
                    help="git remote used by --mode pr (default: origin)")
    mg.add_argument("--check-timeout", dest="check_timeout", type=int, default=900,
                    help="seconds bounding every gh step of a PR merge: "
                         "auth status, pr create, pr view, pr checks and "
                         "pr merge (default: 900)")
    mg.add_argument("--check-interval", dest="check_interval", type=int, default=10,
                    help="seconds between retries while a new PR reports no "
                         "checks yet, within --check-timeout (default: 10)")

    pm = sub.add_parser("post-merge")
    pm.add_argument("--envelope", required=True, help="envelope id; the file is looked up at the repository root for a branch-side envelope and under the tower root for a base-side one")
    pm.add_argument("--result", default="PASS", choices=["PASS", "FAIL"])
    pm.add_argument("--note")

    ph = sub.add_parser("phase")
    ph.add_argument("--phase", required=True)
    ph.add_argument("--next")

    t = sub.add_parser("task-new")
    t.add_argument("--spec", required=True)

    tn = sub.add_parser("task-next")
    tn.add_argument("--task", required=True)
    tn.add_argument("--next", required=True)

    c = sub.add_parser("check")
    c.add_argument("--task", required=True)
    c.add_argument("--phase", required=True,
                   choices=["spec", "ready", "dispatch", "deliver", "review", "accept", "close"])

    sa = sub.add_parser("spec-approve")
    sa.add_argument("--task", required=True)
    sa.add_argument("--by", required=True)
    sa.add_argument("--note")

    h = sub.add_parser("hash")
    h.add_argument("path")

    d = sub.add_parser("dispatch")
    d.add_argument("--task", required=True)
    d.add_argument("--executor", required=True)
    d.add_argument("--worktree")
    d.add_argument("--kind", default="subagent",
                   help="executor kind recorded as provenance (default: subagent)")
    d.add_argument("--model", default=None,
                   help="model id recorded as provenance (optional)")
    d.add_argument("--parent", default=None,
                   help="parent session/agent id recorded as provenance (optional)")

    de = sub.add_parser("deliver")
    de.add_argument("--task", required=True)
    de.add_argument("--evidence", action="append", required=True)

    ca = sub.add_parser("completion-add")
    ca.add_argument("--task", required=True)
    ca.add_argument("--path", required=True,
                    help="tower-root-relative path the branch legitimately needs")
    ca.add_argument("--by", required=True,
                    help="must equal primary/CURRENT_STATE.json owner.name")
    ca.add_argument("--reason", required=True)
    ca.add_argument("--decision", required=True)

    cb = sub.add_parser("checkback")
    cb.add_argument("--task", required=True)
    cb.add_argument("--reviewer", required=True)
    cb.add_argument("--verdict", required=True, choices=["PASS", "FAIL"])
    cb.add_argument("--note")
    cb.add_argument("--structure", help="reviewer answers to the five structure questions")

    ac = sub.add_parser("accept")
    ac.add_argument("--task", required=True)
    ac.add_argument("--decision", required=True)
    ac.add_argument("--note")

    cl = sub.add_parser("close")
    cl.add_argument("--task", required=True)
    return command_layer_parsers(p)


def dispatch_campaign_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """PILOT-050: add ``--campaign`` to the existing ``dispatch`` subparser.

    The argument is registered here, not in ``build_parser``, so the frozen
    PILOT-044 parser keeps its shape while the command layer grows the
    dispatch surface.  Returns ``parser`` so the caller can keep chaining.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        dispatch = action.choices.get("dispatch")
        if dispatch is not None:
            dispatch.add_argument(
                "--campaign", default=None,
                help="campaign id this dispatch belongs to (required while a "
                     "single campaign is active)")
    return parser


def task_ids_layer_parsers(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Register the PILOT-057 id-registry subcommands.

    ``build_parser`` and the PILOT-044/045 command layer keep their frozen
    shape; this layer owns only its own two subcommands and returns ``parser``
    so the caller can keep chaining.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        action.add_parser("task-ids-init")
        reserve = action.add_parser("task-ids-reserve")
        reserve.add_argument("--id", required=True)
        reserve.add_argument("--title", required=True)
        reserve.add_argument("--spec", default=None)
    return parser


def review_layer_parsers(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """PILOT-058: the structured-review flags on the existing ``checkback``.

    ``build_parser`` is frozen at its PILOT-044 size, so the new arguments are
    registered here, the same way ``dispatch_campaign_parser`` grows dispatch.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        checkback = action.choices.get("checkback")
        if checkback is not None:
            checkback.add_argument("--head", default=None,
                                   help="reviewed head (default: worktree HEAD)")
            checkback.add_argument("--base", default=None,
                                   help="reviewed base (default: dispatch.base_sha)")
            checkback.add_argument("--scope", action="append", default=[],
                                   help="reviewed path (repeatable)")
            checkback.add_argument("--finding", action="append", default=[],
                                   help="review finding (repeatable)")
    return parser


def base_sync_layer_parsers(
        parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """PILOT-067: the ``--allow-state-ahead`` flag on the existing ``merge``.

    Same layering as the review flags: ``build_parser`` keeps its PILOT-044
    size, and this layer owns only the one explicit, audited escape hatch for a
    base branch that advanced with state-only changes.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        merge = action.choices.get("merge")
        if merge is not None:
            merge.add_argument(
                "--allow-state-ahead", dest="allow_state_ahead",
                action="store_true",
                help="allow an audited --admin merge when the base advanced "
                     "with state-only paths only (ledger/<name>.jsonl direct "
                     "children, supervision/MERGE_QUEUE.json, both "
                     "CURRENT_STATE.json files, primary/ and "
                     "supervision/registries/, and this card's "
                     "supervision/envelopes/<ENV>.json)")
    return parser


# PILOT-067: the base-sync policy behind ``merge --mode pr``.  The tower root
# usually lives in a sub-directory of the merge repository ("repository": ".."),
# so base-only paths are classified after stripping that prefix; anything
# outside it is code/docs by default.
# PILOT-081 (P0-4): state-only is the *delivery trust root* and nothing else.
# 068/073 had let the governance artifacts themselves ride an audited
# ``--admin``: ``tasks/`` (TASK.md, REVIEW, ACCEPTANCE, evidence),
# ``state/`` (AUTHORITY.json, SHAPE-BASELINE.json), ``pilot/*.spec.json``,
# ``merge-envelopes/`` and ``command/campaigns/**`` all bypassed PR code
# review.  Only the direct append-only ledgers (``ledger/<name>.jsonl``), the
# merge queue, the two CURRENT_STATE files, the four registries and *this
# card's* envelope survive here; every other path is code/docs and
# ``base_sync_audit`` exits 2 for it.
STATE_ONLY_PREFIXES = ("ledger/",
                       "supervision/MERGE_QUEUE.json",
                       "primary/CURRENT_STATE.json",
                       "supervision/CURRENT_STATE.json",
                       "primary/registries/",
                       "supervision/registries/")
STATE_ONLY_LEDGER_DIR = "ledger/"
STATE_ONLY_LEDGER_SUFFIX = ".jsonl"
STATE_ONLY_ENVELOPE_DIR = "supervision/envelopes/"
# PILOT-080: a *resolved* base tip meaning "the remote proves this ref does not
# exist" (``ls-remote --exit-code`` = 2).  It only ever matches itself, so an
# absent base that appears during the checks is still a base move.  A transport
# failure stays ``""`` (unresolved) and is always refused.
BASE_ABSENT = "ref-absent"


def tower_repo_prefix(root: Path, repo: Path) -> str:
    """Repo-relative prefix of the tower root (``""`` when they coincide)."""
    relative = repo_relative(repo, root)
    return f"{relative}/" if relative else ""


def state_only_ledger_path(inside: str) -> bool:
    """PILOT-081: exactly ``ledger/<name>.jsonl`` -- a direct child only.

    The ledger guard (PILOT-079) only ever reads the direct ``*.jsonl`` files
    of ``ledger/``; anything nested below it (``ledger/sub/evil.jsonl``) is a
    new, unguarded artifact and must stay code/docs.  ``name`` is one path
    component: no ``/`` and at least one character before the suffix.
    """
    if not inside.startswith(STATE_ONLY_LEDGER_DIR):
        return False
    name = inside[len(STATE_ONLY_LEDGER_DIR):]
    return ("/" not in name
            and name.endswith(STATE_ONLY_LEDGER_SUFFIX)
            and len(name) > len(STATE_ONLY_LEDGER_SUFFIX))


def state_only_base_path(inside: str, envelope_id: str) -> bool:
    """True when a tower-relative path is base-sync state (PILOT-081).

    ``ledger/`` only matches a direct ``ledger/<name>.jsonl``.  The registry
    entries end in ``/`` and match as a prefix.  File entries match exactly --
    a ``MERGE_QUEUE.json.bak`` or a ``CURRENT_STATE.json.orig`` is a new
    artifact, not the reviewed state.
    """
    for name in STATE_ONLY_PREFIXES:
        if name == STATE_ONLY_LEDGER_DIR:
            if state_only_ledger_path(inside):
                return True
        elif name.endswith("/"):
            if inside.startswith(name):
                return True
        elif inside == name:
            return True
    return state_only_envelope_path(inside, envelope_id)


def state_only_envelope_path(inside: str, envelope_id: str) -> bool:
    """PILOT-081: only *this card's* ``supervision/envelopes/<ENV>.json``.

    Another envelope id is a governance artifact of another card and stays
    code/docs; so does any other file in ``supervision/envelopes/``.  An
    envelope id that is not a plain package id (``/`` or ``..``) never
    matches, even if a path happened to spell it out.
    """
    if not envelope_id or not is_safe_id(envelope_id, PACKAGE_ID_RE):
        return False
    return inside == f"{STATE_ONLY_ENVELOPE_DIR}{envelope_id}.json"


def classify_base_paths(paths: list[str], prefix: str,
                        envelope_id: str = "") -> tuple[list[str], list[str]]:
    """Split base-only paths into ``(state_only, code_docs)``.

    A path is state-only only when it sits under the tower prefix and its
    tower-relative spelling is one of :data:`STATE_ONLY_PREFIXES` or exactly
    ``supervision/envelopes/<envelope_id>.json`` for the envelope the merge is
    for.  Everything else -- ``tasks/`` (REVIEW, ACCEPTANCE, evidence),
    ``state/``, ``pilot/`` (specs included), ``merge-envelopes/``, other
    envelopes, tools, arch, root docs, or anything outside the tower -- is
    code/docs.  The default is the strict side, so an unclassifiable path can
    never earn ``--admin``.
    """
    state: list[str] = []
    code: list[str] = []
    for raw in paths:
        path = str(raw).replace("\\", "/")
        inside = path[len(prefix):] if path.startswith(prefix) else ""
        if state_only_base_path(inside, str(envelope_id or "")):
            state.append(path)
        else:
            code.append(path)
    return state, code


def base_ahead_paths(repo: Path, impl_head: str, base: str = "main",
                     remote: str = "origin") -> list[str]:
    """Repo-relative paths ``<remote>/<base>`` gained after the fork point.

    PILOT-070: the fork point is ``merge-base(impl_head, tip)`` of the
    envelope's *implementation* head, never the current ``HEAD``.  A failed
    fetch yields ``[]``: the policy stays dormant, so an unverified base can
    never earn ``--admin``.  PILOT-080 also needs the tip itself; it is
    returned by :func:`base_ahead_and_tip`.
    """
    return base_ahead_and_tip(repo, impl_head, base, remote)[1]


def fetch_base_tip(repo: Path, base: str = "main", remote: str = "origin") -> str:
    """PILOT-080: fresh ``<remote>/<base>`` tip, ``BASE_ABSENT`` or ``""``.

    A failed fetch is resolved only when the remote proves the ref does not
    exist (``ls-remote --exit-code`` = 2): absent before and absent after is an
    unchanged base, while absent -> present during the checks is a move.  An
    unconfigured remote is likewise "no base anywhere" (the branch push in
    ``pr_remote_merge`` fails first, before any gh call).  A transport failure
    leaves ``""``; the gate refuses it on both sides.
    """
    if git(repo, "fetch", "--quiet", remote, base).returncode == 0:
        cp = git(repo, "rev-parse", "FETCH_HEAD")
        return cp.stdout.strip() if cp.returncode == 0 else ""
    if git(repo, "remote", "get-url", remote).returncode != 0:
        return BASE_ABSENT
    missing = git(repo, "ls-remote", "--exit-code", "--heads", remote, base)
    return BASE_ABSENT if missing.returncode == 2 else ""


def base_ahead_and_tip(repo: Path, impl_head: str, base: str = "main",
                       remote: str = "origin") -> tuple[str, list[str]]:
    """PILOT-080: one fetch -> ``(<remote>/<base> tip, base-ahead paths)``.

    The tip is the preflight fact the PR merge re-checks after the checks wait.
    ``""`` (unresolved) is refused by :func:`base_sync_audit`; ``BASE_ABSENT``
    is a resolved state with no ahead paths.
    """
    tip = fetch_base_tip(repo, base, remote)
    if not tip or tip == BASE_ABSENT:
        return tip, []
    return tip, base_paths_between(repo, impl_head, tip)


def base_paths_between(repo: Path, impl_head: str, tip: str) -> list[str]:
    """Repo-relative paths ``tip`` gained after ``impl_head`` forked from it."""
    if not impl_head or not tip:
        return []
    try:
        common = git_ok(repo, "merge-base", impl_head, tip)
        if common == tip:
            return []
        changed = git_ok(repo, "diff", "--name-only", common, tip)
    except Exception:
        return []
    return [line.strip() for line in changed.splitlines() if line.strip()]


def merge_envelope_for_gate(root: Path, args) -> dict | None:
    """The envelope a ``merge --mode pr`` request names, or ``None``.

    Only a request that ``cmd_merge`` could actually merge qualifies: same
    envelope id, not already resumed or merged.  Anything else is left for
    ``cmd_merge`` to report, so the preflight never replaces the merge gate's
    own verdict.
    """
    if (getattr(args, "mode", "local") or "local") != "pr":
        return None
    envelope_id = str(getattr(args, "envelope", "") or "")
    path = root / "supervision" / "envelopes" / f"{envelope_id}.json"
    if not is_safe_id(envelope_id, PACKAGE_ID_RE) or not path.is_file():
        return None
    try:
        env = jload(path)
    except (OSError, ValueError):
        return None
    if not isinstance(env, dict) or env.get("envelope_id") != envelope_id:
        return None
    if env.get("remote_merged") is True or env.get("status") in ENVELOPE_TERMINAL_STATUSES:
        return None
    return env


def base_sync_env(root: Path, args) -> dict | None:
    """The envelope to classify, when the checkout is its base branch too."""
    env = merge_envelope_for_gate(root, args)
    if env is None:
        return None
    try:
        current = git_ok(resolve_repository(root, env.get("repository")),
                         "rev-parse", "--abbrev-ref", "HEAD")
    except Exception:
        return None
    return env if current == str(env.get("base", "main")) else None


def base_sync_impl_head(repo: Path, env: dict, args) -> str:
    """PILOT-070: the envelope implementation head, or a fail-closed exit 2.

    A missing or unresolvable head never falls back to ``HEAD``: that fallback
    is exactly the bug that made base-ahead return ``[]`` for every merge.
    """
    head = env.get("implementation_head_sha")
    if not isinstance(head, str) or not head.strip():
        fail([f"envelope {args.envelope} has no implementation_head_sha; "
              "base-ahead is computed from the envelope implementation head "
              "and never falls back to HEAD"])
    head = head.strip()
    try:
        git_ok(repo, "rev-parse", "--verify", f"{head}^{{commit}}")
    except Exception:
        fail([f"envelope implementation_head_sha {head!r} is not a "
              f"resolvable commit in {repo}; base-ahead is computed from the "
              "envelope implementation head and never falls back to HEAD"])
    return head


def base_sync_audit(root: Path, args) -> dict:
    """PILOT-067/070/080: refuse or audit ``merge --mode pr`` when base advanced.

    The audit is recorded even when the base did not move: PILOT-080 stores the
    fetched ``base_tip`` there so the merge can re-check the base after the
    checks wait, when a stale tip would invalidate its ``--admin`` decision.
    The base-ahead comparison starts at the envelope's
    ``implementation_head_sha`` (PILOT-070), never the current ``HEAD``; a
    missing or unresolvable head is a fail-closed exit 2.

    A base that moved with code/docs exits 2 even with ``--allow-state-ahead``;
    a state-only base without the flag exits 2 too.  PILOT-081 passes the
    request's envelope id into the classifier, so only *this card's*
    ``supervision/envelopes/<ENV>.json`` can join the state-only set.  Nothing
    is written before either refusal, so the queue, the envelope and both
    ledgers stay untouched.
    """
    env = base_sync_env(root, args)
    if env is None:
        return {}
    base = str(env.get("base", "main"))
    remote = getattr(args, "remote", None) or "origin"
    repo = resolve_repository(root, env.get("repository"))
    impl_head = base_sync_impl_head(repo, env, args)
    tip, ahead = base_ahead_and_tip(repo, impl_head, base, remote)
    if not tip:
        fail([f"cannot resolve a trusted tip for {remote}/{base} (envelope "
              f"{args.envelope}); the PR merge is refused without a base to "
              "re-check after the checks wait"])
    audit = {"base_tip": tip}
    if not ahead:
        return audit
    state, code = classify_base_paths(
        ahead, tower_repo_prefix(root, repo),
        str(getattr(args, "envelope", "") or ""))
    if code:
        fail([f"base {remote}/{base} advanced with code/docs changes: "
              f"{', '.join(code)}; run 'git rebase {remote}/{base}', update the "
              f"envelope implementation_head_sha and the review head, and "
              f"re-run review; --admin is never allowed for code/docs"])
    if not getattr(args, "allow_state_ahead", False):
        fail([f"base {remote}/{base} advanced with state-only changes: "
              f"{', '.join(state)}; pass --allow-state-ahead to merge with an "
              f"audited --admin, or rebase onto {remote}/{base}"])
    audit.update({"base_sync": "state-only", "base_ahead_paths": state,
                  "admin": True})
    return audit


def require_base_unchanged(repo: Path, env: dict, args) -> None:
    """PILOT-080: refuse a PR merge whose base tip moved or is untrusted.

    ``--match-head`` pins only the PR head and the preflight tip is up to
    ``--check-timeout`` old.  The entry layer hands this re-check to
    ``pr_remote_merge`` through ``args.base_recheck``; it runs after the checks
    and before ``gh pr merge``, so any movement -- or an empty tip on either
    side -- blocks with no ``MERGE`` and no ``remote_merged``.
    """
    base = str(env.get("base", "main"))
    remote = getattr(args, "remote", None) or "origin"
    expected = str((getattr(args, "base_sync_audit", None) or {}).get("base_tip") or "")
    current = fetch_base_tip(repo, base, remote)
    if not expected or not current:
        raise MergeBlocked(
            "base-toctou", "base-unresolved",
            f"base {remote}/{base} tip is unresolved: preflight "
            f"{expected or '(unresolved)'}, now {current or '(unresolved)'}")
    if current != expected:
        raise MergeBlocked(
            "base-toctou", "base-moved",
            f"base {remote}/{base} moved during the checks wait: preflight "
            f"{expected}, now {current}")


def cmd_merge_with_base_sync(root: Path, args) -> None:
    """PILOT-067/080: run the base-sync preflight, then the real merge.

    The preflight is read-only, so a refusal leaves the queue, the envelope and
    both ledgers exactly as it found them.  The audit it hands over through
    ``args`` is the only thing that can make ``gh pr merge`` use ``--admin``;
    the base-tip re-check is handed over the same way and fails closed when it
    is missing.
    """
    args.base_sync_audit = base_sync_audit(root, args)
    args.base_recheck = lambda repo, env: require_base_unchanged(repo, env, args)
    cmd_merge(root, args)


def acceptance_layer_parsers(
        parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """PILOT-059: the ``acceptance-add`` command and accept's manual flag.

    Same layering as ``review_layer_parsers``: ``build_parser`` keeps its
    PILOT-044 size, and this layer owns only its own surface.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        accept = action.choices.get("accept")
        if accept is not None:
            accept.add_argument(
                "--allow-manual-pending", action="store_true",
                help="owner decision to leave manual items pending (each needs a note)")
        add = action.add_parser("acceptance-add")
        add.add_argument("--task", required=True)
        add.add_argument("--id", required=True)
        add.add_argument("--kind", required=True, choices=list(ACCEPTANCE_KINDS))
        add.add_argument("--status", required=True,
                         choices=list(ACCEPTANCE_STATUSES))
        add.add_argument("--note", default="")
        add.add_argument("--replace", action="store_true",
                         help="update an existing id (kind may not change)")
    return parser


def envelope_base_side_layer_parsers(
        parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """PILOT-063: the ``--base-side`` flag on the existing ``envelope-new``.

    The envelope commit lives on the base branch, so this layer registers only
    the flag; ``build_parser`` keeps its PILOT-044 size.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        envelope_new = action.choices.get("envelope-new")
        if envelope_new is not None:
            envelope_new.add_argument(
                "--base-side", dest="base_side", action="store_true",
                help="envelope commit is on base; the implementation branch "
                     "carries only code")
    return parser


def owner_actor_layer_parsers(
        parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """PILOT-076: the ``--by`` owner identity on ``accept`` and ``post-merge``.

    Same layering as the other post-044 flags: ``build_parser`` keeps its
    frozen size, and this layer owns only the actor the write is attributed to
    (default: the authority model's ``roles.owner.name``).
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for name in ("accept", "post-merge"):
            command = action.choices.get(name)
            if command is not None:
                command.add_argument(
                    "--by", default=None,
                    help="owner identity recorded on the write (default: the "
                         "authority model's roles.owner.name)")
    return parser


def command_layer_parsers(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Register the PILOT-045 commands on the parser built by ``build_parser``.

    The base parser stays at its PILOT-044 size on purpose: ``shape-check``
    freezes every existing function in ``state/SHAPE-BASELINE.json``, so the
    command layer adds its subcommands here instead of growing
    ``build_parser``.  Returns ``parser`` so ``build_parser`` can tail-call it.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        cc = action.add_parser("campaign-check")
        cc.add_argument("--strict", action="store_true",
                        help="treat warnings (W1/W2) as errors")
        action.add_parser("brief")
    dispatch_campaign_parser(parser)
    review_layer_parsers(parser)
    return owner_actor_layer_parsers(base_sync_layer_parsers(envelope_recover_layer_parsers(envelope_base_side_layer_parsers(envelope_abandon_layer_parsers(supersede_layer_parsers(profile_layer_parsers(
        arch_layer_parsers(position_layer_parsers(status_layer_parsers(acceptance_layer_parsers(task_ids_layer_parsers(parser))))))))))))


def cli_commands() -> list[str]:
    """Every registered towerctl subcommand, derived from build_parser()."""
    parser = build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return sorted(action.choices)
    return []


def main() -> None:
    args = build_parser().parse_args()
    _force_utf8_stdio()
    root = stamp_authority_identity(Path(args.root).resolve(), args)
    dispatch_command(root, args)


# The parser owns the command list; arch-check reads it through this
# registry so the domain layer never imports the entry layer.
tower_arch_check.CLI_COMMANDS = set(cli_commands())
