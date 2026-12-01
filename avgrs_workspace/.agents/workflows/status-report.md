---
description: Generate an offline HTML research status report from state.db.
---

# Status Report Workflow

1. Run `python3 tools/report.py` inside `avgrs_workspace/`.
2. Inspect the generated file path printed in JSON (`state/reports/avgrs_report_<timestamp>.html`).
3. Summarize executive counts, active experiments, the highest verified score within each evaluated tier, and newly recorded `KNOWN_DEAD_END` items. Include the tier and dataset with each score.
