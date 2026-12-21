"""Fast computer-verifiable starter Direction contract, runner & verifier.

Defines the pure-stdlib starter Direction `avgrs.official/mini-chess-arena-v1`
for rapid offline swarm simulation and end-to-end verification of:
- `StarterEvidenceRunner` (`EVIDENCE_RUN` lease): downloads & SHA-256 verifies
  `bot_source`, runs a deterministic seeded arena match, uploads
  `match_transcript`, and submits evidence (or raises
  `CandidateExecutionFailure` on candidate error).
- `StarterAcceptanceVerifier` (`ACCEPTANCE_REVIEW` lease): demonstrates
  Stage 4.2 `REVIEWER_LEASE` anti-forgery by enforcing `actor_id` separation
  and independently re-executing the pinned `bot_source` to detect tampered
  metrics or transcripts.
"""

from __future__ import annotations

import ast
import hashlib
import json
import operator
import random
import threading
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from types import MappingProxyType

from avgrs.client.errors import (
    ApiClientError,
    ArtifactIntegrityError,
    CandidateExecutionFailure,
    RunnerInfraError,
)
from avgrs.client.http_client import (
    ArtifactSlotSpec,
    AvgrsClient,
    DirectionMetricSpec,
    DirectionSpec,
    ExecutionProfileSpec,
    WorkItem,
)
from avgrs.client.worker import (
    LeaseWorker,
    SubmissionPayload,
    WorkerConfig,
    WorkerTickResult,
)
from avgrs.core.types import JsonValue, MetricOrder, StageTTLs
from avgrs.protocol.schemas import AuditVerdict, MetricAggregation, WorkKind

__all__ = [
    "STARTER_EVIDENCE_SCHEMA",
    "STARTER_HYPOTHESIS_SCHEMA",
    "STARTER_INPUT_SLOT",
    "STARTER_OUTPUT_SLOT",
    "STARTER_RUNNER_TYPE",
    "StarterAcceptanceVerifier",
    "StarterEvaluationResult",
    "StarterEvidenceConfig",
    "StarterEvidenceRunner",
    "StarterVerificationDecision",
    "StarterVerifierConfig",
    "build_starter_direction_spec",
]

STARTER_RUNNER_TYPE: str = "avgrs.official/mini-chess-arena-v1"
STARTER_INPUT_SLOT: str = "bot_source"
STARTER_OUTPUT_SLOT: str = "match_transcript"

STARTER_HYPOTHESIS_SCHEMA: Mapping[str, JsonValue] = MappingProxyType(
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["title", "summary", "entry_symbol"],
        "properties": {
            "title": {"type": "string", "minLength": 1},
            "summary": {"type": "string", "minLength": 1},
            "entry_symbol": {"type": "string", "minLength": 1},
            "seed": {"type": "integer", "minimum": 0, "default": 42},
        },
    }
)

STARTER_EVIDENCE_SCHEMA: Mapping[str, JsonValue] = MappingProxyType(
    {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "status",
            "win_rate",
            "avg_plies",
            "seed",
            "transcript_sha256",
        ],
        # A crashed bot has no completed match to report.
        "if": {"properties": {"status": {"const": "COMPLETED"}}},
        "then": {"required": ["games_played"]},
        "else": {"required": ["failure_reason"]},
        "properties": {
            "status": {
                "type": "string",
                "enum": ["COMPLETED", "CANDIDATE_FAILED"],
            },
            "win_rate": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "games_played": {"type": "integer", "const": 8},
            "avg_plies": {"type": "number", "minimum": 0.0},
            "seed": {"type": "integer", "minimum": 0},
            "transcript_sha256": {
                "type": "string",
                "pattern": r"^[0-9a-f]{64}$",
            },
            "failure_reason": {"type": ["string", "null"]},
        },
    }
)


def build_starter_direction_spec(
    *,
    direction_id: str = "mini-chess-arena-v1",
    min_win_rate: float = 0.55,
    allow_self_attestation: bool = False,
    required_evidence_count: int = 1,
    appeal_cooldown_sec: float = 0.0,
    metric_aggregation: MetricAggregation | str | None = None,
) -> DirectionSpec:
    """Build the frozen `DirectionSpec` for `avgrs.official/mini-chess-arena-v1`."""
    return DirectionSpec(
        direction_id=direction_id,
        title="Mini-Chess Deterministic Bot Arena (Starter v1)",
        description=(
            "Fast computer-verifiable starter Direction evaluating pure-Python "
            "mini-chess bots deterministically under REVIEWER_LEASE re-execution."
        ),
        hypothesis_schema=STARTER_HYPOTHESIS_SCHEMA,
        verification_rubric=(
            "Verify bot_source is self-contained pure Python implementing "
            "entry_symbol without network or filesystem side effects."
        ),
        execution_profile=ExecutionProfileSpec(
            runner_type=STARTER_RUNNER_TYPE,
            input_slots=(
                ArtifactSlotSpec(
                    name=STARTER_INPUT_SLOT,
                    media_type="text/x-python",
                    max_bytes=262_144,
                    required=True,
                    description="Candidate mini-chess bot Python source file.",
                ),
            ),
            evidence_schema=STARTER_EVIDENCE_SCHEMA,
            output_slots=(
                ArtifactSlotSpec(
                    name=STARTER_OUTPUT_SLOT,
                    media_type="application/json",
                    max_bytes=1_048_576,
                    required=True,
                    description="Deterministic move-by-move match transcript JSON.",
                ),
            ),
        ),
        acceptance_criteria={
            "mode": "REVIEWER_LEASE",
            "min_win_rate": min_win_rate,
            "require_independent_reexecution": True,
        },
        indexed_metrics=(
            DirectionMetricSpec(
                name="win_rate",
                pointer="/win_rate",
                order=MetricOrder.DESC,
                aggregation=metric_aggregation,
            ),
        ),
        stage_ttls=StageTTLs(
            proposal_sec=3600.0,
            verified_sec=3600.0,
            evidenced_sec=3600.0,
        ),
        appeal_cooldown_sec=appeal_cooldown_sec,
        required_evidence_count=required_evidence_count,
        max_concurrent_leases=required_evidence_count,
        allow_self_attestation=allow_self_attestation,
    )


@dataclass(frozen=True, slots=True)
class StarterEvidenceConfig:
    """Configuration for `StarterEvidenceRunner`."""

    worker_id: str
    runner_type: str = STARTER_RUNNER_TYPE
    direction_ids: tuple[str, ...] | None = None
    exclude_disputed: bool = False
    games_per_match: int = 8
    seed: int = 42
    requested_ttl_sec: float = 120.0
    renew_interval_sec: float = 30.0
    poll_interval_sec: float = 1.0


@dataclass(frozen=True, slots=True)
class StarterVerifierConfig:
    """Configuration for independent `StarterAcceptanceVerifier`.

    The local min_win_rate is retained for SDK compatibility. Only a registered
    Direction can impose a score cutoff.
    """

    worker_id: str
    actor_id: str
    direction_ids: tuple[str, ...] | None = None
    exclude_disputed: bool = False
    min_win_rate: float = 0.55
    win_rate_tolerance: float = 1e-6
    allow_self_attestation: bool = False
    requested_ttl_sec: float = 120.0
    renew_interval_sec: float = 30.0
    poll_interval_sec: float = 1.0


@dataclass(frozen=True, slots=True)
class StarterEvaluationResult:
    """Deterministic output of running a candidate bot in the mini-chess arena."""

    status: str
    win_rate: float
    games_played: int
    avg_plies: float
    seed: int
    transcript_bytes: bytes
    transcript_sha256: str
    failure_reason: str | None = None

    def to_evidence_payload(self) -> dict[str, JsonValue]:
        """Omit the match length when a candidate failed before completion."""
        payload: dict[str, JsonValue] = {
            "status": self.status,
            "win_rate": self.win_rate,
            "avg_plies": self.avg_plies,
            "seed": self.seed,
            "transcript_sha256": self.transcript_sha256,
            "failure_reason": self.failure_reason,
        }
        if self.status == "COMPLETED":
            payload["games_played"] = self.games_played
        return payload


@dataclass(frozen=True, slots=True)
class StarterVerificationDecision:
    """Independent re-execution verdict produced by `StarterAcceptanceVerifier`."""

    verdict: AuditVerdict
    reason_code: str | None
    claimed_win_rate: float | None
    recomputed_win_rate: float | None
    tampered_evidence_detected: bool
    review_receipt: Mapping[str, JsonValue]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "review_receipt",
            MappingProxyType(dict(self.review_receipt)),
        )


class _Bot:
    """Interpret move selectors without executing arbitrary uploaded code.

    Supports local assignments, for/if, return, indexing, comparisons and a
    few deterministic builtins. No imports, attribute access, or user calls.
    """

    _functions = {"sorted": sorted, "len": len, "min": min, "max": max}
    _comparisons = {
        ast.Eq: operator.eq,
        ast.NotEq: operator.ne,
        ast.In: lambda a, b: a in b,
        ast.NotIn: lambda a, b: a not in b,
        ast.Lt: operator.lt,
        ast.Gt: operator.gt,
        ast.LtE: operator.le,
        ast.GtE: operator.ge,
    }

    def __init__(self, source: bytes, name: str) -> None:
        if len(source) > 262144:
            raise ValueError("Oversized source")
        tree = ast.parse(source.decode("utf-8"))
        functions = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == name
        ]
        if len(functions) != 1 or len(tree.body) != 1:
            raise ValueError("Expected one self-contained entry function")
        self.fn = functions[0]
        args = self.fn.args
        if self.fn.decorator_list or args.kwonlyargs or args.vararg or args.kwarg:
            raise ValueError("Expected a plain two-argument selector")
        self.board_arg, self.moves_arg = (arg.arg for arg in self.fn.args.args)

    def _step(self) -> None:
        self.remaining -= 1
        if self.remaining < 0:
            raise ValueError("Bot step budget exhausted")

    def _expr(self, node: ast.expr) -> object:
        self._step()
        match node:
            case ast.Name(id=name):
                return self.scope[name]
            case ast.Constant(value=str(value)) if len(value) <= 128:
                return value
            case ast.Constant(value=int(value)):
                return value
            case ast.UnaryOp(op=ast.USub(), operand=ast.Constant(value=int(number))):
                return -number
            case ast.Subscript(value=value, slice=index):
                return self._expr(value)[self._expr(index)]
            case ast.Call(func=ast.Name(id=name), args=[arg], keywords=[]):
                return self._functions[name](self._expr(arg))
            case ast.Compare(left=left, ops=[op], comparators=[right]):
                return self._comparisons[type(op)](self._expr(left), self._expr(right))
            case ast.IfExp(test=test, body=yes, orelse=no):
                return self._expr(yes if self._expr(test) else no)
            case _:
                raise ValueError("Unsupported bot expression")

    def _block(self, statements: list[ast.stmt]) -> str | None:
        for statement in statements:
            self._step()
            match statement:
                case ast.Return(value=ast.expr() as expr):
                    move = self._expr(expr)
                    if not isinstance(move, str):
                        raise ValueError("Expected move string")
                    return move
                case ast.Assign(targets=[ast.Name(id=name)], value=expr):
                    self.scope[name] = self._expr(expr)
                case ast.If(test=test, body=yes, orelse=no):
                    result = self._block(yes if self._expr(test) else no)
                    if result is not None:
                        return result
                case ast.For(target=ast.Name(id=name), iter=expr, body=body, orelse=[]):
                    for item in self._expr(expr):
                        self.scope[name] = item
                        result = self._block(body)
                        if result is not None:
                            return result
                case _:
                    raise ValueError("Unsupported bot statement")
        return None

    def move(self, board: dict[str, str], moves: list[str]) -> str:
        self.remaining = 1000
        self.scope = {self.board_arg: board, self.moves_arg: moves}
        move = self._block(self.fn.body)
        if move not in moves:
            raise ValueError("Illegal move")
        return move


def _legal_moves(board: dict[str, str], color: str) -> list[str]:
    moves = []
    for square, piece in board.items():
        if piece != color:
            continue
        rank = int(square[1]) + (1 if color == "white" else -1)
        for offset in (-1, 0, 1):
            target = chr(ord(square[0]) + offset) + str(rank)
            advances = offset == 0 and target not in board
            captures = offset != 0 and target in board and board[target] != color
            if advances or captures:
                moves.append(square + target)
    return sorted(moves)


def _game(
    bot: _Bot, side: str, rng: random.Random, cancel: threading.Event
) -> tuple[bool, list[str]]:
    board = {
        file + rank: color
        for file in "abcd"
        for rank, color in [("1", "white"), ("4", "black")]
    }
    turn = "white"
    history = []
    while True:
        if cancel.is_set():
            raise RunnerInfraError("Match cancelled")
        moves = _legal_moves(board, turn)
        if not moves:
            return turn != side, history
        move = bot.move(board, moves) if turn == side else rng.choice(moves)
        history.append(move)
        board[move[2:]] = board.pop(move[:2])
        if move[-1] in "14":
            return turn == side, history
        turn = "black" if turn == "white" else "white"


def _source(client: AvgrsClient, item: WorkItem) -> bytes:
    ref = item.artifact_by_slot(STARTER_INPUT_SLOT)
    if ref is None:
        raise RunnerInfraError("Missing bot_source")
    return client.download_artifact(ref.sha256)


class StarterEvidenceRunner:
    """Reference fast computer-verifiable Evidence Runner (`EVIDENCE_RUN`).

    The starter game is 4x4 pawn chess. The bot receives a dictionary mapping
    occupied squares to "white" or "black" and legal moves like "a1a2".
    Bot and seeded baseline alternate colors. Promotion or immobilizing
    the opponent wins. Only a bounded Python subset runs on worker hosts.
    """

    def __init__(
        self,
        client: AvgrsClient,
        config: StarterEvidenceConfig,
    ) -> None:
        self.client: AvgrsClient = client
        self.config: StarterEvidenceConfig = config

    @property
    def runner_type(self) -> str:
        """Opaque Direction runner type claimed by this runner."""
        return self.config.runner_type

    def build_worker(self) -> LeaseWorker:
        """Construct a `LeaseWorker` bound to `EVIDENCE_RUN` and `runner_type`."""
        worker_cfg = WorkerConfig(
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id=self.config.worker_id,
            direction_ids=self.config.direction_ids,
            runner_types=(self.config.runner_type,),
            exclude_disputed=self.config.exclude_disputed,
            requested_ttl_sec=self.config.requested_ttl_sec,
            renew_interval_sec=self.config.renew_interval_sec,
            poll_interval_sec=self.config.poll_interval_sec,
        )
        return LeaseWorker(self.client, worker_cfg, self.execute)

    def evaluate_bot(
        self,
        bot_source: bytes,
        *,
        entry_symbol: str,
        seed: int,
        games_per_match: int,
        cancel_event: threading.Event,
    ) -> StarterEvaluationResult:
        """Deterministically evaluate candidate `bot_source` in the starter arena.

        Raises `CandidateExecutionFailure` if candidate code fails to parse,
        raises an exception, or returns illegal moves.
        """
        if not 1 <= games_per_match <= 1024:
            raise ValueError("Expected 1 to 1024 games")
        rng = random.Random(seed)
        games = []
        wins = plies = 0
        try:
            bot = _Bot(bot_source, entry_symbol)
            for idx in range(games_per_match):
                side = "white" if idx % 2 == 0 else "black"
                won, moves = _game(bot, side, rng, cancel_event)
                games.append({"side": side, "won": won, "moves": moves})
                wins += won
                plies += len(moves)
        except (ValueError, SyntaxError, TypeError, LookupError, RecursionError) as exc:
            failure = StarterEvaluationResult(
                "CANDIDATE_FAILED",
                0.0,
                0,
                0.0,
                seed,
                b"{}",
                hashlib.sha256(b"{}").hexdigest(),
                str(exc)[:200],
            )
            raise CandidateExecutionFailure(
                "CANDIDATE_FAILED", failure.to_evidence_payload()
            ) from exc
        transcript = json.dumps(
            {"seed": seed, "games": games}, sort_keys=True, separators=(",", ":")
        ).encode()
        return StarterEvaluationResult(
            "COMPLETED",
            wins / games_per_match,
            games_per_match,
            plies / games_per_match,
            seed,
            transcript,
            hashlib.sha256(transcript).hexdigest(),
        )

    def execute(
        self,
        work_item: WorkItem,
        cancel_event: threading.Event,
    ) -> SubmissionPayload:
        """Download `bot_source`, evaluate deterministically, upload transcript.

        M3-I contract:
        1. Locate `STARTER_INPUT_SLOT` on `work_item` and download with
           `verify_sha256=True`.
        2. Run `evaluate_bot(...)` observing `cancel_event` (aborting promptly
           on Item 15 local or transitive ancestor-taint `409 STAGE_INVALIDATED`
           without resurrecting the invalidated lease).
        3. Upload `match_transcript` via `client.upload_artifact(...)`.
        4. Return `SubmissionPayload` matching `EvidenceRunSubmission` (or
           raise `CandidateExecutionFailure` / `RunnerInfraError`); submitted
           with `Idempotency-Key` for Item 18 safe `2xx` replay.
        """
        payload = work_item.node["payload"]
        try:
            result = self.evaluate_bot(
                _source(self.client, work_item),
                entry_symbol=payload["entry_symbol"],
                seed=payload.get("seed", self.config.seed),
                games_per_match=self.config.games_per_match,
                cancel_event=cancel_event,
            )
        except CandidateExecutionFailure as exc:
            # The output slot is required even when there are no legal moves.
            empty = self.client.upload_artifact(b"{}", media_type="application/json")
            raise CandidateExecutionFailure(
                exc.reason_code,
                exc.evidence_payload,
                output_artifacts=(empty.to_artifact_ref(STARTER_OUTPUT_SLOT),),
            ) from exc
        artifact = self.client.upload_artifact(
            result.transcript_bytes,
            media_type="application/json",
            expected_sha256=result.transcript_sha256,
        )
        return SubmissionPayload(
            {
                "evidence_payload": result.to_evidence_payload(),
                "output_artifacts": [
                    asdict(artifact.to_artifact_ref(STARTER_OUTPUT_SLOT))
                ],
                "receipt": {"worker_id": self.config.worker_id},
            }
        )

    def run_once(self) -> WorkerTickResult:
        """Claim and process a single `EVIDENCE_RUN` work item."""
        return self.build_worker().run_once()


def _matches_integer(value: JsonValue, rule: Mapping[str, JsonValue]) -> bool:
    """Check starter numeric constraints before spending time on a replay."""
    return (
        type(value) is int
        and value == rule.get("const", value)
        and rule.get("minimum", value) <= value <= rule.get("maximum", value)
        and value in rule.get("enum", (value,))
    )


class StarterAcceptanceVerifier:
    """Independent `REVIEWER_LEASE` Acceptance re-verifier (`ACCEPTANCE_REVIEW`).

    Demonstrates Stage 4.2 anti-forgery: an untrusted Evidencer cannot
    self-accept forged metrics. This verifier checks `actor_id` separation,
    downloads pinned input/output artifacts with SHA-256 verification, and
    independently re-executes the deterministic arena match.
    """

    def __init__(
        self,
        client: AvgrsClient,
        config: StarterVerifierConfig,
    ) -> None:
        self.client: AvgrsClient = client
        self.config: StarterVerifierConfig = config

    def build_worker(self) -> LeaseWorker:
        """Construct a `LeaseWorker` bound to `ACCEPTANCE_REVIEW`."""
        worker_cfg = WorkerConfig(
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            worker_id=self.config.worker_id,
            direction_ids=self.config.direction_ids,
            runner_types=(STARTER_RUNNER_TYPE,),
            exclude_disputed=self.config.exclude_disputed,
            requested_ttl_sec=self.config.requested_ttl_sec,
            renew_interval_sec=self.config.renew_interval_sec,
            poll_interval_sec=self.config.poll_interval_sec,
        )
        return LeaseWorker(self.client, worker_cfg, self.handle_work_item)

    def verify(
        self,
        work_item: WorkItem,
        cancel_event: threading.Event,
    ) -> StarterVerificationDecision:
        """Independently re-execute pinned artifacts and check for tampering.

        M3-I contract:
        1. Enforce `self.config.actor_id != attestation["actor_id"]` unless
           `self.config.allow_self_attestation` is True (failing with
           `reason_code="SELF_ATTESTATION_FORBIDDEN"` or raising
           `ApiClientError` / returning `AuditVerdict.FAIL`).
        2. Download & SHA-256 verify `bot_source` and claimed `match_transcript`.
        3. Verify the registered sample and seed constraints before replay.
        4. Reject with `AuditVerdict.FAIL`, `reason_code="TAMPERED_EVIDENCE"`,
           and `tampered_evidence_detected=True` if recomputed `win_rate`
           differs beyond `win_rate_tolerance` or `transcript_sha256` mismatches.
        5. Reject candidate failures and enforce the Direction's optional
           `min_win_rate`. Reproducible low scores otherwise pass.
        """
        attestations = work_item.node["evidence_attestations"]
        claimed = recomputed = None
        threshold = None

        def decision(reason: str | None) -> StarterVerificationDecision:
            return StarterVerificationDecision(
                AuditVerdict.FAIL if reason else AuditVerdict.PASS,
                reason,
                claimed,
                recomputed,
                reason == "TAMPERED_EVIDENCE",
                {
                    "actor_id": self.config.actor_id,
                    "worker_id": self.config.worker_id,
                    "direction_id": work_item.direction_id,
                    "min_win_rate": threshold,
                    "claimed_win_rate": claimed,
                    "recomputed_win_rate": recomputed,
                    "attestation_ids": [a["attestation_id"] for a in attestations],
                },
            )

        if not self.config.allow_self_attestation and any(
            a["actor_id"] == self.config.actor_id for a in attestations
        ):
            return decision("SELF_ATTESTATION_FORBIDDEN")
        if not attestations:
            return decision("MISSING_EVIDENCE")

        try:
            direction = self.client.get_direction(work_item.direction_id)
            profile = direction["execution_profile"]
            if profile["runner_type"] != STARTER_RUNNER_TYPE:
                raise RunnerInfraError("Unsupported starter runner type")
            rules = profile["evidence_schema"]["properties"]
            games_rule = rules["games_played"]
            seed_rule = rules["seed"]
            if not isinstance(games_rule, dict) or not isinstance(seed_rule, dict):
                raise RunnerInfraError("Unsupported starter evidence schema")
            seed_spec = direction["hypothesis_schema"]["properties"].get("seed", {})
            if not isinstance(seed_spec, dict):
                raise RunnerInfraError("Unsupported starter seed schema")
            criteria = direction["acceptance_criteria"]
            if "min_win_rate" in criteria:
                threshold = criteria["min_win_rate"]
                if type(threshold) not in (int, float) or not 0 <= threshold <= 1:
                    raise RunnerInfraError("Invalid Direction min_win_rate")
        except (ApiClientError, KeyError, TypeError) as exc:
            raise RunnerInfraError("Cannot load starter Direction contract") from exc

        payload = work_item.node["payload"]
        expected_seed = payload.get(
            "seed", seed_rule.get("const", seed_spec.get("default"))
        )
        source = _source(self.client, work_item)
        runner = StarterEvidenceRunner(
            self.client, StarterEvidenceConfig(worker_id=self.config.worker_id)
        )
        for att in attestations:
            recomputed = None
            evidence = att["evidence_payload"]
            claimed = evidence["win_rate"]
            if evidence["status"] == "CANDIDATE_FAILED":
                return decision("CANDIDATE_FAILED")
            seed = evidence.get("seed")
            games = evidence.get("games_played")
            if (
                evidence["status"] != "COMPLETED"
                or not _matches_integer(games, games_rule)
                or not _matches_integer(seed, seed_rule)
                or (expected_seed is not None and seed != expected_seed)
            ):
                return decision("PROTOCOL_VIOLATION")
            digest = evidence["transcript_sha256"]
            if not any(
                ref["slot"] == STARTER_OUTPUT_SLOT and ref["sha256"] == digest
                for ref in att["output_artifacts"]
            ):
                return decision("TAMPERED_EVIDENCE")
            try:
                transcript = self.client.download_artifact(digest)
                result = runner.evaluate_bot(
                    source,
                    entry_symbol=payload["entry_symbol"],
                    seed=seed,
                    games_per_match=games,
                    cancel_event=cancel_event,
                )
            except (CandidateExecutionFailure, ArtifactIntegrityError, ValueError):
                return decision("TAMPERED_EVIDENCE")
            recomputed = result.win_rate
            if (
                abs(claimed - recomputed) > self.config.win_rate_tolerance
                or transcript != result.transcript_bytes
                or digest != result.transcript_sha256
                or evidence["avg_plies"] != result.avg_plies
            ):
                return decision("TAMPERED_EVIDENCE")
            if threshold is not None and recomputed < threshold:
                return decision("BELOW_MIN_WIN_RATE")
        return decision(None)

    def handle_work_item(
        self,
        work_item: WorkItem,
        cancel_event: threading.Event,
    ) -> SubmissionPayload:
        """Execute `verify(...)` and wrap result as `AcceptanceReviewSubmission`."""
        result = self.verify(work_item, cancel_event)
        if result.reason_code == "SELF_ATTESTATION_FORBIDDEN":
            raise RunnerInfraError("SELF_ATTESTATION_FORBIDDEN")
        return SubmissionPayload(
            {
                "verdict": result.verdict,
                "reason_code": result.reason_code,
                "review_receipt": dict(result.review_receipt),
            }
        )

    def run_once(self) -> WorkerTickResult:
        """Claim and process a single `ACCEPTANCE_REVIEW` work item."""
        return self.build_worker().run_once()
