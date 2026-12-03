from uuid import UUID, uuid4

from avgrs_workspace.agent_abc.researcher import ResearchAgent
from avgrs_workspace.agent_abc.ResearchRedteam import ResearchRedteamAgent
from avgrs_workspace.agent_abc.synthesis import SynthesisAgent
from avgrs_workspace.agent_abc.verifier import VerifierAgent
from avgrs_workspace.agent_abc.worker import WorkerAgent

RESEARCH_PHASE = [
    "Initializating",
    "Exploring",
    "Hypothesising",
    "Implementing",
    "Semantic Verifying",
    "Benchmarking",
    "Analysing",
    "Completed",
]


class ResearchPipelineScheduler:
    """
    A scheduler for single pipeline of agents.
    """

    def __init__(
        self,
        *,
        hypothesis_agent: ResearchAgent,
        redteam_agent: ResearchRedteamAgent,
        max_hypothesis_iterations: int = 3,
        worker_agent: WorkerAgent,
        semantic_verifier_agent: VerifierAgent,
        max_worker_iterations: int = 3,
        synthesis_agent: SynthesisAgent,
    ):
        self.id: UUID = uuid4()
        self.state = RESEARCH_PHASE[0]
        self.max_hypothesis_iterations = max_hypothesis_iterations
        self.max_worker_iterations = max_worker_iterations

        self.agents = {
            "hypothesis_agent": hypothesis_agent,
            "redteam_agent": redteam_agent,
            "worker_agent": worker_agent,
            "semantic_verifier_agent": semantic_verifier_agent,
            "synthesis_agent": synthesis_agent,
        }

    def get_state(self) -> str:
        return self.state

    def next_state(self) -> str:
        """
        Move to the next state in the research pipeline.

        Returns:
            str: The new state after moving to the next state.
        """
        current_index = RESEARCH_PHASE.index(self.state)
        if current_index < len(RESEARCH_PHASE) - 1:
            self.state = RESEARCH_PHASE[current_index + 1]
        return self.state

    def previous_state(self) -> str:
        """
        Move to the previous state in the research pipeline.

        Returns:
            str: The new state after moving to the previous state.
        """
        current_index = RESEARCH_PHASE.index(self.state)
        if current_index > 0:
            self.state = RESEARCH_PHASE[current_index - 1]
        return self.state

    def static_check(self) -> str:
        """
        Perform a static check and smoke test on code written by workers


        Returns:
            str: The result of the static check.
        """
        # Implement the logic for static checking here
        return "ok"

    def run(self) -> str:
        """
        Run the research pipeline scheduler.
        """

        # Pick zero or one seed node from the known methods
        # Prepare a worktree for the research pipeline

        for i in range(self.max_hypothesis_iterations):
            if self.agents["hypothesis_agent"].run().get_status() != "ok":
                return "Hypothesis agent failed"

            if self.agents["redteam_agent"].run().get_status() == "ok":
                break

        for _ in range(self.max_worker_iterations):
            if self.agents["worker_agent"].run().get_status() != "ok":
                return "Worker agent failed"

            if self.static_check() != "ok":
                # If static check fails, continue to the next iteration
                # Feed error back to the worker agent for corrections
                continue

            if self.agents["semantic_verifier_agent"].run().get_status() == "ok":
                break
