# Direct API entry point for AVGRS

**Design proposal · 1 December 2026**

Add `tools/api_workflow.py` as a third launcher. Target the OpenAI Chat Completions protocol, with OpenRouter as the first integration. This lets an operator run the swarm with API billing, choose models for the existing pro and flash roles, and use a compatible endpoint without installing Codex. Compatibility depends on the chosen models and serving endpoint supporting the operations below.

## Two ways to use OpenRouter

| Route | Who runs each agent conversation? | When to choose it |
| --- | --- | --- |
| OpenRouter through Codex | Codex App Server owns threads, turns and tool events. OpenRouter documents configuring Codex with its Responses endpoint. AVGRS would need a separate provider/authentication configuration because its launcher currently forces ChatGPT login, pins the OpenAI provider, and checks the returned account type. | The requirement is specifically to keep the Codex runtime and change who serves the model. AVGRS role compatibility with that setup would need a live test. |
| Direct Chat Completions | AVGRS sends role instructions and scoped snapshots, owns per-role message history, executes allowed local searches, and validates final answers. | The requirement is a standalone API entry point that can also run against Chat Completions services. Recommended for this project. |

[OpenRouter API reference](https://openrouter.ai/docs/api/reference/overview) · [OpenRouter’s Codex setup](https://openrouter.ai/blog/tutorials/codex-cli-openrouter/) · [Client tool calling](https://openrouter.ai/docs/guides/features/tool-calling)

## Where the code fits

| Existing component | Proposed use |
| --- | --- |
| `avgrs_workspace/tools/research_batch.py` | Supply its existing asynchronous `runtime["agent"]` callback with the same prompt, role, model tier, schema and context arguments. Supply `harness="api"` for run status. Both scheduling modes already call this interface. The batch owns seed selection, registration, commit-specific verification, submission, polling, synthesis, and cleanup. |
| `tools/codex_workflow.py` | Extract the role snapshot builder, output validation, worker file application, assignment binding and Stop-gate repair loop for both launchers. Parameterize the session identifier, turn function and capability instructions. Keep Codex thread lifecycle and reasoning-effort settings in its adapter. |
| New `tools/api_workflow.py` and HTTP adapter | Parse the shared batch flags plus endpoint, API-key environment variable name and model IDs. Use an async HTTP client with explicit timeouts. Wire a bounded role callback, JSON summary on stdout and diagnostic logs on stderr. Include the client dependency in the agent environment. |
| Dashboard and benchmark daemon | The dashboard already reads the harness label from run snapshots. Update its empty-state hint and verify display. Benchmark tickets and GPU execution already use local, committed source. |

### Role behavior in the first release

| Role | What crosses the API boundary | What AVGRS does locally |
| --- | --- | --- |
| Researcher · pro | Assigned seed/lineage, literature, interface, candidate and available parent diffs. May request `search_experiments`. | Validate the query, run the existing read-only SQLite search, return its bounded result, then validate the proposal. Advertise local search only. Codex’s cached web search is a separate service. |
| Worker · flash | Assigned hypothesis, locked interface, candidate and smoke-test source. Subsequent turns include previous edits and gate feedback in the same conversation. | Bind an opaque session ID to the experiment, validate complete Python replacements, apply them in the assigned worktree, then run the existing Stop gate. |
| Verifier · pro | Hypothesis and exact commit-specific diff. Returns an approval boolean and reason. | Bind the decision to the reviewed commit and let the existing submission path enqueue it. Missing or malformed approval cannot authorize submission. |
| Synthesizer · flash | Available terminal artifacts. Returns a writeup and literature findings. | Reuse the existing persistence and cleanup rules, including handling deferred benchmarks. |

## Delivery sequence

1. **Prove the model contract offline.** Exercise one verifier turn against a fake HTTP endpoint, including validation, failure handling and separation from submission. This is the smallest useful slice because the role takes two snapshots and yields an objectively checkable decision.
2. **Share the existing role execution code.** Exercise both transports against the current worker isolation and same-conversation repair tests. Give each role invocation its own conversation and release it on completion or cancellation.
3. **Wire the API launcher and OpenRouter profile.** Add researcher tool dispatch, model selection, request accounting, capability checks and bounded concurrency. Carry forward the existing batch flags, including `--mode`, `--require-daemon`, and polling limits. Release role capacity while experiments wait for the GPU.
4. **Qualify both scheduling modes.** Use deterministic model responses and a test daemon to cover two simultaneous experiments, a rejected review, a failed worker attempt followed by repair, deferred work, and dashboard reporting. Then run an opt-in, one-slot OpenRouter smoke test with specified models and record which capabilities passed. A real provider call uses its API billing.

### First milestone in detail

- Build a temporary verifier fixture containing a hypothesis and a reviewed diff. Invoke the callback using the exact arguments supplied by `ResearchBatch.call_agent`. Route the request to a local fake `/chat/completions` endpoint with an inert credential. Inspect which snapshots, role instructions, model ID and schema reach it.
- Request the existing closed verifier schema through `response_format`. Validate the returned JSON locally. Cover explicit approval, explicit rejection, a string-valued boolean, a truncated answer and an API error. An error must take the existing failure path, and rejection or failure must produce zero queue submissions.
- Treat this as a contract test, independent of API credentials, a running GPU or a paid model. Its result establishes the integration point. Model-specific compatibility is established by the live smoke test.

## API behavior that affects correctness

- **Capability contract.** Start with strict structured output for each tier and client tool calling for researchers. For research, use a bounded tool phase followed by a final schema-constrained turn so providers can handle the two operations separately. Preserve tool call IDs and any protocol-required assistant fields when returning results. Validate tool names and arguments by role. Check the actual operations for each configured model before registering experiments. Make a billable capability probe explicit and avoid assuming that a model listing proves support. [Structured outputs](https://openrouter.ai/docs/guides/features/structured-outputs)
- **Provider configuration.** Use an explicit base URL and model IDs. Offer a one-model shorthand for both tiers. Scope OpenRouter routing settings to its profile, including `require_parameters` and optional zero-data-retention routing. Fail visibly if no route satisfies the requested settings. [Provider selection](https://openrouter.ai/docs/guides/routing/provider-selection) · [Zero data retention](https://openrouter.ai/docs/guides/features/zdr)
- **Retries and spend.** Bound HTTP attempts, researcher tool rounds, output tokens and total time per role. Respect rate-limit backoff within that deadline. Treat authentication failures and unsupported parameters as configuration errors. An ambiguous timeout can already have incurred a charge. Scope retries to the inference request and apply each accepted response once, so a retry cannot repeat file writes, consume a second Stop attempt or enqueue a duplicate benchmark. Keep token counts and returned model IDs when available.
- **Credentials.** The current Stop hook copies the parent environment into the smoke-test subprocess. Load the provider key into the API client and remove its configured environment variable from child process environments before any local helpers or tests start. Restrict credentials to the configured endpoint and redact request headers from diagnostics. Test this using a sentinel key and an actual child process.
- **Input limits.** Model context and output limits may be smaller than AVGRS artifact byte limits. Surface role-specific errors for oversized required inputs or incomplete outputs. A partially transmitted diff must never be treated as a complete review.

The planning work used the current working tree and public documentation. A live OpenRouter model, its tool behavior and its usage costs have yet to be measured for AVGRS.
