---
description: Enforces immutability of workspace/src/interface.py and workspace/tests/smoke_test.py across research iterations.
always_on: true
---

# Interface Lock Rule

`workspace/src/interface.py` and `workspace/tests/smoke_test.py` are **immutable contracts** during research iterations.

## Locked Interface (`workspace/src/interface.py`)
- `TaskSpec(input_shape: tuple[int, ...], num_classes: int, num_tasks: int, device: str)` (`@dataclass(frozen=True)`)
- `BaseLearner(ABC)`:
  - `__init__(self, spec: TaskSpec, hparams: dict) -> None`
  - `on_task_start(self, task_id: int) -> None`
  - `train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float`
  - `predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor`
  - `on_task_end(self, task_id: int) -> None`

## Enforcement
1. `tools/pre_tool_guard.py` enforces the worktree jail on `avgrs-worker` and unbound/non-privileged sessions (denying unbound sessions and denying writes outside `worktrees/<exp_id>/src/` or targeting `src/interface.py` or `tests/smoke_test.py`; non-worker AVGRS roles bypass this worker jail).
2. `tools/stop_hook.py` verifies byte-for-byte immutability of both `worktrees/<exp_id>/src/interface.py` and `worktrees/<exp_id>/tests/smoke_test.py` against `workspace/` before running AST checks, `ruff`, and `pytest`.
3. Candidates must support both task-aware (`task_id: int`) and task-agnostic (`task_id=None`) inference in `predict()`.
