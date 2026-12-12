"""URL fetching and HTML-to-Markdown cleaning for ``sniper.py web``."""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import warnings
from html.parser import HTMLParser

MAX_BYTES = 3 * 1024 * 1024
JINA_READER = "https://r.jina.ai/"
USER_AGENT = "claude-token-floor"
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")


class WebError(Exception):
    """The URL was refused or could not be turned into text."""


# --------------------------------------------------------------------------- #
# URL policy
# --------------------------------------------------------------------------- #


def _proxied() -> bool:
    return any(os.environ.get(name) for name in ("HTTPS_PROXY", "https_proxy",
                                                 "HTTP_PROXY", "http_proxy"))


def is_public_host(host: str) -> bool:
    """True when ``host`` is not loopback, private, link-local or otherwise internal."""
    host = host.strip("[]").rstrip(".").lower()
    if not host or host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        # Behind an egress proxy the proxy resolves names; without one the
        # fetch itself will fail with a clear error.
        return True
    return all(ipaddress.ip_address(info[4][0].split("%")[0]).is_global for info in infos)


def check_url(url: str, allow_private: bool = False) -> urllib.parse.SplitResult:
    """Validate ``url`` against the fetch policy and return its parts."""
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme not in ("http", "https"):
        raise WebError(f"refused: only http(s) URLs are fetched, got {parts.scheme or 'no scheme'!r}")
    if not parts.hostname:
        raise WebError("refused: URL has no host")
    if parts.username or parts.password:
        raise WebError("refused: URL carries credentials")
    if not allow_private and not is_public_host(parts.hostname):
        raise WebError(f"refused: {parts.hostname} is a private or local address "
                       "(pass --allow-private to fetch it)")
    return parts


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    """Applies the URL policy to every redirect hop."""

    def __init__(self, allow_private: bool):
        self._allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl, self._allow_private)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _get(url: str, timeout: float, allow_private: bool, headers: dict[str, str]) -> tuple[str, str]:
    """GET ``url``; returns ``(content_type, text)`` capped at ``MAX_BYTES``."""
    opener = urllib.request.build_opener(_CheckedRedirects(allow_private))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
    try:
        with opener.open(request, timeout=timeout) as response:
            content_type = response.headers.get_content_type()
            charset = response.headers.get_content_charset() or "utf-8"
            data = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise WebError(f"HTTP {exc.code} from {urllib.parse.urlsplit(url).hostname}") from exc
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise WebError(f"cannot reach {urllib.parse.urlsplit(url).hostname}: {reason}") from exc
    try:
        return content_type, data[:MAX_BYTES].decode(charset, "replace")
    except LookupError:
        return content_type, data[:MAX_BYTES].decode("utf-8", "replace")


# --------------------------------------------------------------------------- #
# HTML -> Markdown
# --------------------------------------------------------------------------- #

_SKIP = {"script", "style", "noscript", "nav", "header", "footer", "aside", "form",
         "svg", "iframe", "template", "button", "select", "menu", "dialog", "head"}
_SKIP_ROLES = {"navigation", "banner", "contentinfo", "search", "complementary"}
_BLOCKS = {"p", "div", "section", "article", "main", "li", "tr", "blockquote", "table",
           "ul", "ol", "dl", "dt", "dd", "figcaption", "h1", "h2", "h3", "h4", "h5", "h6",
           "pre", "br", "hr"}
_VOID = {"br", "hr", "img", "input", "meta", "link", "source", "wbr", "area", "base",
         "col", "embed", "track", "param"}


class _Markdown(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.blocks: list[tuple[bool, str]] = []  # (inside main/article, text)
        self._buffer: list[str] = []
        self._prefix = ""
        self._skip: list[str] = []
        self._focus = 0
        self._pre = 0
        self._in_title = False

    def _flush(self) -> None:
        text = "".join(self._buffer)
        self._buffer = []
        if self._pre:
            text = text.strip("\n")
            if text:
                self.blocks.append((self._focus > 0, f"```\n{text}\n```"))
            return
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            self.blocks.append((self._focus > 0, self._prefix + text))
        self._prefix = ""

    def handle_starttag(self, tag, attrs):
        if tag == "title" and not self.title and "svg" not in self._skip:
            self._in_title = True
        if self._skip:
            if tag not in _VOID:
                self._skip.append(tag)
            return
        attributes = dict(attrs)
        hidden = attributes.get("aria-hidden") == "true" or "hidden" in attributes
        if tag in _SKIP or hidden or attributes.get("role") in _SKIP_ROLES:
            if tag not in _VOID:
                self._flush()
                self._skip.append(tag)
            return
        if tag in _BLOCKS:
            self._flush()
        if tag in ("main", "article"):
            self._focus += 1
        elif tag == "pre":
            self._pre += 1
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._prefix = "#" * int(tag[1]) + " "
        elif tag == "li":
            self._prefix = "- "
        elif tag == "blockquote":
            self._prefix = "> "
        elif tag in ("td", "th") and self._buffer:
            self._buffer.append(" | ")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if self._skip:
            if tag in self._skip:
                while self._skip.pop() != tag:
                    pass
            return
        if tag in _BLOCKS:
            self._flush()
        if tag in ("main", "article"):
            self._focus = max(0, self._focus - 1)
        elif tag == "pre":
            self._pre = max(0, self._pre - 1)

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self._buffer.append(data)


def html_to_markdown(html: str) -> tuple[str, str]:
    """Standard-library extraction; returns ``(title, markdown)``.

    Scripts, styles, navigation, headers, footers, forms and hidden elements
    are dropped. When the page has ``<main>`` or ``<article>`` only their
    content is kept.
    """
    parser = _Markdown()
    parser.feed(html)
    parser.close()
    parser._flush()
    focused = [text for inside, text in parser.blocks if inside]
    blocks = focused if sum(map(len, focused)) >= 200 else [t for _, t in parser.blocks]
    markdown = "\n\n".join(blocks).replace("\u00b6", "")
    return re.sub(r"\s+", " ", parser.title).strip(), markdown


def extract(html: str) -> tuple[str, str, str]:
    """Clean ``html``; returns ``(title, markdown, extractor_name)``."""
    title, fallback = html_to_markdown(html)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            import trafilatura
            text = trafilatura.extract(html, output_format="markdown", include_comments=False)
    except Exception:  # trafilatura missing, or it choked on this document
        text = None
    # trafilatura can discard the real body along with the boilerplate (it drops
    # the whole deed on creativecommons.org/licenses/by/4.0/), so it is only
    # trusted when it kept at least 60% of what the conservative extractor found.
    if text and len(text) >= max(200, len(fallback) * 3 // 5):
        return title, text, "trafilatura"
    return title, fallback, "stdlib"


# --------------------------------------------------------------------------- #
# Engines
# --------------------------------------------------------------------------- #


def fetch_local(url: str, timeout: float, allow_private: bool) -> tuple[str, str, str]:
    content_type, text = _get(url, timeout, allow_private, {"Accept": "text/html,text/plain"})
    if content_type in ("text/html", "application/xhtml+xml"):
        return extract(text)
    if content_type.startswith("text/") or content_type.endswith(("json", "xml")):
        return "", text, "raw"
    raise WebError(f"unsupported content type {content_type}")


def fetch_jina(url: str, timeout: float) -> tuple[str, str, str]:
    """Fetch through Jina Reader. The URL is disclosed to r.jina.ai."""
    headers = {"Accept": "text/plain"}
    if os.environ.get("JINA_API_KEY"):
        headers["Authorization"] = f"Bearer {os.environ['JINA_API_KEY']}"
    _, text = _get(JINA_READER + url, timeout, False, headers)
    return "", text, "jina"


def fetch(url: str, engine: str = "local", allow_private: bool = False,
          timeout: float = 20.0) -> tuple[str, str, str]:
    """Fetch ``url`` as clean text; returns ``(title, markdown, engine_used)``.

    ``local`` never contacts a third party. ``jina`` uses Jina Reader only.
    ``auto`` tries Jina Reader first and falls back to local extraction.
    Private hosts are never sent to Jina.
    """
    parts = check_url(url, allow_private)
    url = parts.geturl()
    public = is_public_host(parts.hostname)
    if engine == "jina" and not public:
        raise WebError("refused: private hosts are never sent to Jina Reader")
    if engine in ("jina", "auto") and public:
        try:
            title, text, used = fetch_jina(url, timeout)
            if text.strip():
                return title, text, used
            failure = "Jina Reader returned no text"
        except WebError as exc:
            failure = f"Jina Reader failed ({exc})"
        if engine == "jina":
            raise WebError(failure)
        try:
            return fetch_local(url, timeout, allow_private)
        except WebError as exc:
            raise WebError(f"{failure}; local fetch failed ({exc})") from exc
    title, text, used = fetch_local(url, timeout, allow_private)
    if not text.strip():
        raise WebError("page has no extractable text (it may need JavaScript; "
                       "try --engine jina)")
    return title, text, used
