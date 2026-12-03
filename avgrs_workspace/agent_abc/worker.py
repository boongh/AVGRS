from avgrs_workspace.agent_abc.agents_base import Agent, AgentResponse


class WorkerAgent(Agent):
    def __init__(self, name: str, research_phase: str):
        super().__init__(name, research_phase)

    def run(self) -> AgentResponse:
        """
        Run the worker agent.

        Returns:
            Status: AgentResponse
                "status": "success" or "failure"
                "data": None
        """
        # Implement the logic for running the worker agent here

        return AgentResponse(status="success", data=None)
