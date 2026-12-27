# v0.2.5 private beta

B0–B5 are verified locally. See the [acceptance checklist](v0.2.5-beta.md) and the [operator runbook](../../deploy/beta/README.md). B6 is the owner trial. Public routing and invitations await separate decisions.

Previous scheduled sync `4d905eaf727db73763ee33d1826d31d9b78177a5e03f6b2699466bac8bf35ae2`

## Version & Coverage Truth Table

| Component | Verified value |
| --- | --- |
| PROTOCOL_VERSION, SCHEMA_VERSION, pyproject.toml, web/package.json | 0.2.5 |
| ENDPOINT_SPECS | 62 |
| OpenAPI parity | True |
| AvgrsClient | 61/62, SSE outstanding |

## v0.2.4 scheduling and review safeguards in the lab

| Item | Code status | Lab status | Notes |
| --- | --- | --- | --- |
| Shadow quorum and parallel slots | Implemented | Mixed, 03 and 07 | Three of four splits correct in 03. Seven distinct evidence pairs in 07. Privacy boundaries remain contract-tested. |
| Routing and admission | Implemented | Exercised, 04–06 and 10 | Five accepts each in open and dealt trials. Three WIP refusals. Forced worker loss untested. |
| Finality and summaries | Implemented | Partial, 00 and 08 | Indexed examples seeded. Re-pin opened at 120s. Frontier boundary and summary impact unresolved. |
| Scope and receipt checks | Implemented | Mixed, 01 and 02 | Attribution resolved in 83s and 21s. Equal arrays with incorrect flags still led to rejection. |
| MCP and disabled accounts | Implemented | Verified for 00 and 09 fixtures | Friction captured, disabled balances stayed zero and no phantom bounty appeared. |

## Latest lab findings and triage

The [v0.2.4 campaign](../../docs/archive/AVGRS-Swarm-Lab-Log.md#v024-controlled-campaign) completed 800/800 turns across eleven runs. No valid scored claim ended falsely accepted. Seven false semantic rejections and one rejection of a correct claim with defective evidence remained. These heterogeneous trials do not estimate production reliability.

Keep shadow sampling opt-in. A correct dissenting verdict lost 7 reputation and repeated rollbacks exhausted a strict pool of ten. Pressure resolved two of ten canaries. See [follow-ups](planned.md) before tuning defaults.

Run `.venv/bin/python -m pytest tests/v024/ tests/test_mcp_lab.py` for offline coverage.
