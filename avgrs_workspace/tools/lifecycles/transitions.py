"""Follow one research slot through four tables.

Read one row at a time. The outer key names the action to run. The action
produces ONE outcome. Look up that outcome in the row to find the next action.
The order of the rows has no effect.

    next_action = IMPLEMENTATION["verify"]["revise"]   # "implement"
                                 ^ action  ^ outcome

Example with one rejected revision. Follow the arrows, reading the words
between the dashes as outcomes. Change tables when the next action lives
in another table.

    RESEARCH        select --fresh--> research --proposal--> register
                    register --registered--> inspect
    IMPLEMENTATION  inspect --IN_PROGRESS--> implement --IMPL_READY--> verify
                    verify --revise--> implement --IMPL_READY--> verify
                    verify --approved--> submit
    BENCHMARK       submit --submitted--> wait --COMPLETED--> claim
    SYNTHESIS       claim --leased--> synthesize --writeup--> save
                    save --saved--> cleanup --cleaned--> finished

A separate synthesis consumer starts at claim. Claim means trying to own
the job so two consumers cannot publish the same result. A saved job skips
straight to cleanup. Stop at finished, skipped or deferred. Deferred means
this invocation stops while work may still be outstanding.

Uppercase outcomes are SQLite statuses. The host daemon owns QUEUED and
RUNNING while the slot waits. See pipeline.py for slot dispatch and
synthesis.py for claim through cleanup. Worker validation and proposal
correction retries happen inside their actions. Cancellation interrupts the run.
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
