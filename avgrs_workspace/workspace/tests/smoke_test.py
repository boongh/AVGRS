import inspect
import math

import pytest
import torch
from src.interface import BaseLearner, TaskSpec

from src import candidate


def _resolve_learner_cls() -> type[BaseLearner]:
    if hasattr(candidate, "CandidateLearner"):
        cls = candidate.CandidateLearner
        if isinstance(cls, type) and issubclass(cls, BaseLearner) and not inspect.isabstract(cls):
            return cls
    for _, obj in inspect.getmembers(candidate, inspect.isclass):
        if issubclass(obj, BaseLearner) and obj is not BaseLearner and not inspect.isabstract(obj):
            return obj
    raise AssertionError("No concrete BaseLearner subclass found in src.candidate")


@pytest.mark.parametrize(
    "input_shape",
    [
        pytest.param((1, 28, 28), id="1ch_28x28"),
        pytest.param((3, 32, 32), id="3ch_32x32"),
    ],
)
def test_candidate_learner_continual_smoke(input_shape: tuple[int, int, int]) -> None:
    learner_cls = _resolve_learner_cls()
    spec = TaskSpec(input_shape=input_shape, num_classes=10, num_tasks=2, device="cpu")
    learner = learner_cls(spec=spec, hparams={"hidden_dim": 64, "lr": 0.01})
    assert isinstance(learner, BaseLearner)

    batch_size = 8
    torch.manual_seed(42)

    for task_id in range(spec.num_tasks):
        learner.on_task_start(task_id)
        for _ in range(2):
            x = torch.randn(batch_size, *spec.input_shape, dtype=torch.float32)
            y = torch.randint(0, spec.num_classes, (batch_size,), dtype=torch.long)
            loss = learner.train_step(x, y, task_id)
            assert isinstance(loss, float)
            assert math.isfinite(loss)

        x_eval = torch.randn(batch_size, *spec.input_shape, dtype=torch.float32)
        preds_task = learner.predict(x_eval, task_id=task_id)
        assert isinstance(preds_task, torch.Tensor)
        assert preds_task.shape == (batch_size, spec.num_classes)
        assert torch.isfinite(preds_task).all()

        preds_agnostic = learner.predict(x_eval, task_id=None)
        assert isinstance(preds_agnostic, torch.Tensor)
        assert preds_agnostic.shape == (batch_size, spec.num_classes)
        assert torch.isfinite(preds_agnostic).all()

        learner.on_task_end(task_id)
