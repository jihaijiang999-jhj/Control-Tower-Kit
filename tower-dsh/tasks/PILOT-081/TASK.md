# PILOT-081 — state-only 白名单收窄到账本/队列/本卡信封

- Status: `ready`
- Authority: `workspace_write`
- Worktree: `pilot/worktrees/PILOT-081`

## Scope

- STATE_ONLY_PREFIXES 只保留 ledger/、supervision/MERGE_QUEUE.json、primary/CURRENT_STATE.json、supervision/CURRENT_STATE.json、primary/registries/、supervision/registries/
- 本卡 envelope：仅 supervision/envelopes/<args.envelope>.json 算 state-only；其他 ENV 一律 code
- tasks/、state/、pilot/（含 *.spec.json）全部 code；REVIEW/ACCEPTANCE/TASK.md/evidence/authority/shape 基线不可走 admin
- base_sync_audit 传 envelope_id；classify_base_paths 增加参数
- 测试：允许集 0；tasks/state/pilot/其他 envelope 均 code 2；本卡 envelope 0
- 081 自身 direct admin bootstrap；082 起 owner 门

## Allowed paths

- `pilot/worktrees/PILOT-081/tower-dsh/tools/tower_cli.py`
- `pilot/worktrees/PILOT-081/tower-dsh/tools/tests/test_base_sync.py`
- `pilot/worktrees/PILOT-081/tower-dsh/tools/tests/test_state_only_whitelist.py`

## Forbidden

- network
- external dependencies
- changes outside the task worktree
- merge
- production access
- allowing tasks/state/pilot as state-only

## Acceptance

- cd pilot/worktrees/PILOT-081/tower-dsh && python -B tools/run_tests.py 全部通过，Ran N >= 882 + 新增用例数（main 基线 882）
- 本卡 envelope/ledger/queue 0；tasks/REVIEW/ACCEPTANCE/state/pilot spec 均 code -> 2
- 其他任务 envelope -> code 2
- 081 自身 direct admin bootstrap；未来 082 必须 owner gate；真实塔 81/77 drift []
