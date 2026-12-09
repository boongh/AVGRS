---
description: Run a verifier-gated continual-learning research batch through the standalone Antigravity ACP launcher.
---

# Run Research Batch

From the AVGRS dev container terminal, run the ACP launcher in `avgrs_workspace/`.

```sh
python3 tools/agy_workflow.py --goal "<user's research goal>" --require-daemon
```

Forward the user's goal as one argument and pass any requested batch options. Use `--mode pipelined` for independent experiment pipelines. The default `staged` mode advances in group phases. Use `--rounds N` to run `N` complete batches in sequence. Each round finishes synthesis and cleanup before the next round begins.

Pass `--detach-benchmark` to return after benchmark submission or use `--synthesis-only` by itself to consume ready results from previous batches. Read the final JSON for experiment statuses, deferred submissions or benchmarks, and branch issues.
