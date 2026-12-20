"""LOCKED M1-T: Exhaustive ExternalRef canonicalization tests."""

from __future__ import annotations

import pytest

from avgrs.core import CoreError, CoreErrorCode, canonicalize_external_ref


class TestArxivCanonicalization:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("arXiv:1612.00796", "arxiv:1612.00796"),
            ("  arxiv: 1612.00796v2  ", "arxiv:1612.00796v2"),
            ("https://arxiv.org/abs/1612.00796", "arxiv:1612.00796"),
            ("https://arxiv.org/abs/1612.00796v2/", "arxiv:1612.00796v2"),
            ("http://arxiv.org/pdf/1612.00796.pdf", "arxiv:1612.00796"),
            ("https://arxiv.org/pdf/1612.00796v3.pdf?download=1", "arxiv:1612.00796v3"),
            ("https://arxiv.org/html/1612.00796v1", "arxiv:1612.00796v1"),
            ("https://arxiv.org/e-print/1612.00796", "arxiv:1612.00796"),
            ("https://ar5iv.labs.arxiv.org/html/1612.00796", "arxiv:1612.00796"),
            ("arxiv:hep-th/9901001v1", "arxiv:hep-th/9901001v1"),
            ("https://arxiv.org/abs/HEP-TH/9901001", "arxiv:hep-th/9901001"),
        ],
    )
    def test_arxiv_variants(self, raw, expected):
        assert canonicalize_external_ref(raw) == expected


class TestDoiCanonicalization:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("doi:10.1038/s41586-021-03819-2", "doi:10.1038/s41586-021-03819-2"),
            ("DOI: 10.1038/S41586-021-03819-2", "doi:10.1038/s41586-021-03819-2"),
            (
                "https://doi.org/10.1038/s41586-021-03819-2",
                "doi:10.1038/s41586-021-03819-2",
            ),
            (
                "http://dx.doi.org/10.1038/S41586-021-03819-2.",
                "doi:10.1038/s41586-021-03819-2",
            ),
            (
                "https://doi.org/10.1145/3292500.3330701?utm_source=x#top",
                "doi:10.1145/3292500.3330701",
            ),
        ],
    )
    def test_doi_variants(self, raw, expected):
        assert canonicalize_external_ref(raw) == expected

    def test_doi_preserves_balanced_parens_and_normalizes_trailing_slash(self):
        """M9: Legitimate balanced `)` in DOIs is preserved; trailing `/` normalized."""
        sici = "doi:10.1002/(SICI)1097-4571(1999)50:1<1::AID-ASI1>3.0.CO;2-N"
        assert (
            canonicalize_external_ref(sici)
            == "doi:10.1002/(sici)1097-4571(1999)50:1<1::aid-asi1>3.0.co;2-n"
        )
        # Balanced trailing `)` must NOT be stripped and collapse distinct DOIs.
        with_paren = canonicalize_external_ref("doi:10.1000/foo(1)")
        without_paren = canonicalize_external_ref("doi:10.1000/foo(1")
        assert with_paren == "doi:10.1000/foo(1)"
        assert with_paren != without_paren

        # Resolver URL with trailing slash matches direct DOI identically.
        assert canonicalize_external_ref(
            "https://doi.org/10.1000/abc/"
        ) == canonicalize_external_ref("doi:10.1000/abc")
        assert canonicalize_external_ref("doi:10.1000/abc/") == "doi:10.1000/abc"

        # Unbalanced prose punctuation trailing `)` is still safely stripped.
        assert (
            canonicalize_external_ref("doi:10.1038/s41586-021-03819-2).")
            == "doi:10.1038/s41586-021-03819-2"
        )


class TestHttpUrlCanonicalization:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("HTTPS://Example.COM:443/", "https://example.com"),
            ("http://Example.COM:80/paper/", "http://example.com/paper"),
            ("https://example.com:8443/paper/", "https://example.com:8443/paper"),
            (
                "https://example.com/p?b=2&utm_source=twitter&a=1&utm_campaign=launch#sec2",
                "https://example.com/p?a=1&b=2",
            ),
            ("https://github.com/org/repo/#readme", "https://github.com/org/repo"),
        ],
    )
    def test_url_normalization(self, raw, expected):
        assert canonicalize_external_ref(raw) == expected


class TestInvalidExternalRefs:
    @pytest.mark.parametrize(
        "bad_ref",
        [
            "",
            "   ",
            "just some prose words",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "data:text/plain;base64,SGVsbG8=",
            "ftp://example.com/file",
            "https://",
            "http:///missing-host",
        ],
    )
    def test_invalid_refs_rejected(self, bad_ref):
        with pytest.raises(CoreError) as exc_info:
            canonicalize_external_ref(bad_ref)
        assert exc_info.value.code is CoreErrorCode.INVALID_EXTERNAL_REF
