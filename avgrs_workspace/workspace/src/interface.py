from abc import ABC, abstractmethod
from dataclasses import dataclass

import torch


@dataclass(frozen=True)
class TaskSpec:
    input_shape: tuple[int, ...]
    num_classes: int
    num_tasks: int
    device: str


class BaseLearner(ABC):
    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        self.spec = spec
        self.hparams = dict(hparams)

    @abstractmethod
    def on_task_start(self, task_id: int) -> None: ...

    @abstractmethod
    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float: ...

    @abstractmethod
    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor: ...

    @abstractmethod
    def on_task_end(self, task_id: int) -> None: ...
