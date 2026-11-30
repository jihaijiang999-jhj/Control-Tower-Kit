# PILOT-080 — admin TOCTOU 复检 + 带外合并检测

- Status: `ready`
- Authority: `workspace_write`
- Worktree: `pilot/worktrees/PILOT-080`

## Scope

- pr_remote_merge：push/PR/checks 后，gh pr merge 前 fetch origin base，比较 preflight base tip；变化则 MergeBlocked(base-toctou) 零 MERGE
- preflight 记录 base_tip 到 args/base_sync_audit（无 base 变化也记录）
- MERGE payload 增加 admin、base_tip、owner_approved 字段；076 owner gate 的通过结果写入 owner_approved
- state-verify：081+ verified envelope 必须有 MERGE 且 admin=true 或 owner_approved=true，否则 merge_unattested；080 及以前 bootstrap 例外
- 补测试：base 前进拒绝；无变化通过；带外 recovered 080 例外/081 drift；admin 字段写入
- 不改 074 merge_fact_gate、075 recover、076 owner gate、077 隔离

## Allowed paths

- `pilot/worktrees/PILOT-080/tower-dsh/tools/tower_merge.py`
- `pilot/worktrees/PILOT-080/tower-dsh/tools/tower_cli.py`
- `pilot/worktrees/PILOT-080/tower-dsh/tools/tower_ledger_replay.py`
- `pilot/worktrees/PILOT-080/tower-dsh/tools/tests/test_admin_toctou.py`
- `pilot/worktrees/PILOT-080/tower-dsh/tools/tests/test_merge_attestation.py`

## Forbidden

- network
- external dependencies
- changes outside the task worktree
- merge
- production access
- weakening owner gate
- allowing base change during checks

## Acceptance

- cd pilot/worktrees/PILOT-080/tower-dsh && python -B tools/run_tests.py 全部通过，Ran N >= 871 + 新增用例数（main 基线 871）
- base 在 checks 期间前进 -> merge exit 2，零 MERGE/零 remote_merged
- base 未变 -> merge 0，MERGE payload 有 admin/base_tip/owner_approved
- 080 带外 recovered 不 drift；081 fixture 带外 verified -> merge_unattested
- 真实塔 81/76 drift []；arch 18；profile 11/0；shape 0；080 PR 审计 admin
