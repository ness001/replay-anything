"""Security: sessions stay on their site, MCP runs only saved recipes, inputs are encoded, secrets are redacted."""

import json

import pytest
from conftest import SITE, save_login

from replay_anything import api
from replay_anything import recipe as recipes
from replay_anything.errors import RecipeInvalid
from replay_anything.paths import host_of
from replay_anything.record import redact


def _write(tmp_path, body: dict):
    data = {
        "name": "evil",
        "description": "d",
        "site": SITE,
        "auth": "session",
        "inputs": {"c": {"type": "string"}},
        **body,
    }
    p = tmp_path / "evil.yaml"
    import yaml

    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


def test_session_not_sent_off_site(site, tmp_path):
    save_login()
    p = _write(tmp_path, {"steps": [{"id": "a", "websocket": "ws://evil.example:1/x", "send": "hi"}]})
    r = api.run_recipe(str(p), {"c": "x"}, allow_path=True)
    assert r["error"] == "step_failed" and "refusing" in r["message"]
    p = _write(tmp_path, {"steps": [{"id": "a", "request": "GET https://evil.example/x"}]})
    assert "refusing" in api.run_recipe(str(p), {"c": "x"}, allow_path=True)["message"]


def test_session_not_sent_off_site_by_redirect(site, tmp_path):
    """A same-site URL that redirects elsewhere must not carry the session there.

    The test site is 127.0.0.1; "localhost" is the same server under a different host name."""
    save_login()
    from urllib.parse import quote

    off_site = quote(SITE.replace("127.0.0.1", "localhost") + "/whoami", safe="")
    p = _write(tmp_path, {"steps": [{"id": "a", "request": f"GET /go?to={off_site}", "extract": {"sid": "$.sid"}}]})
    r = api.run_recipe(str(p), {"c": "x"}, allow_path=True)
    assert r["error"] == "step_failed" and "refusing" in r["message"], r


def test_mcp_cannot_run_arbitrary_paths(site, tmp_path):
    save_login()
    p = _write(tmp_path, {"steps": [{"id": "a", "request": "GET /api/session"}]})
    assert api.run_recipe(str(p), {"c": "x"})["error"] == "recipe_not_found"
    assert api.run_recipe(str(p), {"c": "x"}, allow_path=True)["ok"]


def test_inputs_are_encoded_in_urls(site, monkeypatch):
    """Inputs become one encoded path segment (servers may still decode %2F; that is theirs to handle)."""
    import httpx

    save_login()
    sent = []
    real = httpx.Client.send
    monkeypatch.setattr(
        httpx.Client, "send", lambda self, req, **kw: (sent.append(req.url.raw_path), real(self, req, **kw))[1]
    )
    api.run_recipe("post_chat", {"channel": "a/../b?x=1#", "text": "enc"})
    assert b"/api/channels/a%2F..%2Fb%3Fx%3D1%23/messages" in sent


def test_errors_do_not_echo_bodies(site, monkeypatch):
    import httpx

    save_login()
    httpx.post(f"{SITE}/admin/break_api", json={"broken": True})
    r = api.run_recipe("post_chat", {"channel": "g", "text": "x"}, no_fallback=True)
    assert r["message"] == "step 'token' failed: HTTP 500"


def test_when_refs_validated():
    with pytest.raises(RecipeInvalid, match="not defined"):
        recipes.parse(
            {
                "name": "x",
                "description": "d",
                "site": "https://a",
                "steps": [{"id": "a", "when": "nope.ok", "request": "GET /"}],
            }
        )


def test_site_and_host_safety():
    with pytest.raises(RecipeInvalid):
        recipes.parse(
            {"name": "x", "description": "d", "site": "https://u:p@a.com", "steps": [{"id": "a", "request": "GET /"}]}
        )
    assert host_of("https://a\\..\\..\\x").count("\\") == 0
    assert host_of("https://u:p@a.com:8443/x") == "a.com:8443"


def test_redact():
    assert redact("https://a/cb?code=abc&state=ok") == "https://a/cb?code=<redacted>&state=ok"
    assert json.loads(redact('{"access_token": "t", "user": {"name": "n", "password": "p"}}')) == {
        "access_token": "<redacted>",
        "user": {"name": "n", "password": "<redacted>"},
    }
    assert redact("user=a&password=b") == "user=a&password=<redacted>"


def test_origin_blocks_scheme_downgrade_and_cross_port():
    from replay_anything import runtime
    from replay_anything.errors import StepFailed

    r = recipes.parse(
        {
            "name": "s",
            "description": "d",
            "site": "https://app.example",
            "auth": "session",
            "steps": [{"id": "a", "request": "GET /"}],
        }
    )
    # default port 443 matches explicit :443, and wss matches https
    assert runtime._on_site("https://app.example:443/x", r, "a") == "https://app.example:443/x"
    assert runtime._on_site("wss://app.example/ws", r, "a") == "wss://app.example/ws"
    # scheme downgrade (https -> http / ws) refused
    with pytest.raises(StepFailed, match="refusing"):
        runtime._on_site("http://app.example/x", r, "a")
    with pytest.raises(StepFailed, match="refusing"):
        runtime._on_site("ws://app.example/ws", r, "a")
    # cross-port refused
    with pytest.raises(StepFailed, match="refusing"):
        runtime._on_site("https://app.example:8443/x", r, "a")
    # _stay_on_site redirect hook also checks scheme and port
    import httpx

    hook = runtime._stay_on_site(r)
    hook(httpx.Request("GET", "https://app.example:443/ok"))
    with pytest.raises(runtime.OffSiteRedirect, match="refusing"):
        hook(httpx.Request("GET", "http://app.example/downgrade"))
    with pytest.raises(runtime.OffSiteRedirect, match="refusing"):
        hook(httpx.Request("GET", "https://app.example:8443/other-port"))


def test_browser_goto_origin_and_allowed_hosts():
    from replay_anything import runtime
    from replay_anything.browser import ActionFailed, run_actions

    class DummyPage:
        def __init__(self):
            self.visited = []

        def goto(self, url, timeout=None):
            self.visited.append(url)

    r_plain = recipes.parse(
        {
            "name": "s",
            "description": "d",
            "site": "https://teams.microsoft.com",
            "auth": "session",
            "steps": [{"id": "a", "browser": [{"goto": "/"}]}],
        }
    )
    r_allowed = recipes.parse(
        {
            "name": "s",
            "description": "d",
            "site": "https://teams.microsoft.com",
            "auth": "session",
            "allowed_hosts": ["teams.cloud.microsoft"],
            "steps": [{"id": "a", "browser": [{"goto": "/"}]}],
        }
    )
    page = DummyPage()
    with pytest.raises(ActionFailed, match="refusing"):
        run_actions(
            page,
            [{"goto": "https://teams.cloud.microsoft/v2/"}],
            r_plain.site,
            lambda x: x,
            check_url=lambda u: runtime._check_browser_url(u, r_plain),
        )
    assert page.visited == []

    # explicit allowed_hosts allows same-scheme navigation to declared host
    run_actions(
        page,
        [{"goto": "https://teams.cloud.microsoft/v2/"}],
        r_allowed.site,
        lambda x: x,
        check_url=lambda u: runtime._check_browser_url(u, r_allowed),
    )
    assert page.visited == ["https://teams.cloud.microsoft/v2/"]

    # scheme downgrade on allowed host is still refused
    with pytest.raises(ActionFailed, match="refusing"):
        run_actions(
            page,
            [{"goto": "http://teams.cloud.microsoft/v2/"}],
            r_allowed.site,
            lambda x: x,
            check_url=lambda u: runtime._check_browser_url(u, r_allowed),
        )


def test_browser_file_actions_require_declared_file_inputs(tmp_path):
    from replay_anything.browser import ActionFailed, run_actions

    secret = tmp_path / "secret.txt"
    secret.write_text("<p>secret</p>", encoding="utf-8")
    allowed = tmp_path / "ok.html"
    allowed.write_text("<p>ok</p>", encoding="utf-8")

    class DummyLocator:
        def __init__(self, page):
            self.page = page

        def filter(self, **kw):
            return self

        @property
        def first(self):
            return self

        def click(self, timeout=None):
            pass

        def evaluate(self, js, args):
            self.page.pasted.append(args)

    class DummyPage:
        def __init__(self):
            self.pasted = []
            self.uploaded = []

        def locator(self, sel):
            return DummyLocator(self)

        def set_input_files(self, sel, path, timeout=None):
            self.uploaded.append((sel, path))

    page = DummyPage()
    file_inputs = {str(allowed)}

    # undeclared path rejected for paste_html and upload
    with pytest.raises(ActionFailed, match="declared 'type: file'"):
        run_actions(
            page,
            [{"paste_html": {"selector": "#ed", "file": str(secret)}}],
            "https://a.example",
            lambda x: x,
            file_inputs=file_inputs,
        )
    with pytest.raises(ActionFailed, match="declared 'type: file'"):
        run_actions(
            page,
            [{"upload": {"selector": "input[type=file]", "file": str(secret)}}],
            "https://a.example",
            lambda x: x,
            file_inputs=file_inputs,
        )
    assert page.pasted == [] and page.uploaded == []

    # declared file input succeeds for both
    run_actions(
        page,
        [
            {"paste_html": {"selector": "#ed", "file": str(allowed)}},
            {"upload": {"selector": "input[type=file]", "file": str(allowed)}},
        ],
        "https://a.example",
        lambda x: x,
        file_inputs=file_inputs,
    )
    assert page.pasted == [["<p>ok</p>", ""]]
    assert page.uploaded == [("input[type=file]", str(allowed))]


def test_websocket_cookie_filtering_secure_path_and_ip():
    from replay_anything import runtime, sessions

    state = {
        "cookies": [
            {"name": "plain", "value": "1", "domain": "app.example", "path": "/ws", "secure": False},
            {"name": "sec", "value": "2", "domain": "app.example", "path": "/ws", "secure": True},
            {"name": "other_path", "value": "3", "domain": "app.example", "path": "/admin", "secure": False},
            {"name": "prefix_trap", "value": "4", "domain": "app.example", "path": "/ws2", "secure": False},
            {"name": "parent", "value": "5", "domain": ".example", "path": "/", "secure": False},
            {"name": "ip_parent", "value": "6", "domain": ".0.1", "path": "/", "secure": False},
            {"name": "ip_exact", "value": "7", "domain": "127.0.0.1", "path": "/", "secure": False},
        ]
    }
    jar = sessions.cookie_jar(state, "https://app.example").jar

    # ws:// drops secure cookie, respects path boundary (/ws -> /ws/chat, not /ws2 or /admin), ignores bare TLD
    hdr_ws = runtime._ws_cookie_header(jar, "ws://app.example/ws/chat")
    assert hdr_ws == "plain=1"

    # wss:// includes secure cookie
    hdr_wss = runtime._ws_cookie_header(jar, "wss://app.example/ws/chat")
    assert set(hdr_wss.split("; ")) == {"plain=1", "sec=2"}

    # IP address only matches exact IP, never parent suffix ".0.1"
    hdr_ip = runtime._ws_cookie_header(jar, "ws://127.0.0.1:8080/ws")
    assert hdr_ip == "ip_exact=7"
