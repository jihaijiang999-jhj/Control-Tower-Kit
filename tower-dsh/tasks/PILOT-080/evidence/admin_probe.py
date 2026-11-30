"""PILOT-080 admin probe: the base TOCTOU re-check and the attestation rule.

Read-only probe used as evidence; it builds throw-away git repositories under
``%TEMP%`` and never touches tower state.  Run from the tower root::

    python -B scratch/admin_probe.py
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import tower_cli  # noqa: E402
import tower_ledger_replay as replay  # noqa: E402
from tower_common import MergeBlocked  # noqa: E402

GIT_ID = {
    "GIT_AUTHOR_NAME": "Tower Probe",
    "GIT_AUTHOR_EMAIL": "probe@example.invalid",
    "GIT_COMMITTER_NAME": "Tower Probe",
    "GIT_COMMITTER_EMAIL": "probe@example.invalid",
}


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ID}
    cp = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                        text=True, encoding="utf-8", env=env)
    if cp.returncode != 0:
        raise SystemExit(f"git {args} failed: {cp.stdout}{cp.stderr}")
    return cp.stdout.strip()


def build_repo(base: Path) -> tuple[Path, Path, str]:
    """A repo with one base commit, a bare origin and that base pushed."""
    repo, origin = base / "repo", base / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True,
                   capture_output=True)
    repo.mkdir(parents=True)
    git(repo, "init")
    git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    base_sha = git(repo, "rev-parse", "HEAD")
    git(repo, "remote", "add", "origin", str(origin).replace("\\", "/"))
    git(repo, "push", "origin", "main")
    return repo, origin, base_sha


def expect_block(label: str, repo: Path, audit: dict, reason: str) -> None:
    args = argparse.Namespace(base_sync_audit=audit)
    try:
        tower_cli.require_base_unchanged(repo, {"base": "main"}, args)
    except MergeBlocked as exc:
        assert exc.phase == "base-toctou", exc.phase
        assert exc.reason == reason, (exc.reason, reason)
        print(f"{label} -> BLOCKED phase={exc.phase} reason={exc.reason}")
        print(f"  detail: {exc.detail}")
        return
    raise SystemExit(f"FAIL: {label} was not blocked")


def probe_toctou() -> None:
    with tempfile.TemporaryDirectory(prefix="probe-toctou-") as tmp:
        repo, origin, base_sha = build_repo(Path(tmp))
        args = argparse.Namespace(base_sync_audit={"base_tip": base_sha})
        tower_cli.require_base_unchanged(repo, {"base": "main"}, args)
        print(f"toctou unchanged base -> PASS (tip {base_sha[:12]})")

        (repo / "advance.txt").write_text("base moved\n", encoding="utf-8")
        git(repo, "checkout", "-b", "base-move")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "base moved during checks")
        moved = git(repo, "rev-parse", "HEAD")
        git(repo, "push", "origin", "base-move:main")
        git(repo, "checkout", "main")
        expect_block("toctou moved base", repo, {"base_tip": base_sha},
                     "base-moved")

        # Preflight had no trusted tip: empty ``base_tip`` never passes.
        expect_block("toctou empty preflight tip", repo, {}, "base-unresolved")

        # The remote is reachable but cannot answer: a transport failure.
        git(repo, "remote", "set-url", "origin",
            str(Path(tmp) / "gone.git"))
        expect_block("toctou fetch transport failure", repo,
                     {"base_tip": base_sha}, "base-unresolved")

        # A base ref the remote proves absent is resolved, not a bypass: the
        # same sentinel passes, but absent -> present is still a move.
        fresh = Path(tmp) / "fresh.git"
        subprocess.run(["git", "init", "--bare", str(fresh)], check=True,
                       capture_output=True)
        repo2 = Path(tmp) / "repo2"
        repo2.mkdir()
        git(repo2, "init")
        git(repo2, "symbolic-ref", "HEAD", "refs/heads/main")
        (repo2 / "a.txt").write_text("a\n", encoding="utf-8")
        git(repo2, "add", "-A")
        git(repo2, "commit", "-m", "base")
        git(repo2, "remote", "add", "origin", str(fresh).replace("\\", "/"))
        absent = tower_cli.fetch_base_tip(repo2, "main", "origin")
        print(f"absent base ref -> {absent!r} (resolved, not a failure)")
        tower_cli.require_base_unchanged(
            repo2, {"base": "main"},
            argparse.Namespace(base_sync_audit={"base_tip": absent}))
        print("absent base ref unchanged -> PASS")
        (repo2 / "b.txt").write_text("appeared\n", encoding="utf-8")
        git(repo2, "add", "-A")
        git(repo2, "commit", "-m", "base appeared during the checks")
        git(repo2, "push", "origin", "main")
        expect_block("absent base ref appearing", repo2,
                     {"base_tip": absent}, "base-moved")


def probe_attestation() -> None:
    env = {"task": "PILOT-080", "envelope_id": "ENV-PILOT-080"}
    row = replay._merge_attestation_errors
    payload = [{"envelope": "ENV-PILOT-080", "merge_commit": "a" * 40,
                "recovered": True}]
    print(f"080 out-of-band recovered -> {row(env, 'ENV-PILOT-080', payload) or 'exempt'}")
    env81 = {"task": "PILOT-081", "envelope_id": "ENV-PILOT-081"}
    payload81 = [{"envelope": "ENV-PILOT-081", "merge_commit": "a" * 40,
                  "recovered": True}]
    rows = row(env81, "ENV-PILOT-081", payload81)
    print(f"081 out-of-band recovered -> {rows}")
    assert rows and rows[0]["kind"] == "merge_unattested"
    attested = [dict(payload81[0], admin=True)]
    print(f"081 admin=true -> {row(env81, 'ENV-PILOT-081', attested) or 'attested'}")
    owned = [dict(payload81[0], owner_approved=True)]
    print(f"081 owner_approved=true -> "
          f"{row(env81, 'ENV-PILOT-081', owned) or 'attested'}")
    assert not row(env81, "ENV-PILOT-081", attested)
    assert not row(env81, "ENV-PILOT-081", owned)


if __name__ == "__main__":
    probe_toctou()
    probe_attestation()
    print("PROBE OK")
