from avgrs_workspace.agent_abc.agents_base import Agent, AgentResponse


class SynthesisAgent(Agent):
    def __init__(self, name: str, research_phase: str):
        super().__init__(name, research_phase)

    def run(self) -> AgentResponse:  # ty: ignore[invalid-implicit-return-in-function-with-stub-body]
        """
        Run the synthesis agent.

        Returns:
            Status: None
        """
        # Implement the logic for running the synthesis agent here
        pass
