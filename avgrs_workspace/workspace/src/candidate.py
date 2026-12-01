import math

import torch
from torch import nn

from src.interface import BaseLearner, TaskSpec


class CandidateLearner(BaseLearner):
    """Baseline continual-learning SGD MLP learner."""

    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        super().__init__(spec, hparams)
        input_dim = math.prod(spec.input_shape)
        hidden_dim = int(self.hparams.get("hidden_dim", 128))
        lr = float(self.hparams.get("lr", 0.01))
        momentum = float(self.hparams.get("momentum", 0.0))

        self.device = torch.device(spec.device)
        self.model = nn.Sequential(
            nn.Flatten(),
            nn.Linear(input_dim, hidden_dim),
            nn.ReLU(),
            nn.Linear(hidden_dim, hidden_dim),
            nn.ReLU(),
            nn.Linear(hidden_dim, spec.num_classes),
        ).to(self.device)
        self.optimizer = torch.optim.SGD(self.model.parameters(), lr=lr, momentum=momentum)
        self.criterion = nn.CrossEntropyLoss()
        self.current_task_id: int | None = None

    def on_task_start(self, task_id: int) -> None:
        self.current_task_id = task_id

    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float:
        self.model.train()
        x_dev = x.to(self.device)
        y_dev = y.to(self.device)
        self.optimizer.zero_grad()
        logits = self.model(x_dev)
        loss = self.criterion(logits, y_dev)
        loss.backward()
        self.optimizer.step()
        return float(loss.detach().item())

    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor:
        self.model.eval()
        with torch.no_grad():
            x_dev = x.to(self.device)
            return self.model(x_dev)

    def on_task_end(self, task_id: int) -> None:
        self.current_task_id = None
