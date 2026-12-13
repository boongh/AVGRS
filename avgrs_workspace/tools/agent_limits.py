"""Conversation and tool budgets shared by the API and Codex transports."""

from dataclasses import dataclass

from ._common import DEFAULT_CONFIG, AgentError

FINAL_ANSWER = "Tool lookup budget reached. Do not call any more tools. Return the requested final answer now."


@dataclass
class AgentBudget:
    role: str
    max_turns: int
    max_rounds: int
    per_round: int
    max_calls: int
    turns: int = 0
    rounds: int = 0
    calls: int = 0
    round_calls: int = 0

    @classmethod
    def for_thread(cls, config, *, researcher, worker, verifier):
        if researcher:
            return cls.for_role(config, "researcher")
        if worker:
            return cls.for_role(config, "worker")
        return cls.for_role(config, "verifier" if verifier else "synthesizer")

    @classmethod
    def for_role(cls, config, role):

        def limit(key):
            return config.get(key, {}).get(role, DEFAULT_CONFIG[key][role])

        return cls(role, limit("max_agent_turns"), limit("max_tool_rounds"),
                   limit("max_tools_per_round"), limit("max_tool_calls"))

    def begin_turn(self):
        if self.turns >= self.max_turns:
            raise AgentError(f"{self.role} reached the limit of {self.max_turns} agent turns")
        self.turns += 1
        self.rounds = self.calls = self.round_calls = 0

    def next_reply(self):
        self.round_calls = 0

    @property
    def exhausted(self):
        return self.calls >= self.max_calls or self.rounds >= self.max_rounds or not self.per_round

    def take_call(self):
        """Charge one tool request, counting multiple calls in a reply as one round."""
        if self.calls >= self.max_calls or self.round_calls >= self.per_round:
            return False
        if not self.round_calls:
            if self.rounds >= self.max_rounds:
                return False
            self.rounds += 1
        self.round_calls += 1
        self.calls += 1
        return True

    def instructions(self):
        if self.exhausted:
            return " Return the requested answer directly without tools."
        return (
            f" Per turn, use at most {self.max_rounds} tool rounds, {self.per_round} calls per reply "
            f"and {self.max_calls} calls total. Then return the requested answer."
        )
