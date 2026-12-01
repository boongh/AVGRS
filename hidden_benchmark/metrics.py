"""Continual learning metric calculations (accuracy, BWT, forgetting, plasticity)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any


def _validate_accuracy_matrix(matrix: Sequence[Sequence[float]]) -> list[list[float]]:
    if not matrix:
        raise ValueError("Accuracy matrix must be non-empty.")
    num_tasks = len(matrix)
    validated: list[list[float]] = []
    for row_idx, row in enumerate(matrix):
        if len(row) != num_tasks:
            raise ValueError(
                f"Accuracy matrix must be square ({num_tasks}x{num_tasks}); "
                f"row {row_idx} has length {len(row)}."
            )
        clean_row: list[float] = []
        for col_idx, val in enumerate(row):
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise TypeError(
                    f"Accuracy entry [{row_idx}][{col_idx}] must be numeric, got {type(val).__name__}."
                )
            fval = float(val)
            if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
                raise ValueError(
                    f"Accuracy entry [{row_idx}][{col_idx}] must be finite in [0.0, 1.0], got {fval}."
                )
            clean_row.append(fval)
        validated.append(clean_row)
    return validated


def compute_cl_metrics(accuracy_matrix: Sequence[Sequence[float]]) -> dict[str, Any]:
    """Compute standard continual-learning metrics from a T x T accuracy matrix R.

    R[i][j] is the evaluation accuracy on task j immediately after training on task i.
    """
    mat = _validate_accuracy_matrix(accuracy_matrix)
    num_tasks = len(mat)
    final_row = mat[num_tasks - 1]

    avg_accuracy = sum(final_row) / num_tasks
    diag = [mat[i][i] for i in range(num_tasks)]
    plasticity_mean = sum(diag) / num_tasks

    if num_tasks == 1:
        bwt = 0.0
        forgetting = 0.0
    else:
        bwt = sum(final_row[j] - mat[j][j] for j in range(num_tasks - 1)) / (num_tasks - 1)
        forgetting_terms: list[float] = []
        for j in range(num_tasks - 1):
            peak_prev = max(mat[k][j] for k in range(j, num_tasks - 1))
            forgetting_terms.append(max(0.0, peak_prev - final_row[j]))
        forgetting = sum(forgetting_terms) / (num_tasks - 1)

    plasticity_drop_task: int | None = None
    baseline_diag = diag[0]
    for task_idx in range(1, num_tasks):
        if diag[task_idx] < 0.50 and (baseline_diag - diag[task_idx]) > 0.25:
            plasticity_drop_task = task_idx + 1
            break

    # Bounded composite ranking score in [0.0, 1.0]:
    # strictly increases with avg_accuracy and penalizes forgetting.
    primary_score = max(0.0, min(1.0, avg_accuracy * (1.0 - 0.5 * forgetting)))

    return {
        "avg_accuracy": avg_accuracy,
        "bwt": bwt,
        "backward_transfer": bwt,
        "forgetting": forgetting,
        "forgetting_rate": forgetting,
        "primary_score": primary_score,
        "plasticity_mean": plasticity_mean,
        "plasticity_drop_task": plasticity_drop_task,
        "task_accuracy_matrix": mat,
    }
