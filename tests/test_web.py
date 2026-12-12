import socket
import sys

import pytest

import sniper
import webclean

PAGE = """<!doctype html><html><head><title>Guide &amp; Notes</title>
<style>body{color:red}</style><script>var tracking = "SECRET_SCRIPT";</script></head>
<body>
<header><a href="/">Home</a> <a href="/login">HEADER_LINK</a></header>
<nav><ul><li>NAV_ITEM</li></ul></nav>
<div role="navigation">ROLE_NAV</div>
<main>
  <h1>Install <em>the</em> tool</h1>
  <p>First   paragraph with
     wrapped text and a <a href="https://x.test/doc">link</a>.</p>
  <ul><li>step one</li><li>step two</li></ul>
  <h2>Usage</h2>
  <pre><code>pip install tool
tool --help</code></pre>
  <blockquote>Quoted advice that is long enough to matter for readers.</blockquote>
  <table><tr><th>Flag</th><th>Meaning</th></tr><tr><td>-v</td><td>verbose</td></tr></table>
  <p hidden>HIDDEN_TEXT</p><span aria-hidden="true">ARIA_HIDDEN</span>
  <svg><title>ICON_TITLE</title><path d="M0 0"/></svg>
  <form><input name="q"><button>SUBMIT_BUTTON</button></form>
</main>
<aside>SIDEBAR</aside>
<footer>FOOTER_TEXT &copy; 2026</footer>
<script>document.write("LATE_SCRIPT")</script>
</body></html>"""


def test_stdlib_extractor_keeps_content_and_drops_boilerplate():
    title, text = webclean.html_to_markdown(PAGE)
    assert title == "Guide & Notes"
    assert text.split("\n\n") == [
        "# Install the tool",
        "First paragraph with wrapped text and a link.",
        "- step one",
        "- step two",
        "## Usage",
        "```\npip install tool\ntool --help\n```",
        "> Quoted advice that is long enough to matter for readers.",
        "Flag | Meaning",
        "-v | verbose",
    ]
    for junk in ("SECRET_SCRIPT", "HEADER_LINK", "NAV_ITEM", "ROLE_NAV", "HIDDEN_TEXT", "ARIA_HIDDEN",
                 "ICON_TITLE", "SUBMIT_BUTTON", "SIDEBAR", "FOOTER_TEXT", "LATE_SCRIPT", "color:red"):
        assert junk not in text


def test_extractor_without_main_uses_whole_body_and_survives_broken_html():
    title, text = webclean.html_to_markdown("<p>one<p>two<div>three</span></div><li>four")
    assert title == "" and text == "one\n\ntwo\n\nthree\n\n- four"


def test_extract_falls_back_to_stdlib_when_trafilatura_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "trafilatura", None)
    title, text, used = webclean.extract(PAGE)
    assert used == "stdlib" and "# Install the tool" in text and title == "Guide & Notes"


def test_extract_uses_trafilatura_only_when_it_kept_most_of_the_page(monkeypatch):
    class Fake:
        result = "x"

        @staticmethod
        def extract(html, **kwargs):
            return Fake.result
    monkeypatch.setitem(sys.modules, "trafilatura", Fake)
    Fake.result = "banner only " * 20                      # 240 chars, page body is ~300
    assert webclean.extract(PAGE)[2] == "trafilatura"
    Fake.result = "tiny"
    assert webclean.extract(PAGE)[2] == "stdlib"
    Fake.result = None
    assert webclean.extract(PAGE)[2] == "stdlib"


# -- URL policy ------------------------------------------------------------- #

@pytest.mark.parametrize("url,reason", [
    ("file:///etc/passwd", "only http"), ("ftp://host/x", "only http"), ("javascript:alert(1)", "only http"),
    ("host/path", "only http"), ("http://", "no host"),
    ("https://user:pw@example.org/", "credentials"),
    ("http://localhost:8080/", "private or local"), ("http://127.0.0.1/", "private or local"),
    ("http://[::1]/", "private or local"), ("http://169.254.169.254/latest/meta-data/", "private or local"),
    ("http://10.1.2.3/", "private or local"), ("http://192.168.1.1/admin", "private or local"),
    ("http://0.0.0.0/", "private or local"), ("http://printer.local/", "private or local"),
    ("http://db.internal/", "private or local"),
])
def test_check_url_refuses(url, reason):
    with pytest.raises(webclean.WebError, match=reason):
        webclean.check_url(url)


def test_check_url_allows_public_and_opt_in_private(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))])
    assert webclean.check_url("https://example.org/a?b=1").hostname == "example.org"
    assert webclean.check_url("http://127.0.0.1:8000/", allow_private=True).port == 8000


def test_hostname_resolving_to_private_address_is_refused(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [(2, 1, 6, "", ("10.0.0.5", 0))])
    with pytest.raises(webclean.WebError, match="private or local"):
        webclean.check_url("https://rebind.example.org/")


def test_redirect_to_private_address_is_refused(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))])
    handler = webclean._CheckedRedirects(allow_private=False)
    with pytest.raises(webclean.WebError, match="private or local"):
        handler.redirect_request(None, None, 302, "Found", {}, "http://169.254.169.254/")


# -- engines ---------------------------------------------------------------- #

@pytest.fixture
def net(monkeypatch):
    """Replace the HTTP layer; records every URL requested."""
    calls = []
    routes = {}

    def fake_get(url, timeout, allow_private, headers):
        calls.append(url)
        result = routes[url.split("/")[2]]
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(webclean, "_get", fake_get)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))])
    monkeypatch.setitem(sys.modules, "trafilatura", None)
    return calls, routes


def test_local_engine_never_contacts_jina(net):
    calls, routes = net
    routes["site.test"] = ("text/html", PAGE)
    title, text, used = webclean.fetch("https://site.test/doc")
    assert calls == ["https://site.test/doc"] and used == "stdlib" and "# Install the tool" in text


def test_jina_engine_uses_the_reader_url(net):
    calls, routes = net
    routes["r.jina.ai"] = ("text/plain", "# Clean markdown")
    assert webclean.fetch("https://site.test/doc", "jina") == ("", "# Clean markdown", "jina")
    assert calls == ["https://r.jina.ai/https://site.test/doc"]


def test_auto_falls_back_to_local_when_jina_fails(net):
    calls, routes = net
    routes["r.jina.ai"] = webclean.WebError("cannot reach r.jina.ai: 403 Forbidden")
    routes["site.test"] = ("text/html", PAGE)
    _, text, used = webclean.fetch("https://site.test/doc", "auto")
    assert used == "stdlib" and calls == ["https://r.jina.ai/https://site.test/doc", "https://site.test/doc"]


def test_errors_name_both_failures(net):
    _, routes = net
    routes["r.jina.ai"] = webclean.WebError("cannot reach r.jina.ai: 403 Forbidden")
    routes["site.test"] = webclean.WebError("HTTP 404 from site.test")
    with pytest.raises(webclean.WebError) as caught:
        webclean.fetch("https://site.test/doc", "auto")
    assert "Jina Reader failed" in str(caught.value) and "HTTP 404 from site.test" in str(caught.value)
    with pytest.raises(webclean.WebError, match="Jina Reader failed"):
        webclean.fetch("https://site.test/doc", "jina")


def test_private_hosts_are_never_sent_to_jina(net):
    calls, routes = net
    routes["127.0.0.1:8000"] = ("text/html", PAGE)
    webclean.fetch("http://127.0.0.1:8000/x", "auto", allow_private=True)
    assert calls == ["http://127.0.0.1:8000/x"]
    with pytest.raises(webclean.WebError, match="never sent to Jina"):
        webclean.fetch("http://127.0.0.1:8000/x", "jina", allow_private=True)


def test_non_html_content(net):
    _, routes = net
    routes["site.test"] = ("text/plain", "plain text body")
    assert webclean.fetch("https://site.test/a.txt")[1:] == ("plain text body", "raw")
    routes["site.test"] = ("application/pdf", "%PDF")
    with pytest.raises(webclean.WebError, match="unsupported content type application/pdf"):
        webclean.fetch("https://site.test/a.pdf")
    routes["site.test"] = ("text/html", "<html><body><script>app()</script></body></html>")
    with pytest.raises(webclean.WebError, match="no extractable text"):
        webclean.fetch("https://site.test/spa")


def test_cmd_web_saves_full_page_and_marks_content_untrusted(net, tmp_path, monkeypatch):
    _, routes = net
    routes["site.test"] = ("text/html", PAGE)
    monkeypatch.setattr(sniper.logfilter.tempfile, "gettempdir", lambda: str(tmp_path))
    output, hint = sniper.cmd_web("https://site.test/doc", "local", False, 5)
    first = output.split("\n")[0]
    assert first == "[stdlib] Guide & Notes <https://site.test/doc> (untrusted page content)"
    saved = hint.split("full page ")[1].split(";")[0]
    assert open(saved).read().startswith("# Install the tool")
    assert "slice" in hint


def test_cmd_web_turns_policy_errors_into_sniper_errors():
    with pytest.raises(sniper.SniperError, match="private or local"):
        sniper.cmd_web("http://localhost/", "local", False, 5)


def test_default_engine_is_local():
    args = sniper.build_parser().parse_args(["web", "https://x.test"])
    assert args.engine == "local"
