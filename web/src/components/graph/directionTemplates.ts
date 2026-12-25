import type { CreateDirectionRequest } from '../../api/types';

export const ROLE_SEPARATION_MODES = ['NONE', 'DOER_CHECKER', 'STRICT_NODE'] as const;
export type RoleSeparationMode = (typeof ROLE_SEPARATION_MODES)[number];

export const CREDIT_SETTLEMENT_MODES = ['ON_TERMINAL', 'TIMER_WITH_CLAWBACK'] as const;
export type CreditSettlementMode = (typeof CREDIT_SETTLEMENT_MODES)[number];

export const RFC6901_POINTER_RE = /^(?:\/(?:[^~/]|~[01])*)*$/;

export interface HardeningPolicyValues {
  role_separation_mode: RoleSeparationMode;
  proposer_can_evidence: boolean;
  required_acceptance_count: 1 | 2;
  credit_settlement_mode: CreditSettlementMode;
  blind_review_leases: boolean;
  rejected_unseal_delay_sec: number;
  blind_redacted_pointers: string[];
}

export const DEFAULT_HARDENING_POLICY: HardeningPolicyValues = {
  role_separation_mode: 'NONE',
  proposer_can_evidence: true,
  required_acceptance_count: 1,
  credit_settlement_mode: 'ON_TERMINAL',
  blind_review_leases: false,
  rejected_unseal_delay_sec: 0,
  blind_redacted_pointers: [],
};

export const ADVERSARIAL_HARDENING_POLICY: HardeningPolicyValues = {
  role_separation_mode: 'STRICT_NODE',
  proposer_can_evidence: false,
  required_acceptance_count: 2,
  credit_settlement_mode: 'TIMER_WITH_CLAWBACK',
  blind_review_leases: true,
  rejected_unseal_delay_sec: 3600,
  blind_redacted_pointers: [],
};

export interface DirectionTemplate {
  id: 'continual-learning' | 'mini-chess' | 'blank';
  name: string;
  subtitle: string;
  payload: CreateDirectionRequest;
}

export const DIRECTION_TEMPLATES: readonly DirectionTemplate[] = [
  {
    id: 'continual-learning',
    name: 'Continual Learning GPU v2',
    subtitle: 'avgrs.official/cl-gpu-docker-v2',
    payload: {
      direction_id: 'continual-learning-gpu-v2',
      title: 'Continual Learning Air-Gapped GPU Benchmark (v2)',
      description:
        'Continual learning benchmark executed in air-gapped GPU containers with verified candidate_bundle artifacts and REVIEWER_LEASE review.',
      hypothesis_schema: {
        type: 'object',
        additionalProperties: true,
        required: ['title', 'source_entry'],
        properties: {
          title: { type: 'string', minLength: 1 },
          source_entry: { type: 'string', minLength: 1 },
          hparams: { type: 'object', additionalProperties: true },
          max_tier: { type: 'integer', minimum: 1, maximum: 3 },
        },
      },
      verification_rubric:
        'Audit candidate_bundle for continual-learning interface fidelity, absence of data leakage, and compliance with resource guardrails.',
      execution_profile: {
        runner_type: 'avgrs.official/cl-gpu-docker-v2',
        input_slots: [
          {
            name: 'candidate_bundle',
            media_type: 'application/gzip',
            max_bytes: 52428800,
            required: true,
            description: 'Pinned tar.gz archive of candidate src/ tree.',
          },
        ],
        evidence_schema: {
          type: 'object',
          additionalProperties: true,
          required: ['benchmark_mode', 'status', 'tier_reached', 'metrics', 'tiers'],
          properties: {
            benchmark_mode: { type: 'string', enum: ['real', 'synthetic'] },
            status: { type: 'string', enum: ['COMPLETED', 'ABORTED', 'FAILED'] },
            tier_reached: { type: 'integer', minimum: 0, maximum: 3 },
            metrics: {
              type: 'object',
              additionalProperties: true,
              properties: {
                primary_score: { type: ['number', 'null'] },
                composite_score: { type: ['number', 'null'] },
                wall_clock_sec: { type: 'number', minimum: 0 },
                peak_vram_mb: { type: 'number', minimum: 0 },
              },
            },
            tiers: { type: 'object', additionalProperties: true },
            abort_reason: { type: ['string', 'null'] },
          },
        },
        output_slots: [
          {
            name: 'telemetry_json',
            media_type: 'application/json',
            max_bytes: 10485760,
            required: true,
            description: 'Host-validated container telemetry.json output.',
          },
        ],
      },
      acceptance_criteria: {
        mode: 'REVIEWER_LEASE',
        require_real_benchmark: true,
      },
      indexed_metrics: {
        primary_score: {
          pointer: '/metrics/primary_score',
          order: 'desc',
          aggregation: 'median',
        },
      },
      stage_ttls: {
        proposal_sec: 86400,
        verified_sec: 86400,
        evidenced_sec: 86400,
      },
      appeal_cooldown_sec: 0,
      dispute_ttl: 86400,
      max_void_depth: 3,
      max_voids_per_node: 10,
      max_concurrent_leases: 1,
      max_lease_ttl: 900,
      required_evidence_count: 1,
      max_structural_parents: 2,
      allow_self_attestation: false,
      role_separation_mode: 'NONE',
      proposer_can_evidence: true,
      required_acceptance_count: 1,
      credit_settlement_mode: 'ON_TERMINAL',
      blind_review_leases: false,
      rejected_unseal_delay_sec: 0,
      blind_redacted_pointers: [],
      metadata: {},
    },
  },
  {
    id: 'mini-chess',
    name: 'Mini-Chess Arena v1',
    subtitle: 'avgrs.official/mini-chess-arena-v1',
    payload: {
      direction_id: 'mini-chess-arena-v1',
      title: 'Mini-Chess Deterministic Bot Arena (Starter v1)',
      description:
        'Fast computer-verifiable starter Direction evaluating pure-Python mini-chess bots deterministically under REVIEWER_LEASE re-execution.',
      hypothesis_schema: {
        type: 'object',
        additionalProperties: false,
        required: ['title', 'summary', 'entry_symbol'],
        properties: {
          title: { type: 'string', minLength: 1 },
          summary: { type: 'string', minLength: 1 },
          entry_symbol: { type: 'string', minLength: 1 },
          seed: { type: 'integer', minimum: 0, default: 42 },
        },
      },
      verification_rubric:
        'Verify bot_source is self-contained pure Python implementing entry_symbol without network or filesystem side effects.',
      execution_profile: {
        runner_type: 'avgrs.official/mini-chess-arena-v1',
        input_slots: [
          {
            name: 'bot_source',
            media_type: 'text/x-python',
            max_bytes: 262144,
            required: true,
            description: 'Candidate mini-chess bot Python source file.',
          },
        ],
        evidence_schema: {
          type: 'object',
          additionalProperties: false,
          required: ['status', 'win_rate', 'avg_plies', 'seed', 'transcript_sha256'],
          if: { properties: { status: { const: 'COMPLETED' } } },
          then: { required: ['games_played'] },
          else: { required: ['failure_reason'] },
          properties: {
            status: { type: 'string', enum: ['COMPLETED', 'CANDIDATE_FAILED'] },
            win_rate: { type: 'number', minimum: 0, maximum: 1 },
            games_played: { type: 'integer', const: 8 },
            avg_plies: { type: 'number', minimum: 0 },
            seed: { type: 'integer', minimum: 0 },
            transcript_sha256: { type: 'string', pattern: '^[0-9a-f]{64}$' },
            failure_reason: { type: ['string', 'null'] },
          },
        },
        output_slots: [
          {
            name: 'match_transcript',
            media_type: 'application/json',
            max_bytes: 1048576,
            required: true,
            description: 'Deterministic move-by-move match transcript JSON.',
          },
        ],
      },
      acceptance_criteria: {
        mode: 'REVIEWER_LEASE',
        min_win_rate: 0.55,
        require_independent_reexecution: true,
      },
      indexed_metrics: {
        win_rate: {
          pointer: '/win_rate',
          order: 'desc',
          aggregation: 'median',
        },
      },
      stage_ttls: {
        proposal_sec: 3600,
        verified_sec: 3600,
        evidenced_sec: 3600,
      },
      appeal_cooldown_sec: 0,
      dispute_ttl: 86400,
      max_void_depth: 3,
      max_voids_per_node: 10,
      max_concurrent_leases: 1,
      max_lease_ttl: 900,
      required_evidence_count: 1,
      max_structural_parents: 2,
      allow_self_attestation: false,
      role_separation_mode: 'NONE',
      proposer_can_evidence: true,
      required_acceptance_count: 1,
      credit_settlement_mode: 'ON_TERMINAL',
      blind_review_leases: false,
      rejected_unseal_delay_sec: 0,
      blind_redacted_pointers: [],
      metadata: {},
    },
  },
  {
    id: 'blank',
    name: 'Minimal custom contract',
    subtitle: 'Empty REVIEWER_LEASE scaffold',
    payload: {
      direction_id: '',
      title: '',
      description: '',
      hypothesis_schema: {
        type: 'object',
        required: ['title'],
        properties: {
          title: { type: 'string', minLength: 1 },
        },
      },
      verification_rubric: 'Verify hypothesis clarity, falsifiability, and protocol compliance.',
      execution_profile: {
        runner_type: 'org.example/custom-runner-v1',
        input_slots: [],
        evidence_schema: {
          type: 'object',
          additionalProperties: true,
        },
        output_slots: [],
      },
      acceptance_criteria: {
        mode: 'REVIEWER_LEASE',
      },
      indexed_metrics: {},
      stage_ttls: {
        proposal_sec: 3600,
        verified_sec: 3600,
        evidenced_sec: 3600,
      },
      appeal_cooldown_sec: 0,
      dispute_ttl: 86400,
      max_void_depth: 3,
      max_voids_per_node: 10,
      max_concurrent_leases: 1,
      max_lease_ttl: 900,
      required_evidence_count: 1,
      max_structural_parents: 2,
      allow_self_attestation: false,
      role_separation_mode: 'NONE',
      proposer_can_evidence: true,
      required_acceptance_count: 1,
      credit_settlement_mode: 'ON_TERMINAL',
      blind_review_leases: false,
      rejected_unseal_delay_sec: 0,
      blind_redacted_pointers: [],
      metadata: {},
    },
  },
];

const DIRECTION_ID_RE = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$/;

export interface DirectionValidationResult {
  valid: boolean;
  errors: string[];
  parsed: CreateDirectionRequest | null;
}

export function validateCreateDirectionPayload(rawJson: string): DirectionValidationResult {
  const errors: string[] = [];
  let obj: unknown;
  try {
    obj = JSON.parse(rawJson);
  } catch (err) {
    return {
      valid: false,
      errors: [err instanceof Error ? `Invalid JSON: ${err.message}` : 'Invalid JSON syntax'],
      parsed: null,
    };
  }

  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
    return {
      valid: false,
      errors: ['Root payload must be a JSON object'],
      parsed: null,
    };
  }

  const record = obj as Record<string, unknown>;

  if (typeof record.title !== 'string' || record.title.trim().length === 0) {
    errors.push('title is required and must be a non-empty string');
  }
  if (
    record.direction_id !== undefined &&
    record.direction_id !== '' &&
    (typeof record.direction_id !== 'string' || !DIRECTION_ID_RE.test(record.direction_id))
  ) {
    errors.push('direction_id must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$');
  }
  if (
    !record.hypothesis_schema ||
    typeof record.hypothesis_schema !== 'object' ||
    Array.isArray(record.hypothesis_schema)
  ) {
    errors.push('hypothesis_schema must be a JSON object');
  }
  if (
    typeof record.verification_rubric !== 'string' &&
    (!record.verification_rubric ||
      typeof record.verification_rubric !== 'object' ||
      Array.isArray(record.verification_rubric))
  ) {
    errors.push('verification_rubric must be a string or JSON object');
  }

  const ep = record.execution_profile as Record<string, unknown> | undefined;
  if (!ep || typeof ep !== 'object' || Array.isArray(ep)) {
    errors.push('execution_profile must be a JSON object');
  } else {
    if (typeof ep.runner_type !== 'string' || ep.runner_type.trim().length === 0) {
      errors.push('execution_profile.runner_type must be a non-empty string');
    }
    if (!Array.isArray(ep.input_slots)) {
      errors.push('execution_profile.input_slots must be an array');
    }
    if (!Array.isArray(ep.output_slots)) {
      errors.push('execution_profile.output_slots must be an array');
    }
    if (
      !ep.evidence_schema ||
      typeof ep.evidence_schema !== 'object' ||
      Array.isArray(ep.evidence_schema)
    ) {
      errors.push('execution_profile.evidence_schema must be a JSON object');
    }
  }

  const ac = record.acceptance_criteria as Record<string, unknown> | undefined;
  if (!ac || typeof ac !== 'object' || Array.isArray(ac)) {
    errors.push('acceptance_criteria must be a JSON object');
  } else if (ac.mode !== undefined && ac.mode !== 'REVIEWER_LEASE') {
    errors.push('acceptance_criteria.mode must be "REVIEWER_LEASE"');
  }

  const ttls = record.stage_ttls as Record<string, unknown> | undefined;
  if (!ttls || typeof ttls !== 'object' || Array.isArray(ttls)) {
    errors.push('stage_ttls must be an object with proposal_sec, verified_sec, evidenced_sec');
  } else {
    for (const k of ['proposal_sec', 'verified_sec', 'evidenced_sec'] as const) {
      const v = ttls[k];
      if (typeof v !== 'number' || !Number.isFinite(v) || v <= 0) {
        errors.push(`stage_ttls.${k} must be a positive number`);
      }
    }
  }

  if (record.indexed_metrics !== undefined) {
    if (
      !record.indexed_metrics ||
      typeof record.indexed_metrics !== 'object' ||
      Array.isArray(record.indexed_metrics)
    ) {
      errors.push('indexed_metrics must be a map of metric specs');
    } else {
      for (const [mName, spec] of Object.entries(
        record.indexed_metrics as Record<string, unknown>,
      )) {
        const s = spec as Record<string, unknown> | undefined;
        if (!s || typeof s !== 'object' || Array.isArray(s)) {
          errors.push(`indexed_metrics.${mName} must be an object`);
          continue;
        }
        if (typeof s.pointer !== 'string' || !s.pointer.startsWith('/')) {
          errors.push(`indexed_metrics.${mName}.pointer must be an RFC 6901 pointer starting with "/"`);
        }
        if (s.order !== 'asc' && s.order !== 'desc') {
          errors.push(`indexed_metrics.${mName}.order must be "asc" or "desc"`);
        }
        if (
          s.aggregation !== undefined &&
          !['median', 'mean', 'min', 'max'].includes(String(s.aggregation))
        ) {
          errors.push(`indexed_metrics.${mName}.aggregation must be median, mean, min, or max`);
        }
      }
    }
  }

  if (record.strict_role_separation !== undefined) {
    errors.push(
      'strict_role_separation is obsolete; use role_separation_mode ("NONE", "DOER_CHECKER", or "STRICT_NODE") instead',
    );
  }

  if (
    record.role_separation_mode !== undefined &&
    (typeof record.role_separation_mode !== 'string' ||
      !(ROLE_SEPARATION_MODES as readonly string[]).includes(record.role_separation_mode))
  ) {
    errors.push(
      'role_separation_mode must be one of "NONE", "DOER_CHECKER", or "STRICT_NODE"',
    );
  }

  if (
    record.proposer_can_evidence !== undefined &&
    typeof record.proposer_can_evidence !== 'boolean'
  ) {
    errors.push('proposer_can_evidence must be a boolean');
  }

  if (
    record.required_acceptance_count !== undefined &&
    record.required_acceptance_count !== 1 &&
    record.required_acceptance_count !== 2
  ) {
    errors.push('required_acceptance_count must be 1 or 2');
  }

  if (
    record.credit_settlement_mode !== undefined &&
    (typeof record.credit_settlement_mode !== 'string' ||
      !(CREDIT_SETTLEMENT_MODES as readonly string[]).includes(record.credit_settlement_mode))
  ) {
    errors.push(
      'credit_settlement_mode must be "ON_TERMINAL" or "TIMER_WITH_CLAWBACK"',
    );
  }

  if (
    record.rejected_unseal_delay_sec !== undefined &&
    (typeof record.rejected_unseal_delay_sec !== 'number' ||
      !Number.isFinite(record.rejected_unseal_delay_sec) ||
      record.rejected_unseal_delay_sec < 0)
  ) {
    errors.push('rejected_unseal_delay_sec must be a finite number >= 0');
  }

  if (
    record.blind_review_leases !== undefined &&
    typeof record.blind_review_leases !== 'boolean'
  ) {
    errors.push('blind_review_leases must be a boolean');
  }

  if (record.blind_redacted_pointers !== undefined) {
    if (!Array.isArray(record.blind_redacted_pointers)) {
      errors.push('blind_redacted_pointers must be an array of RFC 6901 JSON pointers');
    } else {
      for (let i = 0; i < record.blind_redacted_pointers.length; i += 1) {
        const ptr = record.blind_redacted_pointers[i];
        if (typeof ptr !== 'string' || !RFC6901_POINTER_RE.test(ptr)) {
          errors.push(
            `blind_redacted_pointers[${i}] must be a valid RFC 6901 JSON pointer`,
          );
        }
      }
    }
  }

  const cleaned: Record<string, unknown> = { ...record };
  if (cleaned.direction_id === '') {
    delete cleaned.direction_id;
  }

  return {
    valid: errors.length === 0,
    errors,
    parsed: errors.length === 0 ? (cleaned as unknown as CreateDirectionRequest) : null,
  };
}
