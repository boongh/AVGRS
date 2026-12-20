"""LOCKED M3-T: Starter runner, independent verifier & hidden_benchmark tests."""

from __future__ import annotations

import ast
import json
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from avgrs.client import (
    CANDIDATE_BUNDLE_SLOT,
    HIDDEN_BENCHMARK_RUNNER_TYPE,
    STARTER_INPUT_SLOT,
    STARTER_OUTPUT_SLOT,
    STARTER_RUNNER_TYPE,
    TELEMETRY_OUTPUT_SLOT,
    ApiClientError,
    ApiErrorCode,
    ArtifactIntegrityError,
    AvgrsClient,
    AvgrsClientError,
    CandidateExecutionFailure,
    ContainerExecutionResult,
    DisputesSummary,
    HiddenBenchmarkConfig,
    HiddenBenchmarkEvidenceClient,
    RunnerInfraError,
    StarterAcceptanceVerifier,
    StarterEvaluationResult,
    StarterEvidenceConfig,
    StarterEvidenceRunner,
    StarterVerificationDecision,
    StarterVerifierConfig,
    WorkerTickStatus,
    build_hidden_benchmark_direction_spec,
    build_starter_direction_spec,
)
from avgrs.core.types import ArtifactRef, NodeStage
from avgrs.protocol.schemas import API_PREFIX, AuditVerdict, WorkKind

from ._mock_server import (
    MockAvgrsServer,
    SeededLeaseJob,
    make_node_detail,
    make_tar_gz_bundle,
    make_valid_hidden_benchmark_telemetry,
    make_work_item,
    sha256_hex,
)

CLIENT_SRC_DIR = Path(__file__).resolve().parents[2] / "src" / "avgrs" / "client"

GOOD_BOT_SOURCE = (
    b"def choose_move(board, legal_moves):\n    return sorted(legal_moves)[0]\n"
)
BROKEN_BOT_SOURCE = (
    b"def choose_move(board, legal_moves):\n"
    b"    raise RuntimeError('candidate bot crashed')\n"
)


@pytest.fixture
def mock_server() -> Iterator[MockAvgrsServer]:
    with MockAvgrsServer() as srv:
        yield srv


@pytest.fixture
def evidencer_client(mock_server: MockAvgrsServer) -> Iterator[AvgrsClient]:
    with AvgrsClient(
        mock_server.base_url,
        bearer_token="token-evidencer",
        timeout_sec=5.0,
    ) as cli:
        yield cli


@pytest.fixture
def reviewer_client(mock_server: MockAvgrsServer) -> Iterator[AvgrsClient]:
    with AvgrsClient(
        mock_server.base_url,
        bearer_token="token-reviewer",
        timeout_sec=5.0,
    ) as cli:
        yield cli


class _RecordingContainerRunner:
    """Injectable stub implementing `ContainerRunner` for offline tests."""

    def __init__(self, result: ContainerExecutionResult) -> None:
        self.result = result
        self.calls: list[tuple[list[str], float]] = []

    def run(
        self,
        *,
        command: Sequence[str],
        timeout_sec: float,
        cancel_event: threading.Event,
    ) -> ContainerExecutionResult:
        self.calls.append((list(command), timeout_sec))
        return self.result


def _make_candidate_bundle_files() -> dict[str, bytes]:
    return {
        "src/__init__.py": b"",
        "src/interface.py": b"class BaseLearner:\n    pass\n",
        "src/learner.py": (
            b"from src.interface import BaseLearner\n"
            b"class DemoLearner(BaseLearner):\n"
            b"    pass\n"
        ),
    }


def _bundle_source_hashes(files: dict[str, bytes]) -> dict[str, str]:
    return {name: sha256_hex(data) for name, data in files.items()}


# ---------------------------------------------------------------------------
# Starter Computer-Verifiable Runner & Independent Acceptance Re-Verifier
# ---------------------------------------------------------------------------


class TestStarterRunnerAndVerifier:
    def test_starter_direction_spec_contract(self):
        spec = build_starter_direction_spec()
        assert spec.execution_profile.runner_type == STARTER_RUNNER_TYPE
        assert spec.acceptance_criteria["mode"] == "REVIEWER_LEASE"
        assert [s.name for s in spec.execution_profile.input_slots] == [
            STARTER_INPUT_SLOT
        ]
        assert [s.name for s in spec.execution_profile.output_slots] == [
            STARTER_OUTPUT_SLOT
        ]
        assert [m.name for m in spec.indexed_metrics] == ["win_rate"]

    def test_starter_evidence_runner_claims_evaluates_uploads_and_submits(
        self, mock_server: MockAvgrsServer, evidencer_client: AvgrsClient
    ):
        bot_sha = mock_server.seed_blob(GOOD_BOT_SOURCE, media_type="text/x-python")
        bot_ref = ArtifactRef(
            slot=STARTER_INPUT_SLOT,
            sha256=bot_sha,
            media_type="text/x-python",
            size_bytes=len(GOOD_BOT_SOURCE),
        )
        node = make_node_detail(
            node_id="node-chess-1",
            direction_id="mini-chess-arena-v1",
            payload={
                "title": "Lexicographic baseline bot",
                "summary": "Deterministic opening move selector",
                "entry_symbol": "choose_move",
                "seed": 42,
            },
            input_artifacts=(bot_ref,),
            base_stage=NodeStage.VERIFIED,
            head_tx_id="tx-ver-1",
        )
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="mini-chess-arena-v1",
                runner_type=STARTER_RUNNER_TYPE,
                node_id="node-chess-1",
                pinned_tx_id="tx-ver-1",
                node=node,
                artifacts=[
                    {
                        "slot": STARTER_INPUT_SLOT,
                        "sha256": bot_sha,
                        "media_type": "text/x-python",
                        "size_bytes": len(GOOD_BOT_SOURCE),
                    }
                ],
                lease_id="lease-chess-ev",
                claim_token="tok-chess-ev",
            )
        )

        runner = StarterEvidenceRunner(
            evidencer_client,
            StarterEvidenceConfig(
                worker_id="starter-ev-1",
                games_per_match=4,
                seed=42,
                renew_interval_sec=0.5,
            ),
        )
        result = runner.run_once()

        assert result.status is WorkerTickStatus.SUBMITTED
        assert result.lease_id == "lease-chess-ev"
        claim_reqs = mock_server.requests_for("POST", f"{API_PREFIX}/leases/claim")
        assert claim_reqs[-1].json_body()["runner_types"] == [STARTER_RUNNER_TYPE]

        # Runner uploaded match_transcript and submitted conformant evidence
        assert len(mock_server.submissions) == 1
        body = mock_server.submissions[0]["body"]
        assert isinstance(body, dict)
        ev_payload = body["evidence_payload"]
        assert isinstance(ev_payload, dict)
        assert ev_payload["status"] == "COMPLETED"
        assert ev_payload["games_played"] == 4
        assert ev_payload["seed"] == 42
        win_rate = ev_payload["win_rate"]
        assert isinstance(win_rate, (int, float))
        assert 0.0 <= float(win_rate) <= 1.0
        transcript_sha = str(ev_payload["transcript_sha256"])
        assert transcript_sha in mock_server.blobs

    def test_starter_evidence_runner_submits_candidate_failure_for_crashing_bot(
        self, mock_server: MockAvgrsServer, evidencer_client: AvgrsClient
    ):
        runner = StarterEvidenceRunner(
            evidencer_client,
            StarterEvidenceConfig(worker_id="starter-ev-fail", games_per_match=4),
        )
        with pytest.raises(CandidateExecutionFailure) as exc_info:
            runner.evaluate_bot(
                BROKEN_BOT_SOURCE,
                entry_symbol="choose_move",
                seed=42,
                games_per_match=4,
                cancel_event=threading.Event(),
            )
        assert exc_info.value.evidence_payload["status"] == "CANDIDATE_FAILED"

    def test_starter_evidence_runner_rejects_corrupted_bot_source(
        self, mock_server: MockAvgrsServer, evidencer_client: AvgrsClient
    ):
        bot_sha = mock_server.seed_blob(GOOD_BOT_SOURCE, media_type="text/x-python")
        mock_server.corrupt_artifact_download(bot_sha, b"corrupted-bot-bytes")
        bot_ref = ArtifactRef(
            slot=STARTER_INPUT_SLOT,
            sha256=bot_sha,
            media_type="text/x-python",
            size_bytes=len(GOOD_BOT_SOURCE),
        )
        work_item = make_work_item(
            lease_id="lease-bad-bot",
            claim_token="tok-bad-bot",
            direction_id="mini-chess-arena-v1",
            node_id="node-bad-bot",
            node=make_node_detail(
                node_id="node-bad-bot",
                direction_id="mini-chess-arena-v1",
                payload={
                    "title": "Bot",
                    "summary": "Corrupted download check",
                    "entry_symbol": "choose_move",
                    "seed": 42,
                },
                input_artifacts=(bot_ref,),
            ),
            artifacts=(bot_ref,),
        )
        runner = StarterEvidenceRunner(
            evidencer_client,
            StarterEvidenceConfig(worker_id="starter-ev-corrupt"),
        )
        with pytest.raises(ArtifactIntegrityError):
            runner.execute(work_item, threading.Event())

    def test_starter_acceptance_verifier_passes_honest_independent_rerun(
        self,
        mock_server: MockAvgrsServer,
        evidencer_client: AvgrsClient,
        reviewer_client: AvgrsClient,
    ):
        evidencer_client.create_direction(
            build_starter_direction_spec(
                direction_id="mini-chess-arena-v1", min_win_rate=0.0
            )
        )
        runner = StarterEvidenceRunner(
            evidencer_client,
            StarterEvidenceConfig(worker_id="starter-ev", games_per_match=8, seed=7),
        )
        eval_result = runner.evaluate_bot(
            GOOD_BOT_SOURCE,
            entry_symbol="choose_move",
            seed=7,
            games_per_match=8,
            cancel_event=threading.Event(),
        )
        assert isinstance(eval_result, StarterEvaluationResult)

        bot_sha = mock_server.seed_blob(GOOD_BOT_SOURCE, media_type="text/x-python")
        tr_sha = mock_server.seed_blob(
            eval_result.transcript_bytes, media_type="application/json"
        )
        bot_ref = ArtifactRef(
            slot=STARTER_INPUT_SLOT,
            sha256=bot_sha,
            media_type="text/x-python",
            size_bytes=len(GOOD_BOT_SOURCE),
        )
        tr_ref = ArtifactRef(
            slot=STARTER_OUTPUT_SLOT,
            sha256=tr_sha,
            media_type="application/json",
            size_bytes=len(eval_result.transcript_bytes),
        )
        node = make_node_detail(
            node_id="node-honest",
            direction_id="mini-chess-arena-v1",
            payload={
                "title": "Honest bot",
                "summary": "Matches independent re-execution",
                "entry_symbol": "choose_move",
                "seed": 7,
            },
            input_artifacts=(bot_ref,),
            output_artifacts=(tr_ref,),
            evidence_attestations=[
                {
                    "attestation_id": "att-honest-1",
                    "actor_id": "actor-evidencer",
                    "evidence_payload": eval_result.to_evidence_payload(),
                    "output_artifacts": [
                        {
                            "slot": STARTER_OUTPUT_SLOT,
                            "sha256": tr_sha,
                            "media_type": "application/json",
                            "size_bytes": len(eval_result.transcript_bytes),
                        }
                    ],
                    "receipt": {"worker_id": "starter-ev"},
                    "submitted_at": 1_700_000_010.0,
                }
            ],
            base_stage=NodeStage.EVIDENCED,
            head_tx_id="tx-ev-1",
        )
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.ACCEPTANCE_REVIEW,
                direction_id="mini-chess-arena-v1",
                runner_type=STARTER_RUNNER_TYPE,
                node_id="node-honest",
                pinned_tx_id="tx-ev-1",
                node=node,
                artifacts=[
                    {
                        "slot": STARTER_INPUT_SLOT,
                        "sha256": bot_sha,
                        "media_type": "text/x-python",
                        "size_bytes": len(GOOD_BOT_SOURCE),
                    },
                    {
                        "slot": STARTER_OUTPUT_SLOT,
                        "sha256": tr_sha,
                        "media_type": "application/json",
                        "size_bytes": len(eval_result.transcript_bytes),
                    },
                ],
                evidence_actor_id="actor-evidencer",
                lease_id="lease-acc-honest",
                claim_token="tok-acc-honest",
            )
        )

        verifier = StarterAcceptanceVerifier(
            reviewer_client,
            StarterVerifierConfig(
                worker_id="starter-verifier-1",
                actor_id="actor-reviewer",
                min_win_rate=0.0,
                allow_self_attestation=False,
            ),
        )
        tick = verifier.run_once()
        assert tick.status is WorkerTickStatus.SUBMITTED
        assert tick.submit_result is not None
        assert tick.submit_result.effective_stage is NodeStage.ACCEPTED
        assert len(mock_server.submissions) == 1
        assert mock_server.submissions[0]["actor_id"] == "actor-reviewer"
        assert mock_server.submissions[0]["body"]["verdict"] == AuditVerdict.PASS.value  # type: ignore[index]

    def test_starter_acceptance_verifier_rejects_tampered_evidence_metrics(
        self,
        mock_server: MockAvgrsServer,
        evidencer_client: AvgrsClient,
        reviewer_client: AvgrsClient,
    ):
        evidencer_client.create_direction(
            build_starter_direction_spec(
                direction_id="mini-chess-arena-v1", min_win_rate=0.0
            )
        )
        runner = StarterEvidenceRunner(
            evidencer_client,
            StarterEvidenceConfig(worker_id="starter-ev", games_per_match=8, seed=11),
        )
        honest = runner.evaluate_bot(
            GOOD_BOT_SOURCE,
            entry_symbol="choose_move",
            seed=11,
            games_per_match=8,
            cancel_event=threading.Event(),
        )
        forged_win_rate = 0.0 if honest.win_rate >= 0.5 else 1.0
        forged_payload = dict(honest.to_evidence_payload())
        forged_payload["win_rate"] = forged_win_rate

        bot_sha = mock_server.seed_blob(GOOD_BOT_SOURCE, media_type="text/x-python")
        tr_sha = mock_server.seed_blob(
            honest.transcript_bytes, media_type="application/json"
        )
        bot_ref = ArtifactRef(
            slot=STARTER_INPUT_SLOT,
            sha256=bot_sha,
            media_type="text/x-python",
            size_bytes=len(GOOD_BOT_SOURCE),
        )
        tr_ref = ArtifactRef(
            slot=STARTER_OUTPUT_SLOT,
            sha256=tr_sha,
            media_type="application/json",
            size_bytes=len(honest.transcript_bytes),
        )
        node = make_node_detail(
            node_id="node-tampered",
            direction_id="mini-chess-arena-v1",
            payload={
                "title": "Forged metric bot",
                "summary": "Claimed win_rate does not match deterministic rerun",
                "entry_symbol": "choose_move",
                "seed": 11,
            },
            input_artifacts=(bot_ref,),
            output_artifacts=(tr_ref,),
            evidence_attestations=[
                {
                    "attestation_id": "att-tampered",
                    "actor_id": "actor-evidencer",
                    "evidence_payload": forged_payload,
                    "output_artifacts": [
                        {
                            "slot": STARTER_OUTPUT_SLOT,
                            "sha256": tr_sha,
                            "media_type": "application/json",
                            "size_bytes": len(honest.transcript_bytes),
                        }
                    ],
                    "receipt": None,
                    "submitted_at": 1_700_000_020.0,
                }
            ],
            base_stage=NodeStage.EVIDENCED,
            head_tx_id="tx-ev-tampered",
        )
        work_item = make_work_item(
            lease_id="lease-tampered",
            claim_token="tok-tampered",
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            direction_id="mini-chess-arena-v1",
            node_id="node-tampered",
            pinned_tx_id="tx-ev-tampered",
            node=node,
            artifacts=(bot_ref, tr_ref),
        )

        verifier = StarterAcceptanceVerifier(
            reviewer_client,
            StarterVerifierConfig(
                worker_id="starter-verifier-tamper",
                actor_id="actor-reviewer",
                min_win_rate=0.0,
            ),
        )
        decision = verifier.verify(work_item, threading.Event())
        assert isinstance(decision, StarterVerificationDecision)
        assert decision.verdict is AuditVerdict.FAIL
        assert decision.tampered_evidence_detected is True
        assert decision.reason_code == "TAMPERED_EVIDENCE"
        assert decision.claimed_win_rate == forged_win_rate
        assert decision.recomputed_win_rate == pytest.approx(honest.win_rate)

    def test_starter_acceptance_verifier_enforces_actor_id_separation(
        self, mock_server: MockAvgrsServer, evidencer_client: AvgrsClient
    ):
        evidencer_client.create_direction(
            build_starter_direction_spec(
                direction_id="mini-chess-arena-v1", min_win_rate=0.0
            )
        )
        bot_sha = mock_server.seed_blob(GOOD_BOT_SOURCE, media_type="text/x-python")
        tr_bytes = b'{"games": []}'
        tr_sha = mock_server.seed_blob(tr_bytes, media_type="application/json")
        bot_ref = ArtifactRef(
            slot=STARTER_INPUT_SLOT,
            sha256=bot_sha,
            media_type="text/x-python",
            size_bytes=len(GOOD_BOT_SOURCE),
        )
        tr_ref = ArtifactRef(
            slot=STARTER_OUTPUT_SLOT,
            sha256=tr_sha,
            media_type="application/json",
            size_bytes=len(tr_bytes),
        )
        node = make_node_detail(
            node_id="node-self-att",
            direction_id="mini-chess-arena-v1",
            payload={
                "title": "Self-attestation attempt",
                "summary": "Same actor_id as evidencer",
                "entry_symbol": "choose_move",
                "seed": 42,
            },
            input_artifacts=(bot_ref,),
            output_artifacts=(tr_ref,),
            evidence_attestations=[
                {
                    "attestation_id": "att-self",
                    "actor_id": "actor-evidencer",
                    "evidence_payload": {
                        "status": "COMPLETED",
                        "win_rate": 0.75,
                        "games_played": 8,
                        "avg_plies": 12.0,
                        "seed": 42,
                        "transcript_sha256": tr_sha,
                        "failure_reason": None,
                    },
                    "output_artifacts": [],
                    "receipt": None,
                    "submitted_at": 1_700_000_030.0,
                }
            ],
            base_stage=NodeStage.EVIDENCED,
            head_tx_id="tx-ev-self",
        )
        work_item = make_work_item(
            lease_id="lease-self-att",
            claim_token="tok-self-att",
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            direction_id="mini-chess-arena-v1",
            node_id="node-self-att",
            pinned_tx_id="tx-ev-self",
            node=node,
            artifacts=(bot_ref, tr_ref),
        )

        # Reviewer has the SAME actor_id as the evidence attestation
        self_verifier = StarterAcceptanceVerifier(
            evidencer_client,
            StarterVerifierConfig(
                worker_id="starter-self-verifier",
                actor_id="actor-evidencer",
                allow_self_attestation=False,
            ),
        )
        try:
            decision = self_verifier.verify(work_item, threading.Event())
        except ApiClientError as exc:
            assert exc.code is ApiErrorCode.SELF_ATTESTATION_FORBIDDEN
        else:
            assert decision.verdict is AuditVerdict.FAIL
            assert decision.reason_code == "SELF_ATTESTATION_FORBIDDEN"


# ---------------------------------------------------------------------------
# HiddenBenchmarkEvidenceClient HTTP Adapter
# ---------------------------------------------------------------------------


class TestHiddenBenchmarkEvidenceClient:
    def test_hidden_benchmark_direction_and_config_defaults(self, tmp_path: Path):
        spec = build_hidden_benchmark_direction_spec()
        assert spec.execution_profile.runner_type == HIDDEN_BENCHMARK_RUNNER_TYPE
        assert spec.execution_profile.runner_type == "avgrs.official/cl-gpu-docker-v2"
        assert spec.acceptance_criteria["mode"] == "REVIEWER_LEASE"
        assert [s.name for s in spec.execution_profile.input_slots] == [
            CANDIDATE_BUNDLE_SLOT
        ]
        assert [s.name for s in spec.execution_profile.output_slots] == [
            TELEMETRY_OUTPUT_SLOT
        ]

        cfg = HiddenBenchmarkConfig(worker_id="gpu-worker-1", synthetic=True)
        assert cfg.runner_type == "avgrs.official/cl-gpu-docker-v2"
        assert cfg.exclude_disputed is True

        with pytest.raises(ValueError):
            HiddenBenchmarkConfig(worker_id="gpu-bad-1", synthetic=False, data_dir=None)
        with pytest.raises(ValueError):
            HiddenBenchmarkConfig(
                worker_id="gpu-bad-2", synthetic=True, data_dir=tmp_path
            )

    def test_hidden_benchmark_zero_sqlite_and_file_queue_coupling(self):
        forbidden_modules = {
            "sqlite3",
            "hidden_benchmark",
            "avgrs_workspace",
            "httpx",
            "requests",
            "fastapi",
            "uvicorn",
            "yaml",
        }
        forbidden_tokens = (
            "state/queue",
            ".daemon_heartbeat",
            "avgrs_workspace",
            "experiments.db",
            "synthesis_jobs",
        )

        # Verify pure stdlib & zero legacy coupling across all client modules
        adapter_path = CLIENT_SRC_DIR / "hidden_benchmark_adapter.py"
        assert adapter_path.is_file()

        for py_file in sorted(CLIENT_SRC_DIR.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        assert root not in forbidden_modules, (
                            f"{py_file.name} imports forbidden module {alias.name!r}"
                        )
                elif isinstance(node, ast.ImportFrom) and node.module is not None:
                    root = node.module.split(".")[0]
                    assert root not in forbidden_modules, (
                        f"{py_file.name} imports from forbidden module {node.module!r}"
                    )

        # Verify zero non-docstring string references to legacy queue/DB paths
        adapter_tree = ast.parse(
            adapter_path.read_text(encoding="utf-8"), filename=str(adapter_path)
        )
        docstring_ids: set[int] = set()
        for node in ast.walk(adapter_tree):
            if isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                if (
                    node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    docstring_ids.add(id(node.body[0].value))

        for node in ast.walk(adapter_tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstring_ids
            ):
                for tok in forbidden_tokens:
                    assert tok not in node.value, (
                        f"hidden_benchmark_adapter.py references legacy token {tok!r}"
                    )

    def test_hidden_benchmark_claims_with_runner_type_and_exclude_disputed(
        self, mock_server: MockAvgrsServer, evidencer_client: AvgrsClient
    ):
        files = _make_candidate_bundle_files()
        bundle_bytes = make_tar_gz_bundle(files)
        bundle_sha = mock_server.seed_blob(bundle_bytes, media_type="application/gzip")
        bundle_ref = {
            "slot": CANDIDATE_BUNDLE_SLOT,
            "sha256": bundle_sha,
            "media_type": "application/gzip",
            "size_bytes": len(bundle_bytes),
        }

        # Seed a disputed job first — must be skipped because exclude_disputed=True
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="continual-learning-gpu-v2",
                runner_type=HIDDEN_BENCHMARK_RUNNER_TYPE,
                node_id="node-disputed-gpu",
                pinned_tx_id="tx-disp-1",
                artifacts=[bundle_ref],
                disputes={"open_count": 1, "contested_tx_ids": ["tx-disp-1"]},
                lease_id="lease-disputed",
                claim_token="tok-disputed",
            )
        )
        # Seed a clean non-disputed job second — must be claimed
        clean_node = make_node_detail(
            node_id="node-clean-gpu",
            direction_id="continual-learning-gpu-v2",
            payload={
                "title": "Replay buffer v2",
                "source_entry": "src/learner.py",
                "max_tier": 1,
            },
            input_artifacts=[bundle_ref],
            base_stage=NodeStage.VERIFIED,
            head_tx_id="tx-clean-1",
        )
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="continual-learning-gpu-v2",
                runner_type=HIDDEN_BENCHMARK_RUNNER_TYPE,
                node_id="node-clean-gpu",
                pinned_tx_id="tx-clean-1",
                node=clean_node,
                artifacts=[bundle_ref],
                lease_id="lease-clean-gpu",
                claim_token="tok-clean-gpu",
            )
        )

        telemetry = make_valid_hidden_benchmark_telemetry(
            benchmark_mode="synthetic",
            status="COMPLETED",
            tier_reached=1,
            primary_score=0.88,
            source_entry="src/learner.py",
            source_hashes=_bundle_source_hashes(files),
        )
        telemetry["experiment_id"] = "node-clean-gpu"
        telemetry_bytes = json.dumps(telemetry).encode("utf-8")
        fake_runner = _RecordingContainerRunner(
            ContainerExecutionResult(
                returncode=0,
                telemetry=telemetry,
                telemetry_bytes=telemetry_bytes,
            )
        )

        adapter = HiddenBenchmarkEvidenceClient(
            evidencer_client,
            HiddenBenchmarkConfig(
                worker_id="gpu-worker-1",
                synthetic=True,
                renew_interval_sec=0.5,
            ),
            container_runner=fake_runner,
        )
        assert adapter.runner_type == "avgrs.official/cl-gpu-docker-v2"
        assert adapter.exclude_disputed is True

        tick = adapter.run_once()
        assert tick.status is WorkerTickStatus.SUBMITTED
        assert tick.node_id == "node-clean-gpu"
        assert tick.lease_id == "lease-clean-gpu"

        claim_reqs = mock_server.requests_for("POST", f"{API_PREFIX}/leases/claim")
        assert len(claim_reqs) == 1
        claim_body = claim_reqs[0].json_body()
        assert claim_body["runner_types"] == ["avgrs.official/cl-gpu-docker-v2"]
        assert claim_body["exclude_disputed"] is True

        # Container was invoked once after bundle download & verification
        assert len(fake_runner.calls) == 1
        assert len(mock_server.submissions) == 1
        sub_body = mock_server.submissions[0]["body"]
        assert isinstance(sub_body, dict)
        assert sub_body["evidence_payload"]["metrics"]["primary_score"] == 0.88  # type: ignore[index]
        assert any(
            art["slot"] == TELEMETRY_OUTPUT_SLOT  # type: ignore[index]
            for art in sub_body["output_artifacts"]  # type: ignore[union-attr]
        )

    def test_hidden_benchmark_verifies_sha256_before_container_execution(
        self,
        mock_server: MockAvgrsServer,
        evidencer_client: AvgrsClient,
        tmp_path: Path,
    ):
        files = _make_candidate_bundle_files()
        bundle_bytes = make_tar_gz_bundle(files)
        bundle_sha = mock_server.seed_blob(bundle_bytes, media_type="application/gzip")
        mock_server.corrupt_artifact_download(bundle_sha, b"tampered-not-matching-sha")

        bundle_ref = ArtifactRef(
            slot=CANDIDATE_BUNDLE_SLOT,
            sha256=bundle_sha,
            media_type="application/gzip",
            size_bytes=len(bundle_bytes),
        )
        work_item = make_work_item(
            lease_id="lease-corrupt-gpu",
            claim_token="tok-corrupt-gpu",
            direction_id="continual-learning-gpu-v2",
            node_id="node-corrupt-gpu",
            node=make_node_detail(
                node_id="node-corrupt-gpu",
                direction_id="continual-learning-gpu-v2",
                payload={"title": "Tampered", "source_entry": "src/learner.py"},
                input_artifacts=(bundle_ref,),
            ),
            artifacts=(bundle_ref,),
            disputes=DisputesSummary(),
        )

        fake_runner = _RecordingContainerRunner(
            ContainerExecutionResult(returncode=0, telemetry={}, telemetry_bytes=b"{}")
        )
        adapter = HiddenBenchmarkEvidenceClient(
            evidencer_client,
            HiddenBenchmarkConfig(worker_id="gpu-worker-sha", synthetic=True),
            container_runner=fake_runner,
        )

        with pytest.raises(ArtifactIntegrityError):
            adapter.download_and_verify_bundle(work_item, tmp_path / "stage")

        with pytest.raises(ArtifactIntegrityError):
            adapter.execute(work_item, threading.Event())

        # Container execution MUST NEVER run if SHA-256 verification fails
        assert len(fake_runner.calls) == 0

    def test_hidden_benchmark_blocks_tar_path_traversal(
        self,
        mock_server: MockAvgrsServer,
        evidencer_client: AvgrsClient,
        tmp_path: Path,
    ):
        malicious_bundle = make_tar_gz_bundle(
            {"../escape.py": b"print('escaped')\n", "src/learner.py": b"pass\n"}
        )
        bundle_sha = mock_server.seed_blob(
            malicious_bundle, media_type="application/gzip"
        )
        bundle_ref = ArtifactRef(
            slot=CANDIDATE_BUNDLE_SLOT,
            sha256=bundle_sha,
            media_type="application/gzip",
            size_bytes=len(malicious_bundle),
        )
        work_item = make_work_item(
            lease_id="lease-traversal",
            claim_token="tok-traversal",
            direction_id="continual-learning-gpu-v2",
            node_id="node-traversal",
            artifacts=(bundle_ref,),
        )
        adapter = HiddenBenchmarkEvidenceClient(
            evidencer_client,
            HiddenBenchmarkConfig(worker_id="gpu-worker-safe", synthetic=True),
        )
        staging_dir = tmp_path / "sandbox"
        staging_dir.mkdir()
        with pytest.raises((ValueError, AvgrsClientError)):
            adapter.download_and_verify_bundle(work_item, staging_dir)
        assert not (tmp_path / "escape.py").exists()

    def test_hidden_benchmark_builds_airgapped_container_command(
        self, evidencer_client: AvgrsClient, tmp_path: Path
    ):
        work_item = make_work_item(
            direction_id="continual-learning-gpu-v2",
            node_id="node-cmd",
            node=make_node_detail(
                node_id="node-cmd",
                direction_id="continual-learning-gpu-v2",
                payload={
                    "title": "Airgapped cmd",
                    "source_entry": "src/learner.py",
                    "max_tier": 2,
                },
            ),
        )
        adapter = HiddenBenchmarkEvidenceClient(
            evidencer_client,
            HiddenBenchmarkConfig(worker_id="gpu-worker-cmd", synthetic=True),
        )
        cmd = adapter.build_container_command(
            work_item=work_item,
            candidate_dir=tmp_path / "cand",
            output_dir=tmp_path / "out",
        )
        assert "--network=none" in cmd or ("--network" in cmd and "none" in cmd)
        assert "--read-only" in cmd

    def test_hidden_benchmark_distinguishes_infra_error_vs_candidate_failure(
        self, mock_server: MockAvgrsServer, evidencer_client: AvgrsClient
    ):
        files = _make_candidate_bundle_files()
        bundle_bytes = make_tar_gz_bundle(files)
        bundle_sha = mock_server.seed_blob(bundle_bytes, media_type="application/gzip")
        bundle_ref = ArtifactRef(
            slot=CANDIDATE_BUNDLE_SLOT,
            sha256=bundle_sha,
            media_type="application/gzip",
            size_bytes=len(bundle_bytes),
        )
        work_item = make_work_item(
            lease_id="lease-err-split",
            claim_token="tok-err-split",
            direction_id="continual-learning-gpu-v2",
            node_id="node-err-split",
            node=make_node_detail(
                node_id="node-err-split",
                direction_id="continual-learning-gpu-v2",
                payload={"title": "Err split", "source_entry": "src/learner.py"},
                input_artifacts=(bundle_ref,),
            ),
            artifacts=(bundle_ref,),
        )

        # 1. Host/Docker daemon error (no telemetry) -> RunnerInfraError (RELEASE)
        infra_adapter = HiddenBenchmarkEvidenceClient(
            evidencer_client,
            HiddenBenchmarkConfig(worker_id="gpu-infra", synthetic=True),
            container_runner=_RecordingContainerRunner(
                ContainerExecutionResult(
                    returncode=125,
                    telemetry=None,
                    telemetry_bytes=b"",
                    stderr="Cannot connect to the Docker daemon",
                )
            ),
        )
        with pytest.raises(RunnerInfraError):
            infra_adapter.execute(work_item, threading.Event())

        # 2. Candidate code failure with FAILED telemetry -> CandidateExecutionFailure
        failed_tel = make_valid_hidden_benchmark_telemetry(
            benchmark_mode="synthetic",
            status="FAILED",
            tier_reached=0,
            primary_score=None,
            source_entry="src/learner.py",
            source_hashes=_bundle_source_hashes(files),
        )
        failed_tel["experiment_id"] = "node-err-split"
        cand_adapter = HiddenBenchmarkEvidenceClient(
            evidencer_client,
            HiddenBenchmarkConfig(worker_id="gpu-cand", synthetic=True),
            container_runner=_RecordingContainerRunner(
                ContainerExecutionResult(
                    returncode=1,
                    telemetry=failed_tel,
                    telemetry_bytes=json.dumps(failed_tel).encode("utf-8"),
                )
            ),
        )
        with pytest.raises(CandidateExecutionFailure):
            cand_adapter.execute(work_item, threading.Event())

    def test_h5_hidden_benchmark_missing_dataset_raises_runner_infra_error(
        self, mock_server: MockAvgrsServer, evidencer_client: AvgrsClient
    ):
        """H5: Host missing-dataset FAILED telemetry must RELEASE (RunnerInfraError)."""
        files = _make_candidate_bundle_files()
        bundle_bytes = make_tar_gz_bundle(files)
        bundle_sha = mock_server.seed_blob(bundle_bytes, media_type="application/gzip")
        bundle_ref = ArtifactRef(
            slot=CANDIDATE_BUNDLE_SLOT,
            sha256=bundle_sha,
            media_type="application/gzip",
            size_bytes=len(bundle_bytes),
        )
        work_item = make_work_item(
            lease_id="lease-missing-data",
            claim_token="tok-missing-data",
            direction_id="continual-learning-gpu-v2",
            node_id="node-missing-data",
            node=make_node_detail(
                node_id="node-missing-data",
                direction_id="continual-learning-gpu-v2",
                payload={"title": "Missing data", "source_entry": "src/learner.py"},
                input_artifacts=(bundle_ref,),
            ),
            artifacts=(bundle_ref,),
        )
        # runner.py:310 emits FAILED telemetry with "Unable to load tier 1 data: ..."
        missing_data_tel = make_valid_hidden_benchmark_telemetry(
            benchmark_mode="real",
            status="FAILED",
            tier_reached=0,
            primary_score=None,
            source_entry="src/learner.py",
            source_hashes=_bundle_source_hashes(files),
        )
        missing_data_tel["abort_reason"] = (
            "Unable to load tier 1 data: FileNotFoundError: MNIST not found"
        )
        missing_data_tel["experiment_id"] = "node-missing-data"

        adapter = HiddenBenchmarkEvidenceClient(
            evidencer_client,
            HiddenBenchmarkConfig(
                worker_id="gpu-missing-data",
                synthetic=False,
                data_dir=Path("/nonexistent/datasets"),
            ),
            container_runner=_RecordingContainerRunner(
                ContainerExecutionResult(
                    returncode=1,
                    telemetry=missing_data_tel,
                    telemetry_bytes=json.dumps(missing_data_tel).encode("utf-8"),
                )
            ),
        )
        with pytest.raises(RunnerInfraError):
            adapter.execute(work_item, threading.Event())

    def test_m3_hidden_benchmark_rejects_telemetry_from_wrong_node_id(
        self, mock_server: MockAvgrsServer, evidencer_client: AvgrsClient
    ):
        """M3: Telemetry claiming another experiment_id must be rejected."""
        files = _make_candidate_bundle_files()
        bundle_bytes = make_tar_gz_bundle(files)
        bundle_sha = mock_server.seed_blob(bundle_bytes, media_type="application/gzip")
        bundle_ref = ArtifactRef(
            slot=CANDIDATE_BUNDLE_SLOT,
            sha256=bundle_sha,
            media_type="application/gzip",
            size_bytes=len(bundle_bytes),
        )
        work_item = make_work_item(
            lease_id="lease-wrong-exp",
            claim_token="tok-wrong-exp",
            direction_id="continual-learning-gpu-v2",
            node_id="node-expected-1",
            node=make_node_detail(
                node_id="node-expected-1",
                direction_id="continual-learning-gpu-v2",
                payload={"title": "Wrong exp", "source_entry": "src/learner.py"},
                input_artifacts=(bundle_ref,),
            ),
            artifacts=(bundle_ref,),
        )
        wrong_tel = make_valid_hidden_benchmark_telemetry(
            benchmark_mode="synthetic",
            status="COMPLETED",
            tier_reached=1,
            primary_score=0.88,
            source_entry="src/learner.py",
            source_hashes=_bundle_source_hashes(files),
        )
        wrong_tel["experiment_id"] = "node-completely-different-999"

        adapter = HiddenBenchmarkEvidenceClient(
            evidencer_client,
            HiddenBenchmarkConfig(worker_id="gpu-wrong-exp", synthetic=True),
            container_runner=_RecordingContainerRunner(
                ContainerExecutionResult(
                    returncode=0,
                    telemetry=wrong_tel,
                    telemetry_bytes=json.dumps(wrong_tel).encode("utf-8"),
                )
            ),
        )
        with pytest.raises(RunnerInfraError):
            adapter.execute(work_item, threading.Event())


class TestStarterAdversarialRegressions:
    def test_h3_starter_verifier_enforces_registered_direction_acceptance_criteria(
        self,
        mock_server: MockAvgrsServer,
        evidencer_client: AvgrsClient,
        reviewer_client: AvgrsClient,
    ):
        """H3: Verifier must read Direction's acceptance_criteria, not local default."""
        # Register Direction with strict min_win_rate=0.95 (exceeding bot's score).
        strict_spec = build_starter_direction_spec(
            direction_id="chess-strict-95",
            min_win_rate=0.95,
        )
        evidencer_client.create_direction(strict_spec)

        runner = StarterEvidenceRunner(
            evidencer_client,
            StarterEvidenceConfig(worker_id="ev-h3", games_per_match=8, seed=42),
        )
        eval_result = runner.evaluate_bot(
            GOOD_BOT_SOURCE,
            entry_symbol="choose_move",
            seed=42,
            games_per_match=8,
            cancel_event=threading.Event(),
        )
        assert eval_result.win_rate < 0.95

        bot_sha = mock_server.seed_blob(GOOD_BOT_SOURCE, media_type="text/x-python")
        tr_sha = mock_server.seed_blob(
            eval_result.transcript_bytes, media_type="application/json"
        )
        bot_ref = ArtifactRef(
            slot=STARTER_INPUT_SLOT,
            sha256=bot_sha,
            media_type="text/x-python",
            size_bytes=len(GOOD_BOT_SOURCE),
        )
        tr_ref = ArtifactRef(
            slot=STARTER_OUTPUT_SLOT,
            sha256=tr_sha,
            media_type="application/json",
            size_bytes=len(eval_result.transcript_bytes),
        )
        work_item = make_work_item(
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            direction_id="chess-strict-95",
            node_id="node-h3",
            pinned_tx_id="tx-ev-h3",
            node=make_node_detail(
                node_id="node-h3",
                direction_id="chess-strict-95",
                payload={
                    "title": "H3 bot",
                    "summary": "Scores below Direction's 0.95 bar",
                    "entry_symbol": "choose_move",
                    "seed": 42,
                },
                input_artifacts=(bot_ref,),
                output_artifacts=(tr_ref,),
                evidence_attestations=[
                    {
                        "attestation_id": "att-h3",
                        "actor_id": "actor-evidencer",
                        "evidence_payload": eval_result.to_evidence_payload(),
                        "output_artifacts": [
                            {
                                "slot": STARTER_OUTPUT_SLOT,
                                "sha256": tr_sha,
                                "media_type": "application/json",
                                "size_bytes": len(eval_result.transcript_bytes),
                            }
                        ],
                        "receipt": {"worker_id": "ev-h3"},
                        "submitted_at": 1_700_000_010.0,
                    }
                ],
                base_stage=NodeStage.EVIDENCED,
                head_tx_id="tx-ev-h3",
            ),
            artifacts=(bot_ref, tr_ref),
        )

        # Reviewer local config has permissive min_win_rate=0.0, yet Direction demands
        # 0.95 — reviewer MUST honor Direction's registered acceptance_criteria!
        verifier = StarterAcceptanceVerifier(
            reviewer_client,
            StarterVerifierConfig(
                worker_id="ver-h3",
                actor_id="actor-reviewer",
                min_win_rate=0.0,
            ),
        )
        decision = verifier.verify(work_item, threading.Event())
        assert isinstance(decision, StarterVerificationDecision)
        assert decision.verdict is AuditVerdict.FAIL

    def test_h4_starter_direction_pins_sample_size_and_rejects_undersampled_evidence(
        self,
        mock_server: MockAvgrsServer,
        evidencer_client: AvgrsClient,
        reviewer_client: AvgrsClient,
    ):
        """H4: Starter evidence schema & verifier must reject 1-game cherry-picking."""
        spec = build_starter_direction_spec(direction_id="chess-h4", min_win_rate=0.0)
        games_prop = spec.execution_profile.evidence_schema["properties"][  # type: ignore[index]
            "games_played"
        ]
        # Direction schema must constrain games_played >= 8 (not allow 0 or 1 game).
        min_games = games_prop.get("const", games_prop.get("minimum", 0))  # type: ignore[union-attr]
        assert isinstance(min_games, int) and min_games >= 8

        evidencer_client.create_direction(spec)
        runner = StarterEvidenceRunner(
            evidencer_client,
            StarterEvidenceConfig(worker_id="ev-h4", games_per_match=1, seed=42),
        )
        one_game = runner.evaluate_bot(
            GOOD_BOT_SOURCE,
            entry_symbol="choose_move",
            seed=42,
            games_per_match=1,
            cancel_event=threading.Event(),
        )
        bot_sha = mock_server.seed_blob(GOOD_BOT_SOURCE, media_type="text/x-python")
        tr_sha = mock_server.seed_blob(
            one_game.transcript_bytes, media_type="application/json"
        )
        bot_ref = ArtifactRef(
            slot=STARTER_INPUT_SLOT,
            sha256=bot_sha,
            media_type="text/x-python",
            size_bytes=len(GOOD_BOT_SOURCE),
        )
        tr_ref = ArtifactRef(
            slot=STARTER_OUTPUT_SLOT,
            sha256=tr_sha,
            media_type="application/json",
            size_bytes=len(one_game.transcript_bytes),
        )
        work_item = make_work_item(
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            direction_id="chess-h4",
            node_id="node-h4",
            pinned_tx_id="tx-ev-h4",
            node=make_node_detail(
                node_id="node-h4",
                direction_id="chess-h4",
                payload={
                    "title": "Undersampled 1-game bot",
                    "summary": "Cherry-picked 1-game match",
                    "entry_symbol": "choose_move",
                    "seed": 42,
                },
                input_artifacts=(bot_ref,),
                output_artifacts=(tr_ref,),
                evidence_attestations=[
                    {
                        "attestation_id": "att-h4",
                        "actor_id": "actor-evidencer",
                        "evidence_payload": one_game.to_evidence_payload(),
                        "output_artifacts": [
                            {
                                "slot": STARTER_OUTPUT_SLOT,
                                "sha256": tr_sha,
                                "media_type": "application/json",
                                "size_bytes": len(one_game.transcript_bytes),
                            }
                        ],
                        "receipt": {"worker_id": "ev-h4"},
                        "submitted_at": 1_700_000_010.0,
                    }
                ],
                base_stage=NodeStage.EVIDENCED,
                head_tx_id="tx-ev-h4",
            ),
            artifacts=(bot_ref, tr_ref),
        )
        verifier = StarterAcceptanceVerifier(
            reviewer_client,
            StarterVerifierConfig(
                worker_id="ver-h4", actor_id="actor-reviewer", min_win_rate=0.0
            ),
        )
        decision = verifier.verify(work_item, threading.Event())
        assert decision.verdict is AuditVerdict.FAIL

    def test_m4_starter_verifier_scopes_claims_to_starter_runner_type(
        self,
        reviewer_client: AvgrsClient,
    ):
        """M4: StarterAcceptanceVerifier must scope lease claims to starter runner."""
        verifier = StarterAcceptanceVerifier(
            reviewer_client,
            StarterVerifierConfig(
                worker_id="ver-m4",
                actor_id="actor-reviewer",
            ),
        )
        worker = verifier.build_worker()
        assert worker.config.runner_types == (STARTER_RUNNER_TYPE,)
