"""Non-PDF HTML page fetcher with SSRF validation, HTML stripping, and read-through cache."""

from __future__ import annotations

import argparse
import codecs
import hashlib
import ipaddress
import json
import math
import re
import socket
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

_TOOLS_PARENT = Path(__file__).resolve().parent.parent
if str(_TOOLS_PARENT) not in sys.path:
    sys.path.insert(0, str(_TOOLS_PARENT))

from tools import db_cli  # noqa: E402
from tools._common import load_config, resolve_path, resolve_workspace_root  # noqa: E402

MAX_URLS_PER_CALL = 10
DEFAULT_MAX_CHARS = 50_000
MAX_HTML_BYTES = 5 * 1024 * 1024
DEFAULT_TIMEOUT_SEC = 20.0

DEFAULT_ACCEPT_HEADER = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
DEFAULT_USER_AGENT = "AVGRS-HtmlFetch/1.0"
MAX_REDIRECTS = 5

_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "iframe"})
_BLOCK_TAGS = frozenset({
    "p", "div", "section", "article", "main",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "li", "tr", "td", "th", "br", "hr",
    "pre", "blockquote", "dt", "dd", "header", "footer",
})
_VOID_BLOCK_TAGS = frozenset({"br", "hr"})

_ALLOWED_APP_MIME_TYPES = frozenset({
    "application/xhtml+xml",
    "application/xml",
    "application/atom+xml",
    "application/rss+xml",
})


class _RedirectToPdfError(ValueError):
    """Internal signal raised when an HTTP redirect targets a likely PDF URL."""

    def __init__(self, target_url: str) -> None:
        super().__init__(f"Redirected to likely PDF URL: {target_url}")
        self.target_url = target_url


class _HtmlTextExtractor(HTMLParser):
    """Stdlib HTMLParser extracting page title and block-separated text with Markdown links."""

    def __init__(self, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url.strip()
        self._base_locked = False
        self._skip_stack: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._captured_title = ""
        self._text_parts: list[str] = []
        self._pre_depth = 0
        self._link_depth = 0
        self._link_href: str | None = None
        self._link_parts: list[str] = []
        self._link_had_block = False

    def _resolve_link_href(self, raw_href: str) -> str | None:
        href = raw_href.strip()
        if not href or href.startswith("#"):
            return None
        parsed_raw = urlsplit(href)
        if parsed_raw.scheme and parsed_raw.scheme.lower() not in ("http", "https"):
            return None
        if self._base_url:
            resolved = urljoin(self._base_url, href)
            parsed = urlsplit(resolved)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                return None
            base_parsed = urlsplit(self._base_url)
            if parsed[:4] == base_parsed[:4] and parsed.fragment:
                return None
            return resolved
        return href

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in _SKIP_TAGS:
            self._skip_stack.append(tag_l)
            return
        if self._skip_stack:
            return
        if tag_l == "base" and not self._base_locked:
            base_href = next((v for k, v in attrs if k.lower() == "href" and v), "")
            candidate = base_href.strip()
            if candidate:
                resolved_base = urljoin(self._base_url, candidate) if self._base_url else candidate
                if urlsplit(resolved_base).scheme.lower() in ("http", "https"):
                    self._base_url = resolved_base
                    self._base_locked = True
            return
        if tag_l == "title":
            if not self._captured_title:
                self._in_title = True
            return
        if self._in_title and tag_l in {"head", "body", "h1", "p", "div"}:
            self._finalize_title()
        if tag_l == "a":
            if self._link_depth > 0:
                self._link_depth += 1
                return
            raw_href = next((v for k, v in attrs if k.lower() == "href" and v), "")
            self._link_href = self._resolve_link_href(raw_href)
            self._link_parts = []
            self._link_had_block = False
            self._link_depth = 1
            return
        if tag_l == "pre":
            self._pre_depth += 1
        if tag_l in _BLOCK_TAGS:
            if self._link_depth > 0:
                self._link_had_block = True
                self._link_parts.append(" ")
            else:
                self._text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _SKIP_TAGS:
            for idx in range(len(self._skip_stack) - 1, -1, -1):
                if self._skip_stack[idx] == tag_l:
                    del self._skip_stack[idx:]
                    break
            return
        if self._skip_stack:
            return
        if tag_l == "title" or (tag_l == "head" and self._in_title):
            self._finalize_title()
            return
        if tag_l == "a" and self._link_depth > 0:
            self._link_depth -= 1
            if self._link_depth == 0:
                self._finalize_link()
            return
        if tag_l == "pre" and self._pre_depth > 0:
            self._pre_depth -= 1
        if tag_l in _BLOCK_TAGS and tag_l not in _VOID_BLOCK_TAGS:
            if self._link_depth > 0:
                self._link_had_block = True
                self._link_parts.append(" ")
            else:
                self._text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not data or self._skip_stack:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._pre_depth > 0:
            cleaned = data.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
        else:
            cleaned = re.sub(r"[ \t\r\n\f\v\xa0]+", " ", data)
        if self._link_depth > 0:
            self._link_parts.append(cleaned)
        else:
            self._text_parts.append(cleaned)

    def _finalize_link(self) -> None:
        raw_inner = "".join(self._link_parts)
        leading_space = " " if raw_inner[:1].isspace() else ""
        trailing_space = " " if raw_inner[-1:].isspace() else ""
        label = " ".join(raw_inner.split())
        if self._link_had_block:
            self._text_parts.append("\n")
        if label:
            if self._link_href and self._link_href != label:
                self._text_parts.append(f"{leading_space}[{label}]({self._link_href}){trailing_space}")
            else:
                self._text_parts.append(f"{leading_space}{label}{trailing_space}")
        if self._link_had_block:
            self._text_parts.append("\n")
        self._link_href = None
        self._link_parts.clear()
        self._link_had_block = False
        self._link_depth = 0

    def _finalize_title(self) -> None:
        if not self._in_title:
            return
        self._in_title = False
        candidate = " ".join("".join(self._title_parts).split())
        if candidate and not self._captured_title:
            self._captured_title = candidate
        self._title_parts.clear()

    def result(self) -> tuple[str, str]:
        self._finalize_title()
        if self._link_depth > 0:
            self._finalize_link()
        lines: list[str] = []
        prev_blank = True
        for raw_line in "".join(self._text_parts).splitlines():
            line = raw_line.strip()
            if not line:
                if not prev_blank:
                    lines.append("")
                    prev_blank = True
            else:
                lines.append(line)
                prev_blank = False
        while lines and not lines[-1]:
            lines.pop()
        return self._captured_title, "\n".join(lines)


def strip_html_tags(raw_html: str, *, base_url: str = "") -> tuple[str, str]:
    """Extract (title, plain_text) from raw HTML, preserving non-fragment links as Markdown."""
    parser = _HtmlTextExtractor(base_url=base_url)
    parser.feed(raw_html)
    parser.close()
    return parser.result()


def is_likely_pdf_url(url: str) -> bool:
    """Return True if the URL path ends with .pdf or targets arXiv /pdf/<id>."""
    raw = url.strip()
    if not raw:
        return False
    parts = urlsplit(raw)
    path = parts.path or ""
    if path.lower().endswith(".pdf"):
        return True
    host = (parts.hostname or "").rstrip(".").lower()
    if host == "arxiv.org" or host.endswith(".arxiv.org"):
        if path.lower().startswith("/pdf/") and path[5:].strip("/"):
            return True
    return False


def suggest_arxiv_html_url(url: str) -> str | None:
    """Return https://arxiv.org/html/<id> for arXiv /pdf/<id> or /abs/<id> URLs."""
    raw = url.strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    host = (parts.hostname or "").rstrip(".").lower()
    if not (host == "arxiv.org" or host.endswith(".arxiv.org")):
        return None
    match = re.match(r"^/(?:pdf|abs)/(.+?)/?$", parts.path or "", re.IGNORECASE)
    if not match:
        return None
    paper_id = match.group(1).strip("/")
    if paper_id.lower().endswith(".pdf"):
        paper_id = paper_id[:-4]
    if not paper_id:
        return None
    return f"https://arxiv.org/html/{paper_id}"


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True for private, loopback, link-local, multicast, reserved, or unspecified IPs."""
    targets: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        targets.append(ip_obj.ipv4_mapped)
    for addr in targets:
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
            or not addr.is_global
        ):
            return True
    return False


def _validate_resolved_dns(host: str, port: int) -> None:
    """Resolve host via socket.getaddrinfo and block any non-public target IP."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError(f"DNS resolution returned no addresses for {host}")
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_text = str(sockaddr[0]).split("%", 1)[0]
        ip_obj = ipaddress.ip_address(ip_text)
        if _is_blocked_ip(ip_obj):
            raise ValueError(f"Blocked non-public resolved IP {ip_text} for host {host}")


def validate_fetch_url(
    url: str,
    *,
    allow_private: bool = False,
    resolve_dns: bool = False,
) -> str:
    """Validate URL scheme, host, absence of userinfo, and SSRF IP/hostname rules."""
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    raw = url.strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid or empty URL")

    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme {parts.scheme!r}; expected http or https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("URL must not contain credentials (userinfo)")

    host = parts.hostname
    if not host:
        raise ValueError("URL must contain a non-empty host")

    port = parts.port
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"Invalid port {port} in URL")
    effective_port = port if port is not None else (443 if scheme == "https" else 80)

    host_clean = host.rstrip(".").lower()
    if not host_clean:
        raise ValueError("URL must contain a valid host")

    if not allow_private:
        if (
            host_clean == "localhost"
            or host_clean.endswith(".localhost")
            or host_clean.endswith(".local")
            or host_clean.endswith(".internal")
            or host_clean in ("local", "internal")
        ):
            raise ValueError(f"Blocked private/internal hostname: {host}")

        host_no_zone = host_clean.split("%", 1)[0]
        try:
            literal_ip = ipaddress.ip_address(host_no_zone)
        except ValueError:
            literal_ip = None

        if literal_ip is not None:
            if _is_blocked_ip(literal_ip):
                raise ValueError(f"Blocked non-public IP literal: {host}")
        else:
            if "%" in host_clean or host_clean.isdigit():
                raise ValueError(f"Blocked invalid or numeric host: {host}")

        if resolve_dns:
            _validate_resolved_dns(host_no_zone, effective_port)

    return raw


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that re-validates scheme, SSRF rules, DNS, and PDF paths."""

    def __init__(self, *, allow_private: bool, max_redirects: int = MAX_REDIRECTS) -> None:
        self.allow_private = allow_private
        self.max_redirects = max_redirects
        self.redirect_count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.redirect_count += 1
        if self.redirect_count > self.max_redirects:
            raise ValueError(f"Exceeded maximum redirect limit ({self.max_redirects})")
        validated = validate_fetch_url(
            newurl,
            allow_private=self.allow_private,
            resolve_dns=True,
        )
        if is_likely_pdf_url(validated):
            raise _RedirectToPdfError(validated)
        new_req = super().redirect_request(req, fp, code, msg, headers, validated)
        if new_req is not None:
            new_req.add_unredirected_header("Accept", DEFAULT_ACCEPT_HEADER)
            new_req.add_unredirected_header("User-Agent", DEFAULT_USER_AGENT)
        return new_req


def _live_fetch(url: str, timeout: float, *, allow_private: bool) -> tuple[int, str, str, bytes]:
    validate_fetch_url(url, allow_private=allow_private, resolve_dns=True)
    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_private=allow_private))
    request = urllib.request.Request(
        url,
        headers={
            "Accept": DEFAULT_ACCEPT_HEADER,
            "User-Agent": DEFAULT_USER_AGENT,
        },
        method="GET",
    )
    try:
        with closing(opener.open(request, timeout=timeout)) as response:
            status_code = int(getattr(response, "status", response.getcode() or 200))
            final_url = str(response.geturl() or url)
            content_type = str(response.headers.get("Content-Type") or "")
            content_len = response.headers.get("Content-Length")
            if content_len is not None:
                try:
                    if int(content_len) > MAX_HTML_BYTES:
                        raise ValueError(f"Response Content-Length exceeds {MAX_HTML_BYTES} bytes")
                except ValueError as exc:
                    if "exceeds" in str(exc):
                        raise
            raw_bytes = response.read(MAX_HTML_BYTES + 1)
            if len(raw_bytes) > MAX_HTML_BYTES:
                raise ValueError(f"Response body exceeded maximum size of {MAX_HTML_BYTES} bytes")
            return status_code, final_url, content_type, raw_bytes
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise RuntimeError(f"HTTP {code} fetching {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error fetching {url}: {exc.reason}") from exc


def _coerce_fetcher_response(
    response: Any,
    default_url: str,
) -> tuple[int, str, str, bytes]:
    if isinstance(response, dict):
        status_code = int(response.get("status_code", 200))
        final_url = str(response.get("final_url") or default_url)
        content_type = str(response.get("content_type") or "")
        raw_payload = response.get("raw_bytes", b"")
    elif isinstance(response, (tuple, list)) and len(response) == 4:
        status_raw, final_raw, ct_raw, raw_payload = response
        status_code = int(status_raw)
        final_url = str(final_raw or default_url)
        content_type = str(ct_raw or "")
    else:
        raise ValueError("Custom fetcher must return (status_code, final_url, content_type, raw_bytes) or dict")

    if isinstance(raw_payload, bytes):
        raw_bytes = raw_payload
    elif isinstance(raw_payload, bytearray):
        raw_bytes = bytes(raw_payload)
    elif isinstance(raw_payload, str):
        raw_bytes = raw_payload.encode("utf-8")
    else:
        raise ValueError("Response raw_bytes must be bytes or str")

    if len(raw_bytes) > MAX_HTML_BYTES:
        raise ValueError(f"Response body exceeded maximum size of {MAX_HTML_BYTES} bytes")
    return status_code, final_url, content_type, raw_bytes


def _is_non_html_response(content_type: str, raw_bytes: bytes) -> bool:
    if raw_bytes[:32].lstrip().startswith(b"%PDF-"):
        return True
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type:
        if "pdf" in media_type:
            return True
        if media_type.startswith("text/"):
            return False
        if media_type in _ALLOWED_APP_MIME_TYPES:
            return False
        if media_type.startswith("application/") and media_type.endswith("+xml"):
            return False
        return True
    return b"\x00" in raw_bytes[:1024]


def _extract_charset(content_type: str, raw_bytes: bytes) -> str | None:
    if content_type:
        match = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", content_type, re.IGNORECASE)
        if match:
            return match.group(1)
    head = raw_bytes[:4096].decode("ascii", errors="ignore")
    meta_match = re.search(r"<meta[^>]+charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", head, re.IGNORECASE)
    if meta_match:
        return meta_match.group(1)
    return None


def _decode_html_bytes(raw_bytes: bytes, content_type: str = "") -> str:
    charset = _extract_charset(content_type, raw_bytes)
    if charset:
        try:
            codecs.lookup(charset)
            return raw_bytes.decode(charset, errors="replace").lstrip("\ufeff")
        except LookupError:
            pass
    try:
        return raw_bytes.decode("utf-8").lstrip("\ufeff")
    except UnicodeDecodeError:
        return raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")


def _truncate_text(plain_text: str, max_chars: int) -> tuple[str, int, bool]:
    full_len = len(plain_text)
    if full_len > max_chars:
        return plain_text[:max_chars] + "\n[Truncated]", full_len, True
    return plain_text, full_len, False


def _pdf_skip_payload(
    clean_url: str,
    norm_url: str,
    *,
    final_url: str | None = None,
) -> dict[str, Any]:
    suggested = suggest_arxiv_html_url(final_url or clean_url) or suggest_arxiv_html_url(clean_url)
    explanation = (
        "URL appears to point to a PDF; html_fetch is only for non-PDF HTML pages "
        "(skip .pdf URLs and prefer HTML endpoints)."
    )
    if suggested:
        explanation += f" Use {suggested} instead."
    out: dict[str, Any] = {
        "url": clean_url,
        "normalized_url": norm_url,
        "ok": False,
        "skipped_reason": "likely_pdf",
        "error": explanation,
    }
    if final_url is not None:
        out["final_url"] = final_url
    if suggested:
        out["suggested_html_url"] = suggested
    return out


def _write_atomic_bytes(target_path: Path, raw_bytes: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=target_path.parent,
        prefix=".tmp_html_",
        suffix=".html",
        delete=False,
    ) as handle:
        tmp_path = Path(handle.name)
        handle.write(raw_bytes)
    try:
        tmp_path.replace(target_path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def fetch_html_url(
    url: str,
    *,
    workspace_root: str | Path | None = None,
    db_path: str | Path | None = None,
    cache_dir: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    force_refresh: bool = False,
    fetcher: Callable[[str, float], Any] | None = None,
    allow_private: bool = False,
) -> dict[str, Any]:
    """Fetch a single non-PDF HTML URL via read-through SQLite and disk cache."""
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise ValueError("max_chars must be a positive integer")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a finite positive number")

    clean_url = validate_fetch_url(url, allow_private=allow_private, resolve_dns=False)
    norm_url = db_cli.normalize_cache_url(clean_url)

    if is_likely_pdf_url(clean_url):
        return _pdf_skip_payload(clean_url, norm_url)

    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    resolved_db_path = Path(db_path).resolve() if db_path is not None else resolve_path(cfg, "db_path")
    resolved_cache_dir = (
        Path(cache_dir).resolve()
        if cache_dir is not None
        else resolve_path(cfg, "html_cache_dir")
    )

    if not force_refresh:
        entry = db_cli.get_cached_html(
            clean_url,
            db_path=resolved_db_path,
            workspace_root=ws_root,
        )
        if entry is not None:
            recorded_path = Path(str(entry["html_path"]))
            local_file = recorded_path if recorded_path.is_absolute() else (ws_root / recorded_path)
            if local_file.is_file():
                raw_bytes = local_file.read_bytes()
                content_type = str(entry.get("content_type") or "")
                raw_html = _decode_html_bytes(raw_bytes, content_type)
                final_url_cached = str(entry.get("final_url") or clean_url)
                parsed_title, plain_text = strip_html_tags(raw_html, base_url=final_url_cached)
                title = parsed_title or str(entry.get("title") or "")
                text_out, full_len, truncated = _truncate_text(plain_text, max_chars)
                return {
                    "url": clean_url,
                    "normalized_url": norm_url,
                    "final_url": final_url_cached,
                    "ok": True,
                    "cached": True,
                    "title": title,
                    "content_type": content_type,
                    "html_path": str(entry["html_path"]),
                    "text": text_out,
                    "text_length": full_len,
                    "truncated": truncated,
                }

    if fetcher is not None:
        status_code, final_url, content_type, raw_bytes = _coerce_fetcher_response(
            fetcher(clean_url, timeout),
            clean_url,
        )
        final_url = validate_fetch_url(final_url, allow_private=allow_private, resolve_dns=False)
        if is_likely_pdf_url(final_url):
            return _pdf_skip_payload(clean_url, norm_url, final_url=final_url)
    else:
        try:
            status_code, final_url, content_type, raw_bytes = _live_fetch(
                clean_url,
                timeout,
                allow_private=allow_private,
            )
        except _RedirectToPdfError as exc:
            return _pdf_skip_payload(clean_url, norm_url, final_url=exc.target_url)

    if status_code >= 400:
        raise RuntimeError(f"HTTP {status_code} fetching {clean_url}")

    if _is_non_html_response(content_type, raw_bytes):
        suggested = suggest_arxiv_html_url(final_url) or suggest_arxiv_html_url(clean_url)
        explanation = (
            f"Response is non-HTML content (Content-Type={content_type or 'unknown'}); "
            "html_fetch only supports non-PDF HTML pages."
        )
        if suggested:
            explanation += f" Use {suggested} instead."
        out: dict[str, Any] = {
            "url": clean_url,
            "normalized_url": norm_url,
            "final_url": final_url,
            "ok": False,
            "skipped_reason": "non_html_content",
            "content_type": content_type,
            "error": explanation,
        }
        if suggested:
            out["suggested_html_url"] = suggested
        return out

    cache_filename = f"{hashlib.sha256(norm_url.encode('utf-8')).hexdigest()[:24]}.html"
    target_path = resolved_cache_dir / cache_filename
    _write_atomic_bytes(target_path, raw_bytes)

    try:
        stored_html_path = target_path.resolve().relative_to(ws_root.resolve()).as_posix()
    except ValueError:
        stored_html_path = str(target_path.resolve())

    raw_html = _decode_html_bytes(raw_bytes, content_type)
    title, plain_text = strip_html_tags(raw_html, base_url=final_url)
    text_out, full_len, truncated = _truncate_text(plain_text, max_chars)
    content_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    db_cli.put_cached_html(
        clean_url,
        stored_html_path,
        content_sha256,
        normalized_url=norm_url,
        final_url=final_url,
        title=title,
        content_type=content_type,
        text_length=full_len,
        db_path=resolved_db_path,
        workspace_root=ws_root,
    )

    return {
        "url": clean_url,
        "normalized_url": norm_url,
        "final_url": final_url,
        "ok": True,
        "cached": False,
        "title": title,
        "content_type": content_type,
        "html_path": stored_html_path,
        "text": text_out,
        "text_length": full_len,
        "truncated": truncated,
    }


def fetch_html_urls(
    urls: list[str],
    *,
    workspace_root: str | Path | None = None,
    db_path: str | Path | None = None,
    cache_dir: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    force_refresh: bool = False,
    fetcher: Callable[[str, float], Any] | None = None,
    allow_private: bool = False,
) -> dict[str, Any]:
    """Fetch 1..MAX_URLS_PER_CALL HTML pages with order-preserving deduplication and error isolation."""
    if not isinstance(urls, (list, tuple)) or not all(isinstance(u, str) for u in urls):
        raise ValueError("urls must be a list of strings")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise ValueError("max_chars must be a positive integer")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a finite positive number")

    deduped = list(dict.fromkeys(u.strip() for u in urls if u.strip()))
    if not 1 <= len(deduped) <= MAX_URLS_PER_CALL:
        raise ValueError(f"Expected 1 to {MAX_URLS_PER_CALL} non-empty URLs, got {len(deduped)}")

    results: list[dict[str, Any]] = []
    for item_url in deduped:
        try:
            res = fetch_html_url(
                item_url,
                workspace_root=workspace_root,
                db_path=db_path,
                cache_dir=cache_dir,
                max_chars=max_chars,
                timeout=timeout,
                force_refresh=force_refresh,
                fetcher=fetcher,
                allow_private=allow_private,
            )
        except Exception as exc:
            res = {
                "url": item_url,
                "ok": False,
                "error": str(exc),
            }
        results.append(res)

    return {
        "count": len(results),
        "results": results,
        "note": (
            "HTML reader only: skip .pdf URLs; prefer HTML endpoints such as "
            "https://arxiv.org/html/<id>, PMC HTML, or web documentation pages."
        ),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch non-PDF HTML pages via AVGRS read-through SQLite and disk cache."
    )
    parser.add_argument("--workspace", help="Override avgrs_workspace root path")
    parser.add_argument("--db", help="Override SQLite DB file path")
    parser.add_argument("--cache-dir", help="Override HTML cache directory path")
    parser.add_argument(
        "--url",
        dest="flag_urls",
        action="append",
        default=[],
        help="Target URL to fetch (repeatable)",
    )
    parser.add_argument("urls", nargs="*", help="Optional positional target URLs")
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC)
    parser.add_argument("--force-refresh", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    all_urls = [*args.flag_urls, *args.urls]
    try:
        result = fetch_html_urls(
            all_urls,
            workspace_root=args.workspace,
            db_path=args.db,
            cache_dir=args.cache_dir,
            max_chars=args.max_chars,
            timeout=args.timeout,
            force_refresh=args.force_refresh,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
