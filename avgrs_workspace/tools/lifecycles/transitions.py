"""Executable slot map. Read each row as current state -> outcome -> next state.

Start at select for a batch or claim for a synthesis consumer. Lowercase names
exist only in memory. Uppercase outcomes are existing SQLite experiment statuses.
The daemon owns QUEUED -> RUNNING -> benchmark result. Polling observes it.
Unexpected action failures defer the slot. Cancellation interrupts the run.
Worker validation and proposal correction retries stay inside their actions.
"""

BENCHMARK_TERMINAL = {"COMPLETED", "ABORTED", "FAILED", "SYNTHETIC"}
FINISHED_STATUSES = BENCHMARK_TERMINAL | {"IMPL_FAILED"}
SYNTHESIS_STATUSES = FINISHED_STATUSES - {"SYNTHETIC"}

RESEARCH = {
    "select": {"fresh": "research", "retry": "reopen", "resume": "inspect"},
    "research": {"proposal": "register", "failed": "skipped"},
    "register": {"registered": "inspect", "rejected": "skipped"},
    "reopen": {"reopened": "inspect", "unavailable": "skipped"},
}

IMPLEMENTATION = {
    "inspect": {
        "IN_PROGRESS": "implement", "IMPL_READY": "verify",
        "already_approved": "submit", "IMPL_FAILED": "claim",
    },
    "implement": {"IMPL_READY": "verify", "IMPL_FAILED": "claim"},
    "verify": {
        "approved": "submit", "revise": "implement",
        "FAILED": "claim", "revision_changed": "deferred",
    },
}

BENCHMARK = {
    "submit": {"submitted": "wait", "invalid": "claim", "deferred": "deferred"},
    "wait": {
        "COMPLETED": "claim", "ABORTED": "claim", "FAILED": "claim",
        "SYNTHETIC": "claim", "detached": "deferred", "timeout": "deferred",
    },
}

# A failure before submission has no queue job. Its writeup is saved inline.
# A claimed job with a saved writeup resumes at cleanup after a crash.
SYNTHESIS = {
    "claim": {
        "leased": "synthesize", "inline": "synthesize", "saved": "cleanup",
        "pending": "deferred", "complete": "finished", "untracked": "skipped",
    },
    "synthesize": {"writeup": "save", "no_findings": "save"},
    "save": {"saved": "cleanup"},
    "cleanup": {"cleaned": "finished"},
}

TERMINAL = {"finished", "skipped", "deferred"}
