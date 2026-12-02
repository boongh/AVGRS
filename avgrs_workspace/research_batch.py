from abc import ABC, abstractmethod
from uuid import UUID, uuid4

RESEARCH_PHASE = [
    "Exploration",
    "Hypothesise",
    "Implementation",
    "Semantic Verification",
    "Benchmarking",
    "Analysis",
    "Reporting",
    "Completed",
]


class ResearchPipelineScheduler(ABC):
    def __init__(
        self,
    ):

        self.id = id
        self.name = name
        self.research_phase = research_phase

    def get_name(self) -> str:
        return self.name

    def get_research_phase(self) -> str:
        return self.research_phase

    def set_research_phase(self, research_phase: str):
        if research_phase in RESEARCH_PHASE:
            self.research_phase = research_phase
        else:
            raise ValueError(f"Invalid research phase: {research_phase}")
