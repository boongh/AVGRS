"""§11.1–2 Direction API contract."""

import pytest

from ._swarm import reputation_config


@pytest.mark.parametrize(
    ("options", "mode", "self_evidence"),
    [
        ({}, "NONE", True),
        ({"role_separation_mode": "NONE"}, "NONE", True),
        ({"role_separation_mode": "DOER_CHECKER"}, "DOER_CHECKER", False),
        ({"role_separation_mode": "STRICT_NODE"}, "STRICT_NODE", False),
    ],
)
def test_role_defaults(swarm, options, mode, self_evidence):
    s = swarm()
    s.direction(**options)
    data = s.get("/directions/lab")
    assert data.get("role_separation_mode") == mode
    assert data["proposer_can_evidence"] is self_evidence
    assert data["required_acceptance_count"] == 1
    assert data["rejected_unseal_delay_sec"] == 0
    assert data["credit_settlement_mode"] == "ON_TERMINAL"
    assert "strict_role_separation" not in data


@pytest.mark.parametrize(
    "options",
    [
        {"strict_role_separation": True},
        {"strict_role_separation": False},
        {"role_separation_mode": "STRICT"},
        {"role_separation_mode": 1},
        {"required_acceptance_count": 0},
        {"required_acceptance_count": 3},
        {"required_acceptance_count": 1.5},
        {"credit_settlement_mode": "INSTANT"},
        {"rejected_unseal_delay_sec": -1},
    ],
)
def test_reject_unsupported_policy(swarm, options):
    s = swarm()
    s.direction(status=400, **options)
    # A server that rejects every value of a new field must fail this check.
    field = next(iter(options))
    valid = {
        "role_separation_mode": "DOER_CHECKER",
        "credit_settlement_mode": "TIMER_WITH_CLAWBACK",
        "required_acceptance_count": 2,
        "rejected_unseal_delay_sec": 5,
    }
    if field == "strict_role_separation":
        field = "role_separation_mode"
    s.direction(**{field: valid[field]})
    assert s.get("/directions/lab")[field] == valid[field]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("role_separation_mode", "STRICT_NODE"),
        ("proposer_can_evidence", False),
        ("required_acceptance_count", 2),
        ("credit_settlement_mode", "TIMER_WITH_CLAWBACK"),
        ("rejected_unseal_delay_sec", 5),
        ("blind_redacted_pointers", ["/claim"]),
    ],
)
def test_policy_is_creation_only(swarm, field, value):
    s = swarm()
    s.direction()
    error = s.request(
        "PATCH", "/directions/lab/config", "admin", {field: value}, status=400
    )
    assert error["error"]["code"] == "IMMUTABLE_FIELD"
    s.direction("explicit", **{field: value})
    assert s.get("/directions/explicit")[field] == value


def test_evidence_gain_follows_custom_base():
    cfg = reputation_config(base_rep_gain=7)
    assert getattr(cfg, "evidence_rep_gain", None) == 7


def test_bounty_fraction_strictly_below_one():
    with pytest.raises(ValueError):
        reputation_config(bounty_fraction=1.0)
