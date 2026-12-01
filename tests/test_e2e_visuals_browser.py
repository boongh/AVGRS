"""E2E Tier 1/2/4 tests for visuals/*.html:
- Static offline security (0 external network URLs, allowing XML/SVG namespace URIs)
- Well-formed HTML/SVG structure & AVGRS domain content
- Headless Firefox 152.0 Marionette rendering at 1440x900 (0 JS/console errors,
  no horizontal overflow, non-zero SVG/Canvas dimensions, PNG export + variance check).
"""

from __future__ import annotations

import base64
import contextlib
import json
import math
import os
import re
import socket
import struct
import subprocess
import time
import xml.etree.ElementTree as ET
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Self

import pytest
from conftest import VISUALS_DIR

VISUAL_FILES = [
    "explainer_isolation_architecture.html",
    "explainer_research_loop.html",
    "larp_neural_terminal.html",
    "larp_radar_pipeline.html",
]

ALLOWED_XML_NS = frozenset(
    {
        "http://www.w3.org/2000/svg",
        "http://www.w3.org/1999/xlink",
        "http://www.w3.org/1999/xhtml",
        "http://www.w3.org/XML/1998/namespace",
    }
)

HTML_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

URL_ATTRS = frozenset(
    {"src", "href", "xlink:href", "srcset", "poster", "data", "action", "codebase", "background"}
)

FORBIDDEN_JS_API_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("fetch", re.compile(r"\bfetch\b")),
    ("XMLHttpRequest", re.compile(r"\bXMLHttpRequest\b")),
    ("WebSocket", re.compile(r"\bWebSocket\b")),
    ("EventSource", re.compile(r"\bEventSource\b")),
    ("navigator.sendBeacon", re.compile(r"\bnavigator\s*\.\s*sendBeacon\b")),
)

NS_CALL_RE = re.compile(
    r"""(?:createElementNS|setAttributeNS)\(\s*(['"`])([^'"`]+)\1""",
    flags=re.IGNORECASE,
)


class _VisualHTMLAnalyzer(HTMLParser):
    """Pure-stdlib HTML/SVG structural & offline-URL inspector."""

    def __init__(self, raw_html: str) -> None:
        super().__init__(convert_charrefs=False)
        self.raw_html = raw_html
        self.tag_stack: list[str] = []
        self.tag_errors: list[str] = []
        self.has_title = False
        self.has_utf8_meta = False
        self.style_blocks: list[str] = []
        self.script_blocks: list[str] = []
        self.inline_styles: list[str] = []
        self.external_attr_urls: list[str] = []
        self.svg_count = 0
        self.top_open_svg_count = 0
        self.canvas_count = 0
        self.svg_snippets: list[str] = []

        self._in_style = False
        self._in_script = False
        self._buf: list[str] = []
        self._svg_depth = 0
        self._svg_start_offset: int | None = None
        self._line_offsets = self._compute_line_offsets(raw_html)

    @staticmethod
    def _compute_line_offsets(text: str) -> list[int]:
        offsets = [0]
        for idx, ch in enumerate(text):
            if ch == "\n":
                offsets.append(idx + 1)
        return offsets

    def _abs_offset(self) -> int:
        line, col = self.getpos()
        return self._line_offsets[line - 1] + col

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self.has_title = True
        elif t == "meta":
            attr_map = {k.lower(): (v or "").lower() for k, v in attrs}
            if attr_map.get("charset") == "utf-8" or (
                attr_map.get("http-equiv") == "content-type"
                and "utf-8" in attr_map.get("content", "")
            ):
                self.has_utf8_meta = True
        elif t == "style":
            self._in_style = True
            self._buf = []
        elif t == "script":
            self._in_script = True
            self._buf = []
        elif t == "svg":
            self.svg_count += 1
            if self._svg_depth == 0:
                self.top_open_svg_count += 1
                self._svg_start_offset = self._abs_offset()
            self._svg_depth += 1
        elif t == "canvas":
            self.canvas_count += 1

        if (t not in HTML_VOID_TAGS and self._svg_depth == 0) or (
            self._svg_depth > 0 and t != "svg"
        ):
            self.tag_stack.append(t)

        for attr_name, attr_val in attrs:
            if attr_val is None:
                continue
            an = attr_name.lower()
            val = attr_val.strip()
            if an == "xmlns" or an.startswith("xmlns:"):
                if val.startswith(("http://", "https://")) and val not in ALLOWED_XML_NS:
                    self.external_attr_urls.append(f"{t}[{an}]={val}")
                continue
            if an in URL_ATTRS:
                if val.startswith(("http://", "https://", "//")):
                    self.external_attr_urls.append(f"{t}[{an}]={val}")
            elif an == "style":
                self.inline_styles.append(val)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "meta":
            attr_map = {k.lower(): (v or "").lower() for k, v in attrs}
            if attr_map.get("charset") == "utf-8":
                self.has_utf8_meta = True
        elif t == "svg":
            self.svg_count += 1
        elif t == "canvas":
            self.canvas_count += 1

        for attr_name, attr_val in attrs:
            if attr_val is None:
                continue
            an = attr_name.lower()
            val = attr_val.strip()
            if an == "xmlns" or an.startswith("xmlns:"):
                if val.startswith(("http://", "https://")) and val not in ALLOWED_XML_NS:
                    self.external_attr_urls.append(f"{t}[{an}]={val}")
                continue
            if an in URL_ATTRS and val.startswith(("http://", "https://", "//")):
                self.external_attr_urls.append(f"{t}[{an}]={val}")
            elif an == "style":
                self.inline_styles.append(val)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "style" and self._in_style:
            self._in_style = False
            self.style_blocks.append("".join(self._buf))
            self._buf = []
        elif t == "script" and self._in_script:
            self._in_script = False
            self.script_blocks.append("".join(self._buf))
            self._buf = []

        if t == "svg" and self._svg_depth > 0:
            self._svg_depth -= 1
            if self._svg_depth == 0 and self._svg_start_offset is not None:
                end_pos = self.raw_html.find(">", self._abs_offset())
                if end_pos != -1:
                    self.svg_snippets.append(self.raw_html[self._svg_start_offset : end_pos + 1])
                self._svg_start_offset = None
            return

        if t in HTML_VOID_TAGS and self._svg_depth == 0:
            return
        if not self.tag_stack:
            self.tag_errors.append(f"Unexpected closing </{t}> at empty stack")
            return
        if self.tag_stack[-1] == t:
            self.tag_stack.pop()
        elif t in self.tag_stack:
            # Pop until match and record unclosed inner tags
            while self.tag_stack and self.tag_stack[-1] != t:
                unclosed = self.tag_stack.pop()
                self.tag_errors.append(f"Unclosed <{unclosed}> before </{t}>")
            if self.tag_stack and self.tag_stack[-1] == t:
                self.tag_stack.pop()
        else:
            self.tag_errors.append(f"Mismatched closing </{t}>")

    def handle_data(self, data: str) -> None:
        if self._in_style or self._in_script:
            self._buf.append(data)

    def close(self) -> None:
        super().close()
        if self._in_style and self._buf:
            self.style_blocks.append("".join(self._buf))
            self._buf = []
            self._in_style = False
        if self._in_script and self._buf:
            self.script_blocks.append("".join(self._buf))
            self._buf = []
            self._in_script = False


def _strip_js_comments(js: str) -> str:
    """Remove JS // line comments and /* */ block comments outside string literals."""
    out: list[str] = []
    i = 0
    n = len(js)
    quote: str | None = None
    escape = False
    while i < n:
        ch = js[i]
        if quote is not None:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = None
            i += 1
            continue

        if ch in ('"', "'", "`"):
            quote = ch
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and js[i + 1] == "/":
            i += 2
            while i < n and js[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and js[i + 1] == "*":
            i += 2
            while i + 1 < n and not (js[i] == "*" and js[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _MarionetteClient:
    """Pure-stdlib Marionette TCP client for headless Firefox."""

    def __init__(self, tmp_path: Path, name: str) -> None:
        self.tmp_path = tmp_path
        self.home_dir = tmp_path / f"ff_home_{name}"
        self.profile_dir = tmp_path / f"ff_profile_{name}"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.port = _find_free_port()
        self.proc: subprocess.Popen[str] | None = None
        self.sock: socket.socket | None = None
        self._msg_id = 0
        self._rx_buf = b""

    def __enter__(self) -> Self:
        user_js = (
            f'user_pref("marionette.port", {self.port});\n'
            'user_pref("marionette.enabled", true);\n'
            'user_pref("devtools.console.stdout.content", true);\n'
            'user_pref("browser.dom.window.dump.enabled", true);\n'
        )
        (self.profile_dir / "user.js").write_text(user_js, encoding="utf-8")

        env = dict(os.environ)
        env["HOME"] = str(self.home_dir)
        env["XDG_CONFIG_HOME"] = str(self.home_dir / ".config")
        env["XDG_CACHE_HOME"] = str(self.home_dir / ".cache")
        env["XDG_RUNTIME_DIR"] = str(self.home_dir / ".runtime")
        Path(env["XDG_RUNTIME_DIR"]).mkdir(parents=True, exist_ok=True)

        self.proc = subprocess.Popen(
            [
                "/usr/bin/firefox",
                "--headless",
                "--marionette",
                "--no-remote",
                "-profile",
                str(self.profile_dir),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        deadline = time.monotonic() + 20.0
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                out, err = self.proc.communicate(timeout=2)
                raise RuntimeError(
                    f"Firefox exited early (rc={self.proc.returncode}):\n{out}\n{err}"
                )
            try:
                s = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
                s.settimeout(20.0)
                self.sock = s
                greeting = self._recv_frame()
                assert "marionetteProtocol" in greeting, f"Unexpected greeting: {greeting}"
                self.command("WebDriver:NewSession", {"capabilities": {}})
                return self
            except (OSError, ConnectionRefusedError) as exc:
                last_err = exc
                time.sleep(0.15)
        raise TimeoutError(f"Timed out connecting to Firefox Marionette: {last_err}")

    def _recv_frame(self) -> Any:
        assert self.sock is not None
        while b":" not in self._rx_buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("Marionette socket closed while reading length")
            self._rx_buf += chunk
        colon = self._rx_buf.index(b":")
        length = int(self._rx_buf[:colon].decode("ascii"))
        self._rx_buf = self._rx_buf[colon + 1 :]
        while len(self._rx_buf) < length:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("Marionette socket closed while reading payload")
            self._rx_buf += chunk
        payload = self._rx_buf[:length]
        self._rx_buf = self._rx_buf[length:]
        return json.loads(payload.decode("utf-8"))

    def command(self, name: str, params: dict[str, Any] | None = None) -> Any:
        assert self.sock is not None
        self._msg_id += 1
        req_id = self._msg_id
        body = json.dumps([0, req_id, name, params or {}]).encode("utf-8")
        frame = f"{len(body)}:".encode("ascii") + body
        self.sock.sendall(frame)
        while True:
            resp = self._recv_frame()
            if isinstance(resp, list) and len(resp) >= 4 and resp[0] == 1 and resp[1] == req_id:
                err, result = resp[2], resp[3]
                if err is not None:
                    raise RuntimeError(f"Marionette error in {name}: {err}")
                return result

    def close_and_collect_logs(self) -> tuple[str, str]:
        out = ""
        err = ""
        try:
            if self.sock is not None:
                with contextlib.suppress(OSError, RuntimeError, ConnectionError, TimeoutError):
                    self.command("WebDriver:DeleteSession")
                self.sock.close()
                self.sock = None
        finally:
            if self.proc is not None:
                self.proc.terminate()
                try:
                    out, err = self.proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    out, err = self.proc.communicate(timeout=5)
        return out, err

    def __exit__(self, *_args: object) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)


def _decode_png_stats(png_bytes: bytes) -> tuple[int, int, float]:
    """Pure-stdlib PNG IHDR + IDAT decoder returning (width, height, rgb_stddev)."""
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n", "Invalid PNG signature"
    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = 0
    idat_chunks: list[bytes] = []

    while pos + 8 <= len(png_bytes):
        length, ctype = struct.unpack(">I4s", png_bytes[pos : pos + 8])
        data = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _, _, _ = struct.unpack(">IIBBBBB", data)
        elif ctype == b"IDAT":
            idat_chunks.append(data)
        elif ctype == b"IEND":
            break

    assert width > 0 and height > 0, f"Invalid PNG dimensions: {width}x{height}"
    assert bit_depth == 8 and color_type in (2, 6), (
        f"Unsupported PNG format: bit_depth={bit_depth}, color_type={color_type}"
    )

    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    raw = zlib.decompress(b"".join(idat_chunks))

    def _paeth(a: int, b: int, c: int) -> int:
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        if pa <= pb and pa <= pc:
            return a
        return b if pb <= pc else c

    prev_row = bytearray(stride)
    # Sample every 17th pixel across rows to keep pure-Python check fast (<50ms)
    samples: list[int] = []
    idx = 0
    for y in range(height):
        flt = raw[idx]
        idx += 1
        row = bytearray(raw[idx : idx + stride])
        idx += stride
        if flt == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif flt == 2:
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif flt == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif flt == 4:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth(left, up, up_left)) & 0xFF
        prev_row = row
        if y % 8 == 0:
            for x_off in range(0, stride, bpp * 16):
                samples.extend(row[x_off : x_off + 3])

    n = len(samples)
    assert n > 0
    mean = sum(samples) / n
    var = sum((v - mean) ** 2 for v in samples) / n
    return width, height, math.sqrt(var)


@pytest.mark.parametrize("filename", VISUAL_FILES)
def test_visuals_files_exist_and_nonempty(filename: str) -> None:
    path = VISUALS_DIR / filename
    assert path.is_file(), f"Missing visual HTML deliverable: {path}"
    assert path.stat().st_size > 2048, f"Visual file looks stub/empty ({path.stat().st_size} B)"


@pytest.mark.parametrize("filename", VISUAL_FILES)
def test_visuals_zero_external_network_dependencies(filename: str) -> None:
    path = VISUALS_DIR / filename
    assert path.is_file(), f"Missing visual HTML deliverable: {path}"
    html = path.read_text(encoding="utf-8")

    analyzer = _VisualHTMLAnalyzer(html)
    analyzer.feed(html)
    analyzer.close()

    assert not analyzer.external_attr_urls, (
        f"{filename} has external URL attributes: {analyzer.external_attr_urls}"
    )

    # Check CSS @import and url(...)
    for css in analyzer.style_blocks + analyzer.inline_styles:
        assert "@import" not in css.lower(), f"{filename} CSS contains @import"
        for url_val in re.findall(r"url\(\s*['\"]?([^)'\"]+)", css, flags=re.IGNORECASE):
            val = url_val.strip()
            assert not val.startswith(("http://", "https://", "//")), (
                f"{filename} CSS url() references external network asset: {val}"
            )

    # Check JS for network APIs and external URL literals outside namespace calls
    for js in analyzer.script_blocks:
        clean_js = _strip_js_comments(js)
        for api_name, api_re in FORBIDDEN_JS_API_PATTERNS:
            assert not api_re.search(clean_js), (
                f"{filename} JS references forbidden network API {api_name}"
            )

        # Mask out valid createElementNS / setAttributeNS namespace strings
        masked_js = NS_CALL_RE.sub(
            lambda m: m.group(0).replace(m.group(2), "__ALLOWED_XML_NS__")
            if m.group(2) in ALLOWED_XML_NS
            else m.group(0),
            clean_js,
        )
        for url_match in re.findall(r"""['"`]((?:https?:)?//[^'"`\s]+)['"`]""", masked_js):
            raise AssertionError(
                f"{filename} JS contains non-namespace external URL literal: {url_match}"
            )
        for raw_url in re.findall(r"""https?://[^\s'"`<>)]+""", masked_js):
            raise AssertionError(
                f"{filename} JS contains non-namespace external URL: {raw_url}"
            )


@pytest.mark.parametrize("filename", VISUAL_FILES)
def test_visuals_wellformed_html_svg_and_domain_content(filename: str) -> None:
    path = VISUALS_DIR / filename
    assert path.is_file(), f"Missing visual HTML deliverable: {path}"
    html = path.read_text(encoding="utf-8")

    analyzer = _VisualHTMLAnalyzer(html)
    analyzer.feed(html)
    analyzer.close()

    assert analyzer.has_title, f"{filename} missing <title>"
    assert analyzer.has_utf8_meta, f"{filename} missing <meta charset='utf-8'>"
    assert analyzer.style_blocks, f"{filename} must embed inline <style>"
    assert analyzer.script_blocks, f"{filename} must embed inline <script>"
    assert (analyzer.svg_count + analyzer.canvas_count) >= 1, (
        f"{filename} must contain at least one <svg> or <canvas>"
    )
    assert not analyzer.tag_errors, f"{filename} HTML tag errors: {analyzer.tag_errors[:5]}"
    assert not analyzer.tag_stack, f"{filename} unclosed HTML/SVG tags at EOF: {analyzer.tag_stack}"
    assert analyzer._svg_depth == 0, (
        f"{filename} unclosed <svg> tag at EOF (depth={analyzer._svg_depth})"
    )
    assert len(analyzer.svg_snippets) == analyzer.top_open_svg_count, (
        f"{filename} parsed {len(analyzer.svg_snippets)} <svg> snippets but saw "
        f"{analyzer.top_open_svg_count} non-self-closing <svg> elements"
    )

    # Validate each extracted <svg> subtree parses cleanly with xml.etree.ElementTree
    for idx, svg in enumerate(analyzer.svg_snippets):
        try:
            ET.fromstring(svg)
        except ET.ParseError as exc:
            raise AssertionError(f"{filename} <svg> #{idx} invalid XML: {exc}") from exc

    lower = html.lower()
    if filename == "explainer_isolation_architecture.html":
        assert "devcontainer" in lower or "avgrs_workspace" in lower
        assert "pretooluse" in lower or "pre_tool_guard" in lower
        assert "worktree" in lower
        assert "hidden_benchmark" in lower or "daemon" in lower
    elif filename == "explainer_research_loop.html":
        for stage in (
            "orchestrator",
            "researcher",
            "worker",
            "stop",
            "verifier",
            "daemon",
            "synthesizer",
        ):
            assert stage in lower, f"{filename} missing pipeline stage keyword {stage!r}"
    else:
        # LARP dashboards
        assert "split-mnist" in lower or "split-cifar" in lower
        assert any(k in lower for k in ("ewc", "replay", "lora"))
        assert "3080" in lower
        assert "worktree" in lower or "jail" in lower


@pytest.mark.parametrize("filename", VISUAL_FILES)
def test_visuals_headless_firefox_marionette_render(
    filename: str,
    tmp_path: Path,
) -> None:
    path = VISUALS_DIR / filename
    assert path.is_file(), f"Missing visual HTML deliverable: {path}"
    assert Path("/usr/bin/firefox").is_file(), "Missing /usr/bin/firefox"

    stem = path.stem
    client = _MarionetteClient(tmp_path, stem)
    with client:
        client.command("WebDriver:SetWindowRect", {"width": 1440, "height": 900})
        client.command("WebDriver:Navigate", {"url": path.resolve().as_uri()})

        # Wait for document.readyState === "complete"
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            res = client.command(
                "WebDriver:ExecuteScript",
                {"script": "return document.readyState;", "args": []},
            )
            if res.get("value") == "complete":
                break
            time.sleep(0.1)
        time.sleep(0.4)

        # Install runtime error hooks & exercise interactive controls safely
        probe_script = """
        window.__avgrsErrors = [];
        window.addEventListener('error', (e) => {
            window.__avgrsErrors.push(String(e.message || e.error || 'error'));
        });
        window.addEventListener('unhandledrejection', (e) => {
            window.__avgrsErrors.push(String(e.reason || 'unhandledrejection'));
        });
        const origErr = console.error.bind(console);
        console.error = (...args) => {
            window.__avgrsErrors.push(args.map(String).join(' '));
            origErr(...args);
        };
        const controls = Array.from(document.querySelectorAll(
            'button, [role="button"], .tab, [data-step], [data-vector], input[type="range"]'
        )).slice(0, 12);
        for (const el of controls) {
            try {
                if (el.tagName === 'INPUT' && el.type === 'range') {
                    el.value = el.max || el.value;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                } else if (typeof el.click === 'function') {
                    el.click();
                } else {
                    el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
                }
            } catch (err) {
                window.__avgrsErrors.push('interaction:' + String(err));
            }
        }
        return true;
        """
        client.command("WebDriver:ExecuteScript", {"script": probe_script, "args": []})
        time.sleep(0.15)

        layout_res = client.command(
            "WebDriver:ExecuteScript",
            {
                "script": """
                const errs = window.__avgrsErrors || [];
                const svgs = Array.from(document.querySelectorAll('svg'));
                const canvases = Array.from(document.querySelectorAll('canvas'));
                const visibleVisuals = [...svgs, ...canvases].filter((el) => {
                    const st = getComputedStyle(el);
                    return st.display !== 'none' && st.visibility !== 'hidden';
                });
                const rects = visibleVisuals.map((el) => {
                    const r = el.getBoundingClientRect();
                    return {tag: el.tagName.toLowerCase(), w: r.width, h: r.height};
                });
                return {
                    title: document.title,
                    scrollWidth: document.documentElement.scrollWidth,
                    clientWidth: document.documentElement.clientWidth,
                    innerWidth: window.innerWidth,
                    errors: errs,
                    visibleCount: visibleVisuals.length,
                    rects: rects,
                };
                """,
                "args": [],
            },
        )["value"]

        shot_b64 = client.command("WebDriver:TakeScreenshot", {"full": True})["value"]
        ff_stdout, ff_stderr = client.close_and_collect_logs()

    # Check Firefox stdout/stderr for content JS errors (ignoring offline Mozilla RSLoader noise)
    stderr_js_errors = [
        line
        for line in ff_stderr.splitlines()
        if "JavaScript error:" in line and "resource://" not in line
    ]
    stdout_console_errors = [
        line
        for line in ff_stdout.splitlines()
        if "console.error:" in line
        and "RSLoader" not in line
        and "resource://" not in line
    ]
    assert not stderr_js_errors, f"{filename} Firefox JS errors:\n" + "\n".join(stderr_js_errors)
    assert not stdout_console_errors, (
        f"{filename} Firefox console.error:\n" + "\n".join(stdout_console_errors)
    )
    assert layout_res["errors"] == [], f"{filename} runtime JS errors: {layout_res['errors']}"

    # Viewport horizontal overflow check
    assert layout_res["scrollWidth"] <= layout_res["innerWidth"], (
        f"{filename} horizontal overflow at 1440x900: "
        f"scrollWidth={layout_res['scrollWidth']} > innerWidth={layout_res['innerWidth']}"
    )

    # SVG / Canvas non-zero dimension check
    assert layout_res["visibleCount"] >= 1, f"{filename} rendered 0 visible SVG/canvas elements"
    zero_sized = [r for r in layout_res["rects"] if r["w"] <= 0 or r["h"] <= 0]
    assert not zero_sized, f"{filename} has zero-sized visible SVG/canvas elements: {zero_sized}"

    # PNG export & non-blank pixel variance check
    png_bytes = base64.b64decode(shot_b64)
    out_dir_env = os.environ.get("AVGRS_SCREENSHOT_DIR", "").strip()
    out_dir = Path(out_dir_env) if out_dir_env else tmp_path
    out_dir.mkdir(parents=True, exist_ok=True)
    png_path = out_dir / f"{stem}.png"
    png_path.write_bytes(png_bytes)

    assert len(png_bytes) > 10_000, f"{filename} screenshot too small ({len(png_bytes)} bytes)"
    w, h, stddev = _decode_png_stats(png_bytes)
    expected_min_w = min(1440, int(layout_res["clientWidth"]))
    assert w >= expected_min_w and h >= 900, (
        f"{filename} screenshot dimensions too small: {w}x{h} (expected >= {expected_min_w}x900)"
    )
    assert stddev > 1.0, f"{filename} rendered blank/uniform screenshot (stddev={stddev:.3f})"
