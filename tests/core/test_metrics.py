"""LOCKED M1-T: RFC 6901 JSON Pointer and indexed_metrics extraction unit tests."""

from __future__ import annotations

import math

import pytest

from avgrs.core import (
    CoreError,
    CoreErrorCode,
    IndexedMetricSpec,
    MetricOrder,
    extract_indexed_metrics,
    parse_json_pointer,
    resolve_json_pointer,
)


class TestParseJsonPointer:
    @pytest.mark.parametrize(
        ("pointer", "expected"),
        [
            ("", ()),
            ("/", ("",)),
            ("/metrics/primary_score", ("metrics", "primary_score")),
            ("/a~1b/c~0d", ("a/b", "c~d")),
            # Classic RFC 6901 ordering trap: ~01 must unescape to "~1", NOT "/"
            ("/~01", ("~1",)),
            ("/~10", ("/0",)),
            ("/0/1/2", ("0", "1", "2")),
        ],
    )
    def test_valid_pointers(self, pointer, expected):
        assert parse_json_pointer(pointer) == expected

    @pytest.mark.parametrize(
        "bad_pointer",
        [
            "metrics/score",  # missing leading slash
            "/bad~2escape",  # invalid tilde escape
            "/trailing~",  # dangling tilde
            "/~",
        ],
    )
    def test_malformed_pointers_rejected(self, bad_pointer):
        with pytest.raises(CoreError) as exc_info:
            parse_json_pointer(bad_pointer)
        assert exc_info.value.code is CoreErrorCode.INVALID_POINTER


class TestResolveJsonPointer:
    def test_nested_objects_and_arrays(self):
        doc = {
            "metrics": {"primary_score": 0.874, "tiers": [0.9, 0.8, 0.75]},
            "a/b": {"c~d": 42},
        }
        assert resolve_json_pointer(doc, "") == (True, doc)
        assert resolve_json_pointer(doc, "/metrics/primary_score") == (True, 0.874)
        assert resolve_json_pointer(doc, "/metrics/tiers/0") == (True, 0.9)
        assert resolve_json_pointer(doc, "/metrics/tiers/2") == (True, 0.75)
        assert resolve_json_pointer(doc, "/a~1b/c~0d") == (True, 42)

        # Missing keys & invalid array indices return (False, None)
        assert resolve_json_pointer(doc, "/metrics/missing") == (False, None)
        assert resolve_json_pointer(doc, "/metrics/tiers/3") == (False, None)
        assert resolve_json_pointer(doc, "/metrics/tiers/01") == (False, None)
        assert resolve_json_pointer(doc, "/metrics/tiers/-1") == (False, None)
        assert resolve_json_pointer(doc, "/metrics/tiers/-") == (False, None)
        assert resolve_json_pointer(doc, "/metrics/primary_score/sub") == (False, None)


class TestExtractIndexedMetrics:
    def test_ml_verilog_and_lean4_examples(self):
        # Continual Learning ML
        ml_payload = {
            "status": "ok",
            "metrics": {"primary_score": 0.874, "wall_clock_sec": 42},
        }
        ml_specs = [
            IndexedMetricSpec(
                "primary_score", "/metrics/primary_score", MetricOrder.DESC
            ),
            IndexedMetricSpec(
                "wall_clock_sec", "/metrics/wall_clock_sec", MetricOrder.ASC
            ),
            IndexedMetricSpec("optional_tier3", "/metrics/tier3_acc", MetricOrder.DESC),
        ]
        extracted = extract_indexed_metrics(ml_payload, ml_specs)
        assert extracted == {"primary_score": 0.874, "wall_clock_sec": 42.0}
        assert isinstance(extracted["wall_clock_sec"], float)

        # Verilog
        rtl_payload = {"synthesis": {"fmax_mhz": 312.5}, "area": {"luts": 1400}}
        rtl_specs = [
            IndexedMetricSpec("fmax_mhz", "/synthesis/fmax_mhz", MetricOrder.DESC),
            IndexedMetricSpec("lut_count", "/area/luts", MetricOrder.ASC),
        ]
        assert extract_indexed_metrics(rtl_payload, rtl_specs) == {
            "fmax_mhz": 312.5,
            "lut_count": 1400.0,
        }

        # Lean 4 (empty specs)
        assert extract_indexed_metrics({"proved": True}, []) == {}

    def test_null_metric_value_omitted(self):
        payload = {"metrics": {"score": None}}
        specs = [IndexedMetricSpec("score", "/metrics/score", MetricOrder.DESC)]
        assert extract_indexed_metrics(payload, specs) == {}

    @pytest.mark.parametrize(
        "bad_val",
        [True, False, "0.87", [1.0], {"a": 1}, math.nan, math.inf, -math.inf],
    )
    def test_non_numeric_bool_or_non_finite_metric_rejected(self, bad_val):
        payload = {"metrics": {"score": bad_val}}
        specs = [IndexedMetricSpec("score", "/metrics/score", MetricOrder.DESC)]
        with pytest.raises(CoreError) as exc_info:
            extract_indexed_metrics(payload, specs)
        assert exc_info.value.code is CoreErrorCode.INVALID_POINTER

    def test_duplicate_or_blank_spec_names_rejected(self):
        payload = {"a": 1.0, "b": 2.0}
        for specs in (
            [
                IndexedMetricSpec("score", "/a", MetricOrder.DESC),
                IndexedMetricSpec("score", "/b", MetricOrder.ASC),
            ],
            [IndexedMetricSpec("   ", "/a", MetricOrder.DESC)],
            [IndexedMetricSpec("bad", "no_leading_slash", MetricOrder.DESC)],
        ):
            with pytest.raises(CoreError) as exc_info:
                extract_indexed_metrics(payload, specs)
            assert exc_info.value.code is CoreErrorCode.INVALID_POINTER
