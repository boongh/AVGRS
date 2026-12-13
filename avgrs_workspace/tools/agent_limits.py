"""Conversation and tool budgets shared by the API and Codex transports."""

from dataclasses import dataclass

from ._common import DEFAULT_CONFIG, AgentError
from .tool_pages import ToolPages

FINAL_ANSWER = "Tool lookup budget reached. Do not call any more tools. Return the requested final answer now."


def tool_instructions(names, *, prefix="", cached_search=False):
    """Describe only capabilities registered for this conversation."""
    available = [prefix + name for name in names]
    if cached_search:
        available.append("cached web search")
    if not available:
        return " Answer directly using the supplied evidence without tools."
    notes = [" Available tools: " + ", ".join(available) + "."]
    if "search_experiments" in names:
        notes.append("Check related local experiments before proposing a hypothesis.")
    if "search_external_literature" in names:
        notes.append("Check relevant external literature and summarize new sources.")
    if "fetch_html_pages" in names:
        notes.append("The cached HTML reader accepts non-PDF pages only. Avoid .pdf and /pdf/ links. "
                     "Each page defaults to 50000 extracted characters. Set max_chars up to 5242880 for longer texts.")
    if "read_review_source" in names:
        notes.append("Use source lookup only for missing excerpts needed for a decision. "
                     "The seed revision is the base of the supplied patch.")
    return " ".join(notes)


@dataclass
class AgentBudget:
    role: str
    max_turns: int
    max_rounds: int
    per_round: int
    max_calls: int
    pages: ToolPages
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
                   limit("max_tools_per_round"), limit("max_tool_calls"),
                   ToolPages(config.get("max_tool_output_chars", DEFAULT_CONFIG["max_tool_output_chars"]),
                             limit("max_tool_output_chars_per_turn")))

    def begin_turn(self):
        if self.turns >= self.max_turns:
            raise AgentError(f"{self.role} reached the limit of {self.max_turns} agent turns")
        self.pages.reset()
        self.turns += 1
        self.rounds = self.calls = self.round_calls = 0

    def next_reply(self):
        self.round_calls = 0

    @property
    def exhausted(self):
        return not self.pages.remaining or self.calls >= self.max_calls or self.rounds >= self.max_rounds or not self.per_round

    def take_call(self):
        """Charge one tool request, counting multiple calls in a reply as one round."""
        if not self.pages.remaining or self.calls >= self.max_calls or self.round_calls >= self.per_round:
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
            return ""
        return (
            f" Per turn, use at most {self.max_rounds} tool rounds, {self.per_round} calls per reply "
            f"and {self.max_calls} calls total. Then return the requested answer."
            + self.output_instructions()
        )

    def output_instructions(self):
        return (
            f" Evidence is limited to {self.pages.per_call} characters per call and {self.pages.total} per turn. "
            "Use next_cursor only if you need the next cached page. Each page costs a tool call."
        )
