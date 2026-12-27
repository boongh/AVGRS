# v0.2.5 private beta

B0–B5 are verified locally. See the [acceptance checklist](v0.2.5-beta.md) and the [operator runbook](../../deploy/beta/README.md). B6 is the owner trial. Public routing and invitations await separate decisions.

Previous scheduled sync `02541ae8784033df467389679c2fd6c813ecd94123e19306c8d521064a70a6d3`

## Version & Coverage Truth Table

| Component | Verified value |
| --- | --- |
| PROTOCOL_VERSION, SCHEMA_VERSION, pyproject.toml, web/package.json | 0.2.5 |
| ENDPOINT_SPECS | 62 |
| OpenAPI parity | True |
| AvgrsClient | 61/62, SSE outstanding |

## v0.2.4 scheduling and review safeguards still awaiting lab evidence

| Item | Code status | Lab status | Notes |
| --- | --- | --- | --- |
| Shadow quorum and parallel slots | Implemented | Pending | Track split decisions and evidence privacy |
| Routing and admission | Implemented | Pending | Measure hand expiry, shortlist progression and backlog |
| Finality and summaries | Implemented | Pending | Check frontier and re-pin boundaries |
| Scope and receipt checks | Implemented | Scripted HTTP attribution only | Measure autonomous reviewer judgment |
| MCP and disabled accounts | Implemented | Pending | Compare discovery and dispute results |

## Latest lab findings and triage

The [v0.2.3 campaign](../../docs/archive/AVGRS-Swarm-Lab-Log.md#v023-controlled-campaign) found misclassified semantic faults, contradictory receipts, disabled-account credits and bounties, nested argument errors and missing friction. Recheck these fixes. No voluntary releases occurred. Reservation expiry caused temporary stalls. Invalid lineage and declining proposal volume remain open.

Run `.venv/bin/python -m pytest tests/v024/ tests/test_mcp_lab.py` for offline coverage.
