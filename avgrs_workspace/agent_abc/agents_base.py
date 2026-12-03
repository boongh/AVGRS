from abc import ABC, abstractmethod
from typing import Any
from uuid import UUID, uuid4


class AgentResponse:
    def __init__(self, status: str, data: Any = None):
        self.status: str = status
        self.data: Any = data

    def get_status(self) -> str:
        return self.status

    def get_data(self) -> Any:
        return self.data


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
    def run(self) -> AgentResponse:
        """
        Run the agent.

        Returns:
            str: The status of agent execution.
        """
        pass
