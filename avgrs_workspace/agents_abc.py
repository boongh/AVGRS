from abc import ABC, abstractmethod
from typing import Any
from uuid import UUID, uuid4


class Agent(ABC):
    def __init__(self, name: str, research_phase: str):
        self.id: UUID = uuid4()
        self.name: str = name

        # Handles which phase hint label
        self.research_phase = research_phase

    def get_name(self) -> str:
        return self.name

    def get_research_phase(self) -> str:
        return self.research_phase

    def set_research_phase(self, research_phase: str):
        self.research_phase = research_phase

    @abstractmethod
    def run(self):
        pass


class ResearchAgent(Agent):
    def __init__(self, name: str, research_phase: str):
        super().__init__(name, research_phase)

    def run(self) -> Any:
        raise NotImplementedError
