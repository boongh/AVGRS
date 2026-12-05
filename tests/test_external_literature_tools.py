"""Offline verification suite for AVGRS external literature search and HTML fetch tools."""

from __future__ import annotations

import asyncio
import gc
import hashlib
import importlib
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager, closing, redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
AVGRS_WS = REPO_ROOT / "avgrs_workspace"
if str(AVGRS_WS) not in sys.path:
    sys.path.insert(0, str(AVGRS_WS))

from tools import _common, agent_loop, codex_app_server, codex_workflow, db_cli, external_search, html_fetch, pre_tool_guard  # noqa: E402

HAS_REAL_HTTPX = importlib.util.find_spec("httpx") is not None


def _make_fake_httpx() -> ModuleType:
    """Provide a minimal stdlib-only httpx substitute when httpx is not installed."""
    mod = ModuleType("httpx")

    class InvalidURL(Exception):
        pass

    class RequestError(Exception):
        pass

    class URL:
        def __init__(self, raw: str) -> None:
            if not isinstance(raw, str) or any(ch.isspace() for ch in raw):
                raise InvalidURL("Invalid URL")
            parts = urlsplit(raw)
            try:
                _ = parts.port
            except ValueError as exc:
                raise InvalidURL("Invalid port") from exc
            self._raw = raw
            self.scheme = parts.scheme.lower()
            self.host = (parts.hostname or "").lower()
            if parts.username is not None or parts.password is not None:
                user = parts.username or ""
                pw = f":{parts.password}" if parts.password is not None else ""
                self.userinfo = f"{user}{pw}".encode("utf-8")
            else:
                self.userinfo = b""
            self.query = parts.query.encode("utf-8")
            self.fragment = parts.fragment

        def __str__(self) -> str:
            return self._raw

    class Response:
        def __init__(
            self,
            status_code: int,
            *,
            json: object = None,
            text: str = "",
            headers: dict[str, str] | None = None,
        ) -> None:
            self.status_code = status_code
            self.headers = headers or {}
            if json is not None:
                import json as json_mod

                self._body = json_mod.dumps(json).encode("utf-8")
            else:
                self._body = text.encode("utf-8")

        async def aiter_bytes(self):
            if self._body:
                yield self._body

    class Request:
        def __init__(self, method: str, url: str, *, json: object = None, headers: dict[str, str] | None = None) -> None:
            import json as json_mod

            self.method = method
            self.url = URL(url)
            self.headers = headers or {}
            self.content = json_mod.dumps(json).encode("utf-8") if json is not None else b""

    class MockTransport:
        def __init__(self, handler) -> None:
            self.handler = handler

    class _StreamContext:
        def __init__(self, transport, request) -> None:
            self._transport = transport
            self._request = request

        async def __aenter__(self):
            result = self._transport.handler(self._request)
            if asyncio.iscoroutine(result):
                return await result
            return result

        async def __aexit__(self, *_):
            return False

    class AsyncClient:
        def __init__(self, *, transport=None, headers=None, timeout=None, follow_redirects=False, trust_env=False) -> None:
            del timeout, follow_redirects, trust_env
            self.transport = transport
            self.headers = headers or {}

        def stream(self, method: str, url: str, *, json: object = None):
            req = Request(method, url, json=json, headers=self.headers)
            return _StreamContext(self.transport, req)

        async def aclose(self) -> None:
            return None

    mod.InvalidURL = InvalidURL
    mod.RequestError = RequestError
    mod.URL = URL
    mod.Response = Response
    mod.Request = Request
    mod.MockTransport = MockTransport
    mod.AsyncClient = AsyncClient
    return mod


def _make_temp_workspace(tmp_dir: str) -> Path:
    ws = Path(tmp_dir).resolve() / "avgrs_workspace"
    (ws / "tools").mkdir(parents=True, exist_ok=True)
    shutil.copy2(AVGRS_WS / "tools" / "config.yaml", ws / "tools" / "config.yaml")
    for rel in (
        "workspace/src",
        "workspace/tests",
        "worktrees",
        "state/queue/pending",
        "state/queue/done",
        "state/artifacts/experiments",
        "state/artifacts/literature",
        "state/artifacts/html_cache",
        "state/reports",
        ".agents/agents",
    ):
        (ws / rel).mkdir(parents=True, exist_ok=True)
    for md in (AVGRS_WS / ".agents" / "agents").glob("*.md"):
        shutil.copy2(md, ws / ".agents" / "agents" / md.name)
    return ws


class ConfigAndDbHtmlCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(gc.collect)
        self.ws = _make_temp_workspace(self._tmp.name)

    def test_config_resolves_html_cache_dir(self) -> None:
        self.assertEqual(_common.DEFAULT_CONFIG["html_cache_dir"], "state/artifacts/html_cache")
        self.assertIn("html_cache_dir", _common.PATH_KEYS)
        cfg_text = (AVGRS_WS / "tools" / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("html_cache_dir: state/artifacts/html_cache", cfg_text)

        cfg = _common.load_config(self.ws)
        self.assertEqual(cfg["paths"]["html_cache_dir"], self.ws / "state" / "artifacts" / "html_cache")

    def test_normalize_cache_url_rules(self) -> None:
        self.assertEqual(
            db_cli.normalize_cache_url("  HTTPS://Docs.Python.ORG:443/3/library/math.html?x=1&y=2#math.sin  "),
            "https://docs.python.org/3/library/math.html?x=1&y=2",
        )
        self.assertEqual(
            db_cli.normalize_cache_url("HTTP://EXAMPLE.COM:80/docs#top"),
            "http://example.com/docs",
        )
        self.assertEqual(
            db_cli.normalize_cache_url("https://example.com:8443/docs?page=2#sec"),
            "https://example.com:8443/docs?page=2",
        )
        self.assertEqual(db_cli.normalize_cache_url("   "), "")

    def test_html_cache_schema_helpers_and_cli_subcommands(self) -> None:
        init_res = db_cli.init_db(workspace_root=self.ws)
        self.assertTrue(init_res["ok"])
        db_file = self.ws / "state" / "state.db"

        with closing(sqlite3.connect(db_file)) as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(html_cache)").fetchall()]
            self.assertEqual(
                cols,
                [
                    "url",
                    "normalized_url",
                    "final_url",
                    "title",
                    "content_type",
                    "html_path",
                    "text_length",
                    "sha256",
                    "fetched_at",
                ],
            )
            indexes = [r[1] for r in conn.execute("PRAGMA index_list(html_cache)").fetchall()]
            self.assertIn("idx_html_cache_normalized_url", indexes)

        self.assertIsNone(db_cli.get_cached_html("https://example.com/missing", workspace_root=self.ws))

        first = db_cli.put_cached_html(
            "https://Example.COM:443/paper.html#intro",
            "state/artifacts/html_cache/abc.html",
            "deadbeef",
            final_url="https://example.com/paper.html",
            title="Paper Title",
            content_type="text/html; charset=utf-8",
            text_length=420,
            workspace_root=self.ws,
        )
        self.assertEqual(first["normalized_url"], "https://example.com/paper.html")
        self.assertEqual(first["text_length"], 420)

        hit_exact = db_cli.get_cached_html("https://Example.COM:443/paper.html#intro", workspace_root=self.ws)
        self.assertIsNotNone(hit_exact)
        self.assertEqual(hit_exact["title"], "Paper Title")

        hit_norm = db_cli.get_cached_html("https://example.com/paper.html#conclusion", workspace_root=self.ws)
        self.assertIsNotNone(hit_norm)
        self.assertEqual(hit_norm["sha256"], "deadbeef")

        db_cli.put_cached_html(
            "https://example.org/second",
            "state/artifacts/html_cache/def.html",
            "cafebabe",
            title="Second Page",
            text_length=120,
            workspace_root=self.ws,
        )
        rows = db_cli.list_cached_html(limit=10, workspace_root=self.ws)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["url"], "https://example.org/second")
        self.assertEqual(len(db_cli.list_cached_html(limit=1, workspace_root=self.ws)), 1)

        cli_put = subprocess.run(
            [
                sys.executable,
                str(AVGRS_WS / "tools" / "db_cli.py"),
                "--workspace",
                str(self.ws),
                "put-html-cache",
                "--url",
                "https://pytorch.org/docs/stable/nn.html#linear",
                "--html-path",
                "state/artifacts/html_cache/nn.html",
                "--sha256",
                "feedface",
                "--title",
                "torch.nn",
                "--content-type",
                "text/html",
                "--text-length",
                "900",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        put_data = json.loads(cli_put.stdout)
        self.assertEqual(put_data["normalized_url"], "https://pytorch.org/docs/stable/nn.html")

        cli_get = subprocess.run(
            [
                sys.executable,
                str(AVGRS_WS / "tools" / "db_cli.py"),
                "--workspace",
                str(self.ws),
                "get-html-cache",
                "--url",
                "https://pytorch.org/docs/stable/nn.html#conv2d",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        get_data = json.loads(cli_get.stdout)
        self.assertTrue(get_data["hit"])
        self.assertEqual(get_data["entry"]["sha256"], "feedface")

        cli_miss = subprocess.run(
            [
                sys.executable,
                str(AVGRS_WS / "tools" / "db_cli.py"),
                "--workspace",
                str(self.ws),
                "get-html-cache",
                "--url",
                "https://pytorch.org/docs/stable/missing.html",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        miss_data = json.loads(cli_miss.stdout)
        self.assertFalse(miss_data["hit"])
        self.assertIsNone(miss_data["entry"])

        cli_list = subprocess.run(
            [
                sys.executable,
                str(AVGRS_WS / "tools" / "db_cli.py"),
                "--workspace",
                str(self.ws),
                "list-html-cache",
                "--limit",
                "2",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        list_data = json.loads(cli_list.stdout)
        self.assertEqual(len(list_data), 2)
        self.assertEqual(list_data[0]["title"], "torch.nn")


class HtmlFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(gc.collect)
        self.ws = _make_temp_workspace(self._tmp.name)

    def test_strip_html_tags_removes_noise_and_preserves_structure(self) -> None:
        raw = """
        <!doctype html>
        <html>
          <head>
            <title>Continual &amp; Lifelong Learning</title>
            <style>.hidden { display: none; }</style>
            <script>console.log("secret script noise");</script>
          </head>
          <body>
            <noscript>Enable JS</noscript>
            <svg><text>SVG diagram label</text></svg>
            <template><p>Template content</p></template>
            <iframe src="x.html">Frame fallback</iframe>
            <h1>1. Introduction &lt;Method&gt;</h1>
            <p>First   paragraph with   spaces &amp; &#39;entities&#39;.</p>
            <ul>
              <li>Item &quot;Alpha&quot;</li>
              <li>Item Beta</li>
            </ul>
            <div>Line A<br/>Line B</div>
          </body>
        </html>
        """
        title, text = html_fetch.strip_html_tags(raw)
        self.assertEqual(title, "Continual & Lifelong Learning")
        self.assertNotIn("secret script noise", text)
        self.assertNotIn("display: none", text)
        self.assertNotIn("Enable JS", text)
        self.assertNotIn("SVG diagram label", text)
        self.assertNotIn("Template content", text)
        self.assertNotIn("Frame fallback", text)
        self.assertIn("1. Introduction <Method>", text)
        self.assertIn("First paragraph with spaces & 'entities'.", text)
        self.assertIn('Item "Alpha"', text)
        self.assertIn("Item Beta", text)
        self.assertIn("Line A\nLine B", text)
        self.assertEqual(html_fetch.DEFAULT_MAX_CHARS, 50_000)

    def test_strip_html_tags_preserves_resolved_links_and_filters_fragments(self) -> None:
        raw = """
        <html>
          <body>
            <h1>Module<a class="headerlink" href="#module">¶</a></h1>
            <p>See <a href="generated/torch.nn.Linear.html#torch.nn.Linear">Linear</a>,
               <a href="/html/1612.00796">EWC paper</a>,
               <a href="nn.html#same-page">jump</a>,
               <a href="javascript:void(0)">ignore js</a>, and
               <a href="mailto:test@example.org">email</a>.</p>
            <p>Direct: <a href="https://numpy.org/doc/stable/">https://numpy.org/doc/stable/</a></p>
          </body>
        </html>
        """
        _, text = html_fetch.strip_html_tags(raw, base_url="https://pytorch.org/docs/stable/nn.html")
        self.assertIn("[Linear](https://pytorch.org/docs/stable/generated/torch.nn.Linear.html#torch.nn.Linear)", text)
        self.assertIn("[EWC paper](https://pytorch.org/html/1612.00796)", text)
        self.assertNotIn("#module)", text)
        self.assertNotIn("#same-page)", text)
        self.assertNotIn("javascript:", text)
        self.assertNotIn("mailto:", text)
        self.assertIn("Direct: https://numpy.org/doc/stable/", text)
        self.assertNotIn("[https://numpy.org/doc/stable/](https://numpy.org/doc/stable/)", text)

        # Verify links work across both fresh fetch and cached read.
        page_html = (
            b'<html><title>Paper</title><body><p>Ref: '
            b'<a href="https://arxiv.org/html/2401.12345">Followup</a></p></body></html>'
        )
        fresh = html_fetch.fetch_html_url(
            "https://example.org/paper.html",
            workspace_root=self.ws,
            fetcher=lambda u, t: (200, u, "text/html", page_html),
        )
        self.assertIn("[Followup](https://arxiv.org/html/2401.12345)", fresh["text"])
        cached = html_fetch.fetch_html_url(
            "https://example.org/paper.html",
            workspace_root=self.ws,
            fetcher=lambda u, t: (_ for _ in ()).throw(AssertionError("should hit cache")),
        )
        self.assertTrue(cached["cached"])
        self.assertIn("[Followup](https://arxiv.org/html/2401.12345)", cached["text"])

    def test_pdf_url_rejection_and_arxiv_html_suggestion(self) -> None:
        self.assertTrue(html_fetch.is_likely_pdf_url("https://example.org/paper.PDF?dl=1#page=2"))
        self.assertTrue(html_fetch.is_likely_pdf_url("https://arxiv.org/pdf/2401.12345v2"))
        self.assertFalse(html_fetch.is_likely_pdf_url("https://arxiv.org/html/2401.12345v2"))
        self.assertEqual(
            html_fetch.suggest_arxiv_html_url("https://arxiv.org/pdf/2401.12345v1.pdf"),
            "https://arxiv.org/html/2401.12345v1",
        )
        self.assertEqual(
            html_fetch.suggest_arxiv_html_url("https://arxiv.org/abs/2401.12345"),
            "https://arxiv.org/html/2401.12345",
        )

        called = []

        def fail_if_called(url: str, timeout: float):
            called.append(url)
            raise AssertionError("PDF URL must be rejected before any fetch")

        res_arxiv = html_fetch.fetch_html_url(
            "https://arxiv.org/pdf/2401.12345.pdf",
            workspace_root=self.ws,
            fetcher=fail_if_called,
        )
        self.assertFalse(res_arxiv["ok"])
        self.assertEqual(res_arxiv["skipped_reason"], "likely_pdf")
        self.assertEqual(res_arxiv["suggested_html_url"], "https://arxiv.org/html/2401.12345")
        self.assertIn("non-PDF", res_arxiv["error"])

        res_plain = html_fetch.fetch_html_url(
            "https://example.org/doc.pdf",
            workspace_root=self.ws,
            fetcher=fail_if_called,
        )
        self.assertFalse(res_plain["ok"])
        self.assertEqual(res_plain["skipped_reason"], "likely_pdf")
        self.assertNotIn("suggested_html_url", res_plain)
        self.assertEqual(called, [])

    def test_content_type_and_pdf_magic_bytes_rejected(self) -> None:
        cases = [
            ("https://example.org/download", "application/pdf", b"%PDF-1.4\n..."),
            ("https://arxiv.org/abs/2401.12345", "text/html; charset=utf-8", b"%PDF-1.7\nbinary"),
            ("https://example.org/bin", "application/octet-stream", b"\x00\x01\x02\x03"),
        ]
        for url, ctype, raw_bytes in cases:
            with self.subTest(url=url, ctype=ctype):
                res = html_fetch.fetch_html_url(
                    url,
                    workspace_root=self.ws,
                    fetcher=lambda u, t, ct=ctype, body=raw_bytes: (200, u, ct, body),
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["skipped_reason"], "non_html_content")
                self.assertIsNone(db_cli.get_cached_html(url, workspace_root=self.ws))
                if "arxiv.org/abs/" in url:
                    self.assertEqual(res["suggested_html_url"], "https://arxiv.org/html/2401.12345")

    def test_read_through_cache_hit_fragment_match_and_missing_file_recovery(self) -> None:
        calls: list[str] = []
        sample_html = (
            b"<html><head><title>PyTorch nn Docs</title></head>"
            b"<body><h1>Linear</h1><p>Applies a linear transformation.</p></body></html>"
        )

        def fetcher(url: str, timeout: float):
            calls.append(url)
            return (200, url, "text/html; charset=utf-8", sample_html)

        first = html_fetch.fetch_html_url(
            "https://pytorch.org/docs/stable/nn.html#torch.nn.Linear",
            workspace_root=self.ws,
            fetcher=fetcher,
        )
        self.assertTrue(first["ok"])
        self.assertFalse(first["cached"])
        self.assertEqual(first["title"], "PyTorch nn Docs")
        self.assertIn("Applies a linear transformation.", first["text"])
        self.assertEqual(len(calls), 1)

        cached_file = self.ws / first["html_path"]
        self.assertTrue(cached_file.is_file())
        self.assertTrue(first["html_path"].startswith("state/artifacts/html_cache/"))

        # Fragment variant hits normalized_url in SQLite with 0 network calls.
        second = html_fetch.fetch_html_url(
            "https://pytorch.org/docs/stable/nn.html#torch.nn.Conv2d",
            workspace_root=self.ws,
            max_chars=6,
            fetcher=fetcher,
        )
        self.assertTrue(second["ok"])
        self.assertTrue(second["cached"])
        self.assertTrue(second["truncated"])
        self.assertTrue(second["text"].endswith("\n[Truncated]"))
        self.assertEqual(len(calls), 1)

        # Delete the cached file on disk -> gracefully re-fetches and restores disk cache.
        cached_file.unlink()
        third = html_fetch.fetch_html_url(
            "https://pytorch.org/docs/stable/nn.html#torch.nn.Linear",
            workspace_root=self.ws,
            fetcher=fetcher,
        )
        self.assertTrue(third["ok"])
        self.assertFalse(third["cached"])
        self.assertTrue(cached_file.is_file())
        self.assertEqual(len(calls), 2)

        # force_refresh bypasses cache.
        fourth = html_fetch.fetch_html_url(
            "https://pytorch.org/docs/stable/nn.html#torch.nn.Linear",
            workspace_root=self.ws,
            force_refresh=True,
            fetcher=fetcher,
        )
        self.assertTrue(fourth["ok"])
        self.assertFalse(fourth["cached"])
        self.assertEqual(len(calls), 3)

    def test_multi_url_batch_fetch_dedup_and_error_isolation(self) -> None:
        def fetcher(url: str, timeout: float):
            if "fail" in url:
                return (503, url, "text/html", b"unavailable")
            return (200, url, "text/html", b"<html><title>OK</title><body><p>Ready</p></body></html>")

        batch = html_fetch.fetch_html_urls(
            [
                "https://example.org/a",
                " https://example.org/a ",
                "https://arxiv.org/pdf/2401.12345.pdf",
                "https://example.org/fail",
                "http://127.0.0.1/secret",
            ],
            workspace_root=self.ws,
            fetcher=fetcher,
        )
        self.assertEqual(batch["count"], 4)
        self.assertIn("skip .pdf URLs", batch["note"])
        r0, r1, r2, r3 = batch["results"]
        self.assertTrue(r0["ok"])
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["skipped_reason"], "likely_pdf")
        self.assertFalse(r2["ok"])
        self.assertIn("503", r2["error"])
        self.assertFalse(r3["ok"])
        self.assertIn("Blocked", r3["error"])

        with self.assertRaises(ValueError):
            html_fetch.fetch_html_urls([], workspace_root=self.ws, fetcher=fetcher)
        with self.assertRaises(ValueError):
            html_fetch.fetch_html_urls(
                [f"https://example.org/{i}" for i in range(html_fetch.MAX_URLS_PER_CALL + 1)],
                workspace_root=self.ws,
                fetcher=fetcher,
            )

    def test_ssrf_blocking_for_schemes_ips_dns_and_redirects(self) -> None:
        blocked = [
            "file:///etc/passwd",
            "ftp://example.com/file.html",
            "http://127.0.0.1/admin",
            "http://[::1]/admin",
            "http://localhost:8080/health",
            "http://service.local/docs",
            "http://metadata.internal/token",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "https://user:secret@example.com/docs",
        ]
        for bad_url in blocked:
            with self.subTest(url=bad_url), self.assertRaises(ValueError):
                html_fetch.validate_fetch_url(bad_url)

        with patch.object(
            socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))],
        ):
            with self.assertRaisesRegex(ValueError, "Blocked non-public resolved IP"):
                html_fetch.validate_fetch_url("https://rebind.example.com/", resolve_dns=True)

        handler = html_fetch._SafeRedirectHandler(allow_private=False)
        req = html_fetch.urllib.request.Request("https://example.com/start")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/secret")
        with self.assertRaises(html_fetch._RedirectToPdfError):
            with patch.object(
                socket,
                "getaddrinfo",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
            ):
                handler.redirect_request(req, None, 302, "Found", {}, "https://arxiv.org/pdf/2401.12345.pdf")

    def test_cli_execution_with_cached_hit_and_pdf_rejection(self) -> None:
        raw_html = b"<html><head><title>Cached CLI</title></head><body><p>CLI body text.</p></body></html>"
        target_url = "https://example.org/cli-doc.html"
        norm_url = db_cli.normalize_cache_url(target_url)
        fname = f"{hashlib.sha256(norm_url.encode('utf-8')).hexdigest()[:24]}.html"
        cache_file = self.ws / "state" / "artifacts" / "html_cache" / fname
        cache_file.write_bytes(raw_html)
        db_cli.put_cached_html(
            target_url,
            f"state/artifacts/html_cache/{fname}",
            hashlib.sha256(raw_html).hexdigest(),
            normalized_url=norm_url,
            title="Cached CLI",
            content_type="text/html",
            text_length=14,
            workspace_root=self.ws,
        )

        proc = subprocess.run(
            [
                sys.executable,
                str(AVGRS_WS / "tools" / "html_fetch.py"),
                "--workspace",
                str(self.ws),
                "--url",
                f"{target_url}#section",
                "--url",
                "https://arxiv.org/pdf/2401.12345.pdf",
                "--max-chars",
                "500",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["count"], 2)
        self.assertTrue(payload["results"][0]["ok"])
        self.assertTrue(payload["results"][0]["cached"])
        self.assertIn("CLI body text.", payload["results"][0]["text"])
        self.assertFalse(payload["results"][1]["ok"])
        self.assertEqual(payload["results"][1]["skipped_reason"], "likely_pdf")


class ExternalSearchTests(unittest.TestCase):
    def _fixtures(self) -> dict[str, bytes]:
        arxiv_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
          <entry>
            <id>http://arxiv.org/abs/2401.12345v2</id>
            <published>2024-01-20T00:00:00Z</published>
            <title>  Continual Replay   with Projection  </title>
            <summary>Detailed arXiv abstract for replay projection.</summary>
            <author><name>Alice Researcher</name></author>
            <author><name>Bob Collaborator</name></author>
            <arxiv:doi>10.48550/arXiv.2401.12345</arxiv:doi>
            <link href="http://arxiv.org/abs/2401.12345v2" rel="alternate" type="text/html"/>
          </entry>
        </feed>
        """
        techrxiv_json = json.dumps({
            "status": "ok",
            "message": {
                "items": [{
                    "DOI": "10.36227/techrxiv.999999.v1",
                    "title": ["Edge Continual Learning on TechRxiv"],
                    "author": [{"given": "Cara", "family": "Engineer"}],
                    "published-online": {"date-parts": [[2025, 3, 1]]},
                    "abstract": "<jats:p>TechRxiv <jats:italic>abstract</jats:italic> text.</jats:p>",
                    "URL": "https://www.techrxiv.org/doi/full/10.36227/techrxiv.999999.v1",
                    "link": [
                        {"URL": "https://www.techrxiv.org/doi/pdf/10.36227/techrxiv.999999.v1", "content-type": "application/pdf"},
                        {"URL": "https://www.techrxiv.org/doi/full/10.36227/techrxiv.999999.v1", "content-type": "text/html"},
                    ],
                    "is-referenced-by-count": 7,
                }],
            },
        }).encode("utf-8")
        s2_json = json.dumps({
            "data": [
                {
                    "paperId": "s2-1",
                    "title": "Continual Replay with Projection",
                    "abstract": "Short",
                    "year": 2024,
                    "authors": [{"name": "Alice Researcher"}],
                    "url": "https://www.semanticscholar.org/paper/s2-1",
                    "openAccessPdf": {"url": "https://arxiv.org/pdf/2401.12345.pdf"},
                    "externalIds": {"ArXiv": "2401.12345"},
                    "citationCount": 42,
                },
                {
                    "paperId": "s2-2",
                    "title": "Biomedical Memory Consolidation",
                    "abstract": "PMC linked paper.",
                    "year": 2023,
                    "authors": [{"name": "Dan Scientist"}],
                    "url": "https://www.semanticscholar.org/paper/s2-2",
                    "openAccessPdf": None,
                    "externalIds": {"PubMedCentral": "PMC7654321", "DOI": "10.1000/bio.2023"},
                    "citationCount": 11,
                },
            ],
        }).encode("utf-8")
        openalex_json = json.dumps({
            "results": [{
                "id": "https://openalex.org/W123456",
                "display_name": "Continual Replay with Projection",
                "publication_year": 2024,
                "cited_by_count": 38,
                "doi": "https://doi.org/10.48550/arXiv.2401.12345",
                "ids": {"arxiv": "https://arxiv.org/abs/2401.12345"},
                "authorships": [{"author": {"display_name": "Alice Researcher"}}],
                "primary_location": {"landing_page_url": "https://arxiv.org/abs/2401.12345", "pdf_url": None},
                "abstract_inverted_index": {"gradient": [1], "Inverted": [0], "abstract.": [2]},
            }],
        }).encode("utf-8")
        epmc_json = json.dumps({
            "resultList": {
                "result": [
                    {
                        "id": "998877",
                        "source": "MED",
                        "pmcid": "PMC1122334",
                        "doi": "10.1000/epmc.1",
                        "title": "Synaptic <i>Plasticity</i> in Replay",
                        "authorString": "Eva Neuro, Frank Lab.",
                        "pubYear": "2022",
                        "abstractText": "<p>Europe PMC abstract body.</p>",
                        "citedByCount": 19,
                    },
                    {
                        "id": "554433",
                        "source": "PPR",
                        "title": "Preprint Without PMCID",
                        "authorString": "Grace Author.",
                        "pubYear": "2024",
                        "abstractText": "Fallback Europe PMC URL.",
                        "citedByCount": 2,
                    },
                ],
            },
        }).encode("utf-8")
        crossref_json = json.dumps({
            "status": "ok",
            "message": {
                "items": [{
                    "DOI": "10.1145/1234.5678",
                    "title": ["CrossRef Continual Paper"],
                    "author": [{"given": "Hank", "family": "Publisher"}],
                    "issued": {"date-parts": [[2021, 6]]},
                    "abstract": "<jats:p>Crossref general item.</jats:p>",
                    "URL": "https://dl.acm.org/doi/10.1145/1234.5678",
                    "is-referenced-by-count": 55,
                }],
            },
        }).encode("utf-8")
        return {
            "arxiv": arxiv_xml,
            "techrxiv": techrxiv_json,
            "s2": s2_json,
            "openalex": openalex_json,
            "epmc": epmc_json,
            "crossref": crossref_json,
        }

    def test_all_six_sources_dedup_and_html_url_derivation(self) -> None:
        fixtures = self._fixtures()
        seen_requests: list[tuple[str, dict[str, str]]] = []

        def fetcher(url: str, headers: dict[str, str], timeout: float) -> bytes:
            seen_requests.append((url, headers))
            if "export.arxiv.org" in url:
                return fixtures["arxiv"]
            if "filter=prefix:10.36227" in url:
                return fixtures["techrxiv"]
            if "api.semanticscholar.org" in url:
                return fixtures["s2"]
            if "api.openalex.org" in url:
                return fixtures["openalex"]
            if "ebi.ac.uk/europepmc" in url:
                return fixtures["epmc"]
            if "api.crossref.org/works?" in url:
                return fixtures["crossref"]
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.dict(os.environ, {"SEMANTIC_SCHOLAR_API_KEY": "test-s2-key"}):
            res = external_search.search_external_literature(
                "continual learning",
                sources=list(external_search.ALL_SOURCES),
                limit=5,
                fetcher=fetcher,
            )

        self.assertEqual(res["errors"], {})
        self.assertEqual(set(res["sources_succeeded"]), set(external_search.ALL_SOURCES))
        self.assertEqual(res["count"], 6)

        # Verify TechRxiv User-Agent and S2 API key header.
        techrxiv_headers = next(h for u, h in seen_requests if "prefix:10.36227" in u)
        self.assertIn("AVGRS-ExternalSearch", techrxiv_headers["User-Agent"])
        s2_headers = next(h for u, h in seen_requests if "semanticscholar" in u)
        self.assertEqual(s2_headers.get("x-api-key"), "test-s2-key")

        by_title = {item["title"]: item for item in res["results"]}

        # Dedup merged arXiv (2401.12345v2), Semantic Scholar (2401.12345), and OpenAlex.
        merged = by_title["Continual Replay with Projection"]
        self.assertEqual(set(merged["sources"]), {"arxiv", "semantic_scholar", "openalex"})
        self.assertEqual(merged["html_url"], "https://arxiv.org/html/2401.12345v2")
        self.assertEqual(merged["pdf_url"], "https://arxiv.org/pdf/2401.12345v2.pdf")
        self.assertEqual(merged["abstract"], "Detailed arXiv abstract for replay projection.")
        self.assertEqual(merged["citation_count"], 42)
        self.assertTrue(merged["likely_html"])

        # TechRxiv JATS stripping and non-PDF html_url.
        techrxiv = by_title["Edge Continual Learning on TechRxiv"]
        self.assertEqual(techrxiv["abstract"], "TechRxiv abstract text.")
        self.assertEqual(techrxiv["html_url"], "https://www.techrxiv.org/doi/full/10.36227/techrxiv.999999.v1")
        self.assertEqual(techrxiv["pdf_url"], "https://www.techrxiv.org/doi/pdf/10.36227/techrxiv.999999.v1")

        # S2 PMC double-prefix protection.
        bio = by_title["Biomedical Memory Consolidation"]
        self.assertEqual(bio["html_url"], "https://pmc.ncbi.nlm.nih.gov/articles/PMC7654321/")

        # Europe PMC PMCID vs non-PMCID fallback.
        epmc_pmc = by_title["Synaptic Plasticity in Replay"]
        self.assertEqual(epmc_pmc["html_url"], "https://pmc.ncbi.nlm.nih.gov/articles/PMC1122334/")
        self.assertEqual(epmc_pmc["abstract"], "Europe PMC abstract body.")
        epmc_ppr = by_title["Preprint Without PMCID"]
        self.assertEqual(epmc_ppr["html_url"], "https://europepmc.org/article/PPR/554433")

        # Crossref general parser.
        cr = by_title["CrossRef Continual Paper"]
        self.assertEqual(cr["source"], "crossref")
        self.assertEqual(cr["citation_count"], 55)

        # OpenAlex abstract_inverted_index reconstruction check directly.
        self.assertEqual(
            external_search._reconstruct_openalex_abstract({"gradient": [1], "Inverted": [0], "abstract.": [2]}),
            "Inverted gradient abstract.",
        )

    def test_per_source_failure_isolation_and_cli(self) -> None:
        fixtures = self._fixtures()

        def flaky_fetcher(url: str, headers: dict[str, str], timeout: float) -> bytes:
            del headers, timeout
            if "export.arxiv.org" in url:
                return fixtures["arxiv"]
            if "api.semanticscholar.org" in url:
                raise RuntimeError("HTTP 429: Too Many Requests")
            raise ValueError("Simulated source failure")

        res = external_search.search_external_literature(
            "replay",
            sources=["arxiv", "semantic_scholar", "openalex"],
            fetcher=flaky_fetcher,
        )
        self.assertEqual(res["sources_succeeded"], ["arxiv"])
        self.assertEqual(set(res["errors"]), {"semantic_scholar", "openalex"})
        self.assertEqual(res["count"], 1)

        with patch.object(external_search, "_default_fetch", return_value=fixtures["arxiv"]):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = external_search.main(["--query", "replay", "--sources", "arxiv", "--limit", "2"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["sources_succeeded"], ["arxiv"])
            self.assertEqual(out["count"], 1)

        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            bad_rc = external_search.main(["--query", "replay", "--sources", "nonexistent"])
        self.assertEqual(bad_rc, 1)
        self.assertIn("Unsupported source", err_buf.getvalue())

        help_proc = subprocess.run(
            [sys.executable, str(AVGRS_WS / "tools" / "external_search.py"), "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--query", help_proc.stdout)


class PreToolGuardDocFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(gc.collect)
        self.ws = _make_temp_workspace(self._tmp.name)
        db_cli.init_db(workspace_root=self.ws)
        db_cli.propose_experiment(exp_id="exp_0001", title="E1", hypothesis="H1", workspace_root=self.ws)
        db_cli.set_status("exp_0001", "IN_PROGRESS", workspace_root=self.ws)
        db_cli.bind_session("exp_0001", "worker-1", workspace_root=self.ws)

    def _eval(self, tool_name: str, **args) -> tuple[int, dict]:
        payload = {
            "hookEventName": "PreToolUse",
            "conversationId": "worker-1",
            "lastUserInput": "[AVGRS_EXP_ID: exp_0001]",
            "cwd": str(self.ws),
            "toolCall": {"name": tool_name, "args": args},
        }
        return pre_tool_guard.evaluate_pre_tool(payload, workspace_root=self.ws)

    def test_allowed_worker_html_fetch_commands(self) -> None:
        allowed = [
            ("run_command", {"CommandLine": "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html"}),
            (
                "run_command",
                {
                    "CommandLine": (
                        "python tools/html_fetch.py "
                        "--url https://pytorch.org/docs/stable/nn.html "
                        "--url=https://docs.python.org/3/library/math.html "
                        "--max-chars 12000"
                    )
                },
            ),
            ("bash", {"command": "python3 ../tools/html_fetch.py https://numpy.org/doc/stable/"}),
        ]
        for tool_name, args in allowed:
            with self.subTest(cmd=args):
                code, resp = self._eval(tool_name, **args)
                self.assertEqual(code, 0, resp)
                self.assertEqual(resp["decision"], "allow")
                self.assertEqual(resp["mode"], "doc_fetch")

    def test_denied_worker_commands_and_bypasses(self) -> None:
        denied = [
            "pwd",
            "curl https://pytorch.org/docs/stable/nn.html",
            "python3 -c 'import os; print(1)'",
            "python3 tools/db_cli.py list",
            "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html; id",
            "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html && pwd",
            "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html | cat",
            "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html $(id)",
            "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html `id`",
            "python3 tools/html_fetch.py --url https://arxiv.org/pdf/2401.12345.pdf",
            "python3 tools/html_fetch.py --url https://arxiv.org/pdf/2401.12345",
            "python3 tools/html_fetch.py --url file:///etc/passwd",
            "python3 tools/html_fetch.py --url https://user:pw@pytorch.org/docs/stable/nn.html",
            "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html --db state/state.db",
            "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html --workspace /tmp",
            "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html --cache-dir /tmp",
            "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html --force-refresh",
            "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html --max-chars 50",
        ]
        for cmd in denied:
            with self.subTest(cmd=cmd):
                code, resp = self._eval("run_command", CommandLine=cmd)
                self.assertEqual(code, 2, resp)
                self.assertEqual(resp["decision"], "deny")


FAKE_CODEX_SERVER = """
import json
import sys

def send(**message):
    print(json.dumps(message), flush=True)

next_thread = 0
pending = {}
for line in sys.stdin:
    message = json.loads(line)
    if 'method' not in message:
        req_id = message['id']
        thread = pending.pop(req_id)
        payload = message['result']
        if req_id.startswith('bad-'):
            assert not payload['success'], payload
            send(method='item/completed', params={'threadId': thread, 'turnId': thread,
                 'item': {'type': 'agentMessage', 'text': json.dumps({'rejected': True})}})
            send(method='turn/completed', params={'threadId': thread,
                 'turn': {'id': thread, 'status': 'completed'}})
            continue
        assert payload['success'], payload
        text = payload['contentItems'][0]['text']
        if req_id.startswith('ext-'):
            assert '2401.12345' in text
            req_id2 = 'html-' + thread
            pending[req_id2] = thread
            send(id=req_id2, method='item/tool/call', params={'threadId': thread,
                 'tool': 'fetch_html_pages', 'arguments': {'urls': ['https://arxiv.org/html/2401.12345'], 'max_chars': 2000}})
        elif req_id.startswith('html-'):
            send(method='item/completed', params={'threadId': thread, 'turnId': thread,
                 'item': {'type': 'agentMessage', 'text': json.dumps({'fetched': text[:40]})}})
            send(method='turn/completed', params={'threadId': thread,
                 'turn': {'id': thread, 'status': 'completed'}})
        continue

    method = message['method']
    if method == 'initialized':
        continue
    call = message['id']
    params = message['params']
    if method == 'initialize':
        send(id=call, result={})
    elif method == 'account/read':
        send(id=call, result={'account': {'type': 'chatgpt'}})
    elif method == 'thread/start':
        next_thread += 1
        tid = str(next_thread)
        tools = [t['name'] for t in params.get('dynamicTools', [])]
        send(id=call, result={'thread': {'id': tid}})
        pending[f'meta-{tid}'] = {'web_search': params['config']['web_search'], 'tools': tools}
    elif method == 'turn/start':
        thread = params['threadId']
        send(id=call, result={'turn': {'id': thread}})
        mode = params['input'][0]['text']
        meta = pending.pop(f'meta-{thread}')
        if mode == 'researcher':
            assert meta['web_search'] == 'cached'
            assert meta['tools'] == ['search_experiments', 'search_external_literature', 'fetch_html_pages']
            rid = 'ext-' + thread
            pending[rid] = thread
            send(id=rid, method='item/tool/call', params={'threadId': thread,
                 'tool': 'search_external_literature', 'arguments': {'query': 'replay', 'sources': ['arxiv'], 'limit': 3}})
        elif mode == 'worker_ok':
            assert meta['web_search'] == 'disabled'
            assert meta['tools'] == ['fetch_html_pages']
            rid = 'html-' + thread
            pending[rid] = thread
            send(id=rid, method='item/tool/call', params={'threadId': thread,
                 'tool': 'fetch_html_pages', 'arguments': {'urls': ['https://pytorch.org/docs/stable/nn.html']}})
        elif mode == 'worker_disallowed':
            assert meta['web_search'] == 'disabled'
            assert meta['tools'] == ['fetch_html_pages']
            rid = 'bad-' + thread
            pending[rid] = thread
            send(id=rid, method='item/tool/call', params={'threadId': thread,
                 'tool': 'search_external_literature', 'arguments': {'query': 'replay'}})
        else:
            assert meta['web_search'] == 'disabled'
            assert meta['tools'] == []
            send(method='item/completed', params={'threadId': thread, 'turnId': thread,
                 'item': {'type': 'agentMessage', 'text': json.dumps({'role': 'verifier'})}})
            send(method='turn/completed', params={'threadId': thread,
                 'turn': {'id': thread, 'status': 'completed'}})
"""


class HarnessWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(gc.collect)
        self.ws = _make_temp_workspace(self._tmp.name)

    async def test_agent_loop_role_instructions_and_role_flags(self) -> None:
        cfg = _common.load_config(self.ws)
        options = SimpleNamespace(pro_model="pro-m", flash_model="flash-m", agent_timeout_sec=30)

        start_calls: list[tuple[bool, bool]] = []

        class StubServer:
            async def start_thread(self, instructions, model, *, researcher=False, worker=False):
                start_calls.append((researcher, worker))
                return f"t-{len(start_calls)}"

            async def run_turn(self, thread_id, prompt, schema, effort):
                del thread_id, prompt, schema, effort
                return {"approved": True, "reason": "ok"}

            def release_thread(self, thread_id):
                del thread_id

        loop = agent_loop.AgentLoop(
            self.ws,
            StubServer(),
            cfg,
            options,
            researcher_tools="search_experiments, search_external_literature, fetch_html_pages",
            worker_tools="fetch_html_pages (non-PDF HTML documentation only)",
        )
        r_inst = loop.role_instructions("avgrs-researcher")
        w_inst = loop.role_instructions("avgrs-worker")
        self.assertIn("Available researcher tools:", r_inst)
        self.assertIn("search_external_literature", r_inst)
        self.assertIn("Available worker tools: fetch_html_pages", w_inst)
        self.assertIn("never pass .pdf URLs", w_inst)
        self.assertIn("read-through cache", w_inst)

        # Verify CodexAgentLoop surfaces both researcher_tools and worker_tools.
        codex_loop = codex_workflow.CodexAgentLoop(self.ws, StubServer(), cfg, options)
        self.assertIn("search_external_literature", codex_loop.researcher_tools)
        self.assertIn("fetch_html_pages", codex_loop.worker_tools)

        # Verify AgentLoop.__call__ passes researcher/worker flags properly for verifier role.
        art_dir = self.ws / "state" / "artifacts" / "experiments" / "exp_0001"
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "HYPOTHESIS.md").write_text("# H", encoding="utf-8")
        (art_dir / "review.diff").write_text("+x=1\n", encoding="utf-8")
        schema = {"type": "object", "properties": {"approved": {"type": "boolean"}, "reason": {"type": "string"}}}

        await loop(
            "Verify",
            type_name="avgrs-verifier",
            role="Verifier",
            model="pro",
            schema=schema,
            context={"exp_id": "exp_0001", "review_file": "review.diff"},
        )
        self.assertEqual(start_calls, [(False, False)])

    async def test_codex_app_server_role_gating_and_tool_dispatch(self) -> None:
        ext_calls: list[tuple[str, object, int]] = []
        html_calls: list[tuple[list[str], object]] = []

        def search_local(query: str) -> str:
            return f"local:{query}"

        def search_ext(query: str, sources=None, limit=5) -> str:
            ext_calls.append((query, sources, limit))
            return json.dumps({"results": [{"arxiv_id": "2401.12345", "html_url": "https://arxiv.org/html/2401.12345"}]})

        def fetch_html(urls: list[str], max_chars=None) -> str:
            html_calls.append((urls, max_chars))
            return "X" * 60_000

        start_process = asyncio.create_subprocess_exec

        async def subprocess_override(*args, **kwargs):
            del args
            return await start_process(sys.executable, "-u", "-c", FAKE_CODEX_SERVER, **kwargs)

        schema = {
            "type": "object",
            "properties": {"fetched": {"type": "string"}, "rejected": {"type": "boolean"}, "role": {"type": "string"}},
        }
        with tempfile.TemporaryDirectory() as scratch:
            with patch.object(asyncio, "create_subprocess_exec", side_effect=subprocess_override):
                async with codex_app_server.CodexAppServer(
                    "fake-codex",
                    scratch,
                    search_local,
                    external_search=search_ext,
                    fetch_html=fetch_html,
                ) as server:
                    t_res = await server.start_thread("R", None, researcher=True)
                    t_wrk1 = await server.start_thread("W", None, worker=True)
                    t_wrk2 = await server.start_thread("W", None, worker=True)
                    t_ver = await server.start_thread("V", None)

                    self.assertEqual(
                        server.thread_tools[t_res],
                        {"search_experiments", "search_external_literature", "fetch_html_pages"},
                    )
                    self.assertEqual(server.thread_tools[t_wrk1], {"fetch_html_pages"})
                    self.assertEqual(server.thread_tools[t_ver], set())

                    res_out, wrk1_out, wrk2_out, ver_out = await asyncio.wait_for(
                        asyncio.gather(
                            server.run_turn(t_res, "researcher", schema, "high"),
                            server.run_turn(t_wrk1, "worker_ok", schema, "low"),
                            server.run_turn(t_wrk2, "worker_disallowed", schema, "low"),
                            server.run_turn(t_ver, "verifier", schema, "high"),
                        ),
                        timeout=10,
                    )
                    server.release_thread(t_res)
                    server.release_thread(t_wrk1)
                    server.release_thread(t_wrk2)
                    server.release_thread(t_ver)
                    self.assertEqual(server.thread_tools, {})
                    self.assertEqual(server.search_threads, set())

        self.assertIn("fetched", res_out)
        self.assertIn("fetched", wrk1_out)
        self.assertEqual(wrk2_out, {"rejected": True})
        self.assertEqual(ver_out, {"role": "verifier"})
        self.assertEqual(ext_calls, [("replay", ["arxiv"], 3)])
        self.assertEqual(
            sorted((tuple(urls), max_chars) for urls, max_chars in html_calls),
            [
                (("https://arxiv.org/html/2401.12345",), 2000),
                (("https://pytorch.org/docs/stable/nn.html",), None),
            ],
        )

        # Verify payload truncation helper directly.
        with patch.object(server, "fetch_html", fetch_html):
            server.thread_tools["t-trunc"] = {"fetch_html_pages"}
            ok, text = await server._dispatch_tool_call({
                "threadId": "t-trunc",
                "tool": "fetch_html_pages",
                "arguments": {"urls": ["https://example.org"]},
            })
            self.assertTrue(ok)
            self.assertTrue(text.endswith("[Tool output truncated.]"))
            self.assertLessEqual(len(text), codex_app_server.MAX_TOOL_OUTPUT_CHARS + 32)


class ApiChatTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._injected_httpx = False
        cls._prev_api_chat = sys.modules.get("tools.api_chat")
        cls._prev_api_workflow = sys.modules.get("tools.api_workflow")
        if not HAS_REAL_HTTPX and "httpx" not in sys.modules:
            sys.modules["httpx"] = _make_fake_httpx()
            cls._injected_httpx = True
        cls.httpx = sys.modules.get("httpx") or importlib.import_module("httpx")
        cls.api_chat = importlib.import_module("tools.api_chat")
        cls.api_workflow = importlib.import_module("tools.api_workflow")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._injected_httpx:
            sys.modules.pop("tools.api_workflow", None)
            sys.modules.pop("tools.api_chat", None)
            if cls._prev_api_workflow is not None:
                sys.modules["tools.api_workflow"] = cls._prev_api_workflow
            if cls._prev_api_chat is not None:
                sys.modules["tools.api_chat"] = cls._prev_api_chat
            sys.modules.pop("httpx", None)

    def test_tool_schemas_and_read_tool_calls_validation(self) -> None:
        api_chat = self.api_chat
        for tool_def in (api_chat.SEARCH_TOOL, api_chat.EXTERNAL_SEARCH_TOOL, api_chat.FETCH_HTML_TOOL):
            params = tool_def["function"]["parameters"]
            self.assertFalse(params["additionalProperties"])
            self.assertTrue(params["required"])

        valid_msg = {
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "search_external_literature",
                        "arguments": json.dumps({"query": "EWC", "sources": ["arxiv"], "limit": 5}),
                    },
                },
                {
                    "id": "c2",
                    "type": "function",
                    "function": {
                        "name": "fetch_html_pages",
                        "arguments": json.dumps({"urls": ["https://arxiv.org/html/2401.12345"], "max_chars": 4000}),
                    },
                },
            ]
        }
        parsed = api_chat.read_tool_calls(valid_msg, {"search_external_literature", "fetch_html_pages"})
        self.assertEqual(
            parsed,
            {
                "c1": ("search_external_literature", {"query": "EWC", "sources": ["arxiv"], "limit": 5}),
                "c2": ("fetch_html_pages", {"urls": ["https://arxiv.org/html/2401.12345"], "max_chars": 4000}),
            },
        )

        bad_cases = [
            ({"tool_calls": [{"id": "x", "type": "function", "function": {"name": "search_experiments", "arguments": '{"query":"ok"}'}}]}, {"fetch_html_pages"}),
            ({"tool_calls": [
                {"id": "dup", "type": "function", "function": {"name": "fetch_html_pages", "arguments": '{"urls":["https://example.org"]}'}},
                {"id": "dup", "type": "function", "function": {"name": "fetch_html_pages", "arguments": '{"urls":["https://example.org"]}'}},
            ]}, {"fetch_html_pages"}),
            ({"tool_calls": [
                {"id": f"i{i}", "type": "function", "function": {"name": "fetch_html_pages", "arguments": '{"urls":["https://example.org"]}'}}
                for i in range(5)
            ]}, {"fetch_html_pages"}),
            ({"tool_calls": [{"id": "b1", "type": "function", "function": {"name": "search_external_literature", "arguments": '{"query":"ok","limit":true}'}}]}, {"search_external_literature"}),
            ({"tool_calls": [{"id": "b2", "type": "function", "function": {"name": "fetch_html_pages", "arguments": '{"urls":["https://example.org"],"max_chars":true}'}}]}, {"fetch_html_pages"}),
            ({"tool_calls": [{"id": "b3", "type": "function", "function": {"name": "fetch_html_pages", "arguments": '{"urls":["https://example.org"],"max_chars":100}'}}]}, {"fetch_html_pages"}),
            ({"tool_calls": [{"id": "b4", "type": "function", "function": {"name": "fetch_html_pages", "arguments": json.dumps({"urls": [f"https://example.org/{i}" for i in range(6)]})}}]}, {"fetch_html_pages"}),
        ]
        for msg, allowed in bad_cases:
            with self.subTest(msg=msg), self.assertRaises(api_chat.ApiError):
                api_chat.read_tool_calls(msg, allowed)

    async def test_api_chat_researcher_worker_verifier_tool_gating(self) -> None:
        api_chat = self.api_chat
        httpx_mod = self.httpx
        requests: list[dict] = []
        ext_calls: list[tuple] = []
        html_calls: list[tuple] = []

        def handler(request):
            body = json.loads(request.content)
            requests.append(body)
            tools = body.get("tools")
            tool_names = [t["function"]["name"] for t in tools] if tools else []
            messages = body["messages"]
            transcript = "\n".join(m.get("content") or "" for m in messages)

            if tools and "search_external_literature" in tool_names:
                assert body["response_format"]["type"] == "json_schema"
                if "AVGRS_PROBE" in transcript:
                    if any(m["role"] == "tool" for m in messages):
                        return httpx_mod.Response(200, json={
                            "model": "m",
                            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"ok":true}'}}],
                        })
                    return httpx_mod.Response(200, json={
                        "model": "m",
                        "choices": [{
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [{
                                    "id": "probe-1",
                                    "type": "function",
                                    "function": {"name": "search_experiments", "arguments": '{"query":"AVGRS_PROBE"}'},
                                }],
                            },
                        }],
                    })
                if "Return ok as true without calling a tool." in transcript or any(m["role"] == "tool" for m in messages):
                    return httpx_mod.Response(200, json={
                        "model": "m",
                        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"ok":true}'}}],
                    })
                return httpx_mod.Response(200, json={
                    "model": "m",
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": "ext-1",
                                "type": "function",
                                "function": {
                                    "name": "search_external_literature",
                                    "arguments": '{"query":"continual learning","limit":2}',
                                },
                            }],
                        },
                    }],
                })

            if tools == [api_chat.FETCH_HTML_TOOL]:
                assert body["response_format"]["type"] == "json_schema"
                if (
                    any(m["role"] == "tool" for m in messages)
                    or messages[-1]["content"] in {"skip-docs", "Return ok as true without calling a tool."}
                ):
                    return httpx_mod.Response(200, json={
                        "model": "m",
                        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"ok":true}'}}],
                    })
                return httpx_mod.Response(200, json={
                    "model": "m",
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": "doc-1",
                                "type": "function",
                                "function": {
                                    "name": "fetch_html_pages",
                                    "arguments": '{"urls":["https://pytorch.org/docs/stable/nn.html"],"max_chars":2000}',
                                },
                            }],
                        },
                    }],
                })

            return httpx_mod.Response(200, json={
                "model": "m",
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"ok":true}'}}],
            })

        client_cls = httpx_mod.AsyncClient

        @asynccontextmanager
        async def open_client():
            def make_client(**kwargs):
                return client_cls(transport=httpx_mod.MockTransport(handler), **kwargs)

            with patch.object(httpx_mod, "AsyncClient", side_effect=make_client):
                async with api_chat.ApiChat(
                    "https://openrouter.ai/api/v1",
                    "test-key",
                    lambda q: f"local:{q}",
                    external_search=lambda q, sources=None, limit=5: (ext_calls.append((q, sources, limit)) or {"count": 1}),
                    fetch_html=lambda urls, max_chars=None: (html_calls.append((urls, max_chars)) or {"count": 1}),
                ) as chat:
                    yield chat

        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}
        async with open_client() as chat:
            probe = await chat.check_capabilities("pro-m", "flash-m")
            self.assertEqual(probe["status"], "ready")

            t_res = await chat.start_thread("R", "pro-m", researcher=True)
            t_wrk = await chat.start_thread("W", "flash-m", worker=True)
            t_wrk_skip = await chat.start_thread("W", "flash-m", worker=True)
            t_ver = await chat.start_thread("V", "pro-m")

            self.assertEqual(
                [t["function"]["name"] for t in chat.threads[t_res].tools],
                ["search_experiments", "search_external_literature", "fetch_html_pages"],
            )
            self.assertEqual([t["function"]["name"] for t in chat.threads[t_wrk].tools], ["fetch_html_pages"])
            self.assertEqual(chat.threads[t_ver].tools, ())

            await chat.run_turn(t_res, "Propose", schema)
            self.assertEqual(await chat.run_turn(t_wrk, "Implement with docs", schema), {"ok": True})
            self.assertEqual(await chat.run_turn(t_wrk_skip, "skip-docs", schema), {"ok": True})
            await chat.run_turn(t_ver, "Verify", schema)

        self.assertEqual(ext_calls, [("continual learning", None, 2)])
        self.assertEqual(html_calls, [(["https://pytorch.org/docs/stable/nn.html"], 2000)])
        worker_requests = [
            r for r in requests
            if r.get("tools") == [api_chat.FETCH_HTML_TOOL]
            and r["messages"][0]["role"] == "system"
        ]
        self.assertEqual(len(worker_requests), 3)
        first, follow_up, skipped = [r["messages"] for r in worker_requests]
        self.assertEqual(first, [{"role": "system", "content": "W"}, {"role": "user", "content": "Implement with docs"}])
        self.assertEqual(follow_up[:2], first)
        self.assertEqual(len(follow_up), 4)
        self.assertEqual(follow_up[2]["tool_calls"][0]["id"], "doc-1")
        self.assertEqual(follow_up[3], {"role": "tool", "tool_call_id": "doc-1", "content": '{"count": 1}'})
        self.assertEqual(skipped, [{"role": "system", "content": "W"}, {"role": "user", "content": "skip-docs"}])

    async def test_api_workflow_wires_external_search_and_fetch_html(self) -> None:
        api_workflow = self.api_workflow
        captured: dict[str, object] = {}
        cli_calls: list[tuple] = []

        class StubApiChat:
            def __init__(self, base_url, key, search, *, external_search=None, fetch_html=None, **_kwargs):
                del base_url, key, search
                captured["external_search"] = external_search
                captured["fetch_html"] = fetch_html
                self.usage = {"requests": 0}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def check_capabilities(self, pro_model, flash_model):
                del pro_model, flash_model
                return {"status": "ready"}

        class StubAgentLoop:
            def __init__(self, root, client, cfg, options, **kwargs):
                del root, client, cfg, options
                captured["agent_kwargs"] = kwargs

        class StubBatch:
            def cli(self, *args):
                cli_calls.append(args)
                return {"ok": True}

            async def run(self):
                return {"experiments": {}, "deferred": {}, "issues": {}}

        with tempfile.TemporaryDirectory() as tmp_dir:
            ws = _make_temp_workspace(tmp_dir)
            options = api_workflow.parse_args([
                "--workspace", str(ws), "--goal", "Wire test", "--model", "m/p",
                "--api-key-env", "OPENROUTER_API_KEY",
            ])
            with (
                patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}),
                patch.object(api_workflow, "ApiChat", StubApiChat),
                patch.object(api_workflow, "AgentLoop", StubAgentLoop),
                patch.object(api_workflow, "create_role_batch", return_value=StubBatch()),
            ):
                summary = await api_workflow.run_api(options)

        self.assertEqual(summary["usage"], {"requests": 0})
        self.assertIn("search_external_literature", captured["agent_kwargs"]["researcher_tools"])
        self.assertIn("fetch_html_pages", captured["agent_kwargs"]["worker_tools"])

        ext_cb = captured["external_search"]
        html_cb = captured["fetch_html"]
        self.assertEqual(json.loads(ext_cb("replay", sources=["arxiv", "techrxiv"], limit=3)), {"ok": True})
        self.assertEqual(json.loads(html_cb(["https://pytorch.org/docs/stable/nn.html"], max_chars=2500)), {"ok": True})
        self.assertEqual(
            cli_calls,
            [
                ("external_search", "--query=replay", "--limit", "3", "--sources=arxiv,techrxiv"),
                ("html_fetch", "--url=https://pytorch.org/docs/stable/nn.html", "--max-chars", "2500"),
            ],
        )


class PromptAndDocsContractTests(unittest.TestCase):
    def test_agent_prompts_skills_and_workflows_document_tools_and_non_pdf_rule(self) -> None:
        researcher_md = (AVGRS_WS / ".agents" / "agents" / "researcher.md").read_text(encoding="utf-8")
        worker_md = (AVGRS_WS / ".agents" / "agents" / "worker.md").read_text(encoding="utf-8")
        lit_skill = (AVGRS_WS / ".agents" / "skills" / "avgrs-literature" / "SKILL.md").read_text(encoding="utf-8")
        db_skill = (AVGRS_WS / ".agents" / "skills" / "avgrs-db" / "SKILL.md").read_text(encoding="utf-8")
        research_batch = (AVGRS_WS / "tools" / "research_batch.py").read_text(encoding="utf-8")
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

        for token in (
            "external_search.py",
            "search_external_literature",
            "html_fetch.py",
            "fetch_html_pages",
            "https://arxiv.org/html/",
            ".pdf",
            "html_cache",
        ):
            self.assertIn(token, researcher_md, f"researcher.md missing {token}")
            self.assertIn(token, lit_skill, f"avgrs-literature SKILL.md missing {token}")

        self.assertIn("tools: [read_file, edit_file, run_command]", worker_md)
        for token in (
            "html_fetch.py",
            "fetch_html_pages",
            "pre_tool_guard.py",
            ".pdf",
            "html_cache",
            "https://docs.python.org/3/library/index.html",
            "https://pytorch.org/docs/stable/index.html",
            "https://numpy.org/doc/stable/reference/index.html",
            "https://docs.jax.dev/en/latest/index.html",
        ):
            self.assertIn(token, worker_md, f"worker.md missing {token}")

        for token in ("html_cache", "get-html-cache", "put-html-cache", "list-html-cache", "normalize_cache_url"):
            self.assertIn(token, db_skill, f"avgrs-db SKILL.md missing {token}")

        for token in ("external_search.py", "search_external_literature", "html_fetch.py", "fetch_html_pages"):
            self.assertIn(token, research_batch, f"research_batch.py missing {token}")

        for token in ("external_search.py", "html_fetch.py", "search_external_literature", "fetch_html_pages"):
            self.assertIn(token, readme, f"README.md missing {token}")

        # Verify frontmatter parses cleanly for modified agent/skill markdown files.
        for path in (
            AVGRS_WS / ".agents" / "agents" / "researcher.md",
            AVGRS_WS / ".agents" / "agents" / "worker.md",
            AVGRS_WS / ".agents" / "skills" / "avgrs-literature" / "SKILL.md",
            AVGRS_WS / ".agents" / "skills" / "avgrs-db" / "SKILL.md",
        ):
            text = path.read_text(encoding="utf-8")
            self.assertRegex(
                text,
                re.compile(r"\A---\s*\n.*?\n---", re.DOTALL),
                f"Missing YAML frontmatter in {path}",
            )
            self.assertEqual(len(re.findall(r"^```", text, flags=re.MULTILINE)) % 2, 0, f"Unbalanced code fence in {path}")


if __name__ == "__main__":
    unittest.main()
