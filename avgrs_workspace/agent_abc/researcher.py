from avgrs_workspace.agent_abc.agents_base import Agent, AgentResponse


class ResearchAgent(Agent):
    def __init__(self, name: str, research_phase: str):
        super().__init__(name, research_phase)

    def run(self) -> AgentResponse:
        """
        Run the research agent.


        Returns:
            Status: AgentResponse
                "staus": "success" or "failure"
                "data": None
        """
        # Implement the logic for running the research agent here

        return AgentResponse(status="success", data=None)
