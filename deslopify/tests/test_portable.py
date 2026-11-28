"""The native reader uses an HTTP API and can run without installed AI/TeX tools."""
from __future__ import annotations

import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from atelier.db import reset_db
from deslopify.app import openweight, portable, server
from test_app import app_cfg, paper_pdf, upload  # noqa: F401 (fixture)


@pytest.fixture
def native(app_cfg, monkeypatch):
    monkeypatch.setenv("UNPACMAN_PORTABLE", "1")
    monkeypatch.setattr(openweight.Discovery, "deepseek_listed", lambda self, fetch=True: [])
    reset_db()
    app = server.create_app(app_cfg, trusted_hosts=("127.0.0.1",))
    with TestClient(app, base_url="http://127.0.0.1:14555") as client:
        client.headers["X-Unpacman-Token"] = app.state.control_token
        yield client, app.state.deslopify
    reset_db()


def settled(state, run_id):
    path = state.cfg.runs_dir / run_id / "result.json"
    end = time.monotonic() + 8
    while time.monotonic() < end:
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                pass
        time.sleep(0.025)
    raise AssertionError(f"Run {run_id} never finished")


def test_native_upload_read_audit_revise_and_explain(native, monkeypatch):
    client, state = native
    openweight.save_key(state.cfg, "sk-0123456789abcdef0123456789abcdef", openweight.DEEPSEEK)
    requests = []
    guide = "# Reader’s companion to Sums\n\n## Main results\nEven integers remain even.\n"
    review = {"summary": "One proof step is missing.", "findings": [{
        "id": "F1", "kind": "clarity", "severity": "worth-fixing", "where": "guide:Main results",
        "quote": "Even integers remain even.", "problem": "Missing calculation.", "fix": "Show 2a + 2b."
    }]}
    revision = {"guide": guide + "\n## About the proofs\nWrite $2a+2b=2(a+b)$.\n",
                "dispositions": [{"id": "F1", "disposition": "fixed",
                                  "where": "guide:About the proofs", "note": "Added the calculation."}]}
    answers = iter([guide, json.dumps(review), json.dumps(revision), "Both summands are even."])

    def respond(request):
        assert str(request.url) == portable.ENDPOINTS[openweight.DEEPSEEK]
        assert request.headers["authorization"] == "Bearer sk-0123456789abcdef0123456789abcdef"
        payload = json.loads(request.content)
        assert not {"tools", "tool_choice"} & payload.keys()
        assert set(m["role"] for m in payload["messages"]) == {"system", "user"}
        requests.append(payload)
        frames = [{"choices": [{"delta": {"content": next(answers)}, "finish_reason": None}]},
                  {"choices": [{"delta": {}, "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": 500, "completion_tokens": 50}}]
        return httpx.Response(200, content="".join(
            f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(portable.httpx, "AsyncClient", lambda **kw: real_client(
        transport=httpx.MockTransport(respond), **kw))
    assert client.get("/api/ready?fresh=1").json()["ok"]
    uploaded = upload(client, paper_pdf())
    assert uploaded.status_code == 200, uploaded.text
    slug = uploaded.json()["slug"]
    reply = client.post(f"/api/papers/{slug}/read", json={"level": "expert"})
    assert reply.status_code == 200, reply.text
    run_id = reply.json()["run_id"]
    result = settled(state, run_id)
    assert result["state"] == "done", result
    companion = client.get(f"/api/papers/{slug}/companion?run={run_id}").json()
    assert "companion.md" in companion["files"]
    assert "companion.pdf" not in companion["files"]
    assert any("2(a+b)" in section["html"] for section in companion["sections"])
    response = client.post(f"/api/papers/{slug}/explain", json={
        "text": "Even integers remain even.", "where": {"kind": "paper", "page": 1}})
    assert response.status_code == 200 and "Both summands are even." in response.text
    assert len(requests) == 4
    assert "proceeds by induction" in requests[0]["messages"][1]["content"]


def test_arxiv_search_can_run_without_an_api_key(native, monkeypatch):
    client, state = native

    def respond(request):
        assert str(request.url.copy_with(query=None)) == portable.ARXIV_API
        assert request.url.params["search_query"] == "all:robust AND all:control"
        return httpx.Response(200, text="""<feed xmlns="http://www.w3.org/2005/Atom">
          <entry><id>http://arxiv.org/abs/2301.12345v1</id>
          <title>A synthetic paper</title><published>2023-01-07</published>
          <author><name>A. Author</name></author><summary>An abstract.</summary></entry></feed>""")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(portable.httpx, "AsyncClient", lambda **kw: real_client(
        transport=httpx.MockTransport(respond), **kw))
    slug = client.post("/api/searches", json={"query": "robust control"}).json()["slug"]
    reply = client.post(f"/api/papers/{slug}/read", json={"level": "search"})
    assert reply.status_code == 200, reply.text
    run_id = reply.json()["run_id"]
    result = settled(state, run_id)
    assert result["state"] == "done", result
    data = client.get(f"/api/papers/{slug}/companion?run={run_id}").json()
    assert data["results"][0]["pdf"] == "https://arxiv.org/pdf/2301.12345v1"


def test_chatgpt_plan_login_read_refresh_and_sign_out(native, monkeypatch):
    import base64
    import hashlib
    import sys
    from urllib.parse import parse_qs, urlsplit

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from deslopify.app import instance, portable_chatgpt as chatgpt

    browser = []
    monkeypatch.setattr(instance, "open_browser", browser.append)
    monkeypatch.setenv("OPENAI_API_KEY", "never-use-this-value")
    client, state = native
    assert "codex" not in [g["account"] for g in client.get("/api/agents").json()["groups"]]

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())) | {"kid": "test"}
    prompts = []
    oauth = {}
    revoked = []
    refreshed = []

    def replies(request):
        url = str(request.url)
        if url == chatgpt.TOKEN:
            fields = parse_qs(request.content.decode())
            assert fields["client_id"] == ["oaiapp_unpacman_test"]
            assert fields["resource"] == [chatgpt.RESOURCE]
            token_data = {"token_type": "Bearer", "expires_in": 3600, "scope": chatgpt.SCOPES}
            if fields["grant_type"] == ["refresh_token"]:
                assert fields["refresh_token"] == ["test-refresh"]
                refreshed.append(True)
                return httpx.Response(200, json=token_data | {
                    "access_token": "test-renewed", "refresh_token": "test-refresh-renewed"})
            assert fields["code"] == ["test-authorization"]
            assert fields["redirect_uri"] == oauth["redirect_uri"]
            verifier = fields["code_verifier"][0]
            digest = hashlib.sha256(verifier.encode()).digest()
            assert [base64.urlsafe_b64encode(digest).decode().rstrip("=")] == oauth["code_challenge"]
            identity = jwt.encode({"iss": chatgpt.ISSUER, "aud": "oaiapp_unpacman_test",
                                   "sub": "unpacman-test", "email": "reader@example.test",
                                   "nonce": oauth["nonce"][0], "exp": time.time() + 300},
                                  key, algorithm="RS256", headers={"kid": "test"})
            return httpx.Response(200, json=token_data | {
                "id_token": identity, "access_token": "test-access", "refresh_token": "test-refresh"})
        if url == chatgpt.JWKS:
            return httpx.Response(200, json={"keys": [jwk]})
        if url == chatgpt.DISCOVERY:
            return httpx.Response(200, json={"revocation_endpoint": chatgpt.ISSUER + "/api/accounts/oauth/revoke"})
        if url == chatgpt.ISSUER + "/api/accounts/oauth/revoke":
            revoked.extend(parse_qs(request.content.decode())["token"])
            return httpx.Response(200)
        assert request.headers["Authorization"] in ("Bearer test-access", "Bearer test-renewed")
        if url == chatgpt.RESOURCE + "/models":
            return httpx.Response(200, json={"models": [
                {"slug": "gpt-5.4-mini", "display_name": "Test model", "visibility": "list"},
                {"slug": "off-catalog", "visibility": "hidden"}]})
        assert url == chatgpt.RESOURCE + "/responses"
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-5.4-mini" and payload["store"] is False and payload["stream"] is True
        assert not {"tools", "tool_choice", "max_output_tokens"} & payload.keys()
        assert {m["role"] for m in payload["input"]} == {"user"}
        prompts.append(payload)
        author, prompt = payload["instructions"], payload["input"][0]["content"]
        if "Audit the guide" in author:
            answer = json.dumps({"summary": "Add one line", "findings": [{
                "id": "F1", "kind": "clarity", "severity": "worth-fixing", "where": "guide:Main results",
                "quote": "The sum of even integers is even.", "problem": "Missing calculation.",
                "fix": "Factor out two."}]})
        elif "Revise the whole companion" in author:
            answer = json.dumps({"guide": "# Guide\n\n## Main results\nThe sum of even integers is even.\n",
                                 "dispositions": [{"id": "F1", "disposition": "fixed",
                                                   "where": "guide:Main results", "note": "Added the calculation."}]})
        elif "<source>" in prompt:
            assert "proceeds by induction" in prompt
            answer = "# Guide\n\n## Main results\nThe sum of even integers is even.\n"
        else:
            answer = "Both terms are multiples of two."
        frames = [{"type": "response.output_text.delta", "delta": answer},
                  {"type": "response.completed", "response": {"usage": {
                      "input_tokens": 120, "output_tokens": 40,
                      "input_tokens_details": {"cached_tokens": 20}}}}]
        return httpx.Response(200, content="".join(f"data: {json.dumps(f)}\n\n" for f in frames))

    real_client = httpx.AsyncClient
    monkeypatch.setattr(chatgpt, "_client", lambda: real_client(transport=httpx.MockTransport(replies)))

    def wait_job(path, *, opened=False):
        until = time.monotonic() + 5
        while time.monotonic() < until:
            status = client.get(path).json()
            if status["state"] != "running" or (opened and status["url"]):
                return status
            time.sleep(0.01)
        raise AssertionError("The ChatGPT job did not advance")

    job = client.post("/api/ready/signin-codex").json()
    path = f'/api/ready/job/{job["id"]}'
    auth = wait_job(path, opened=True)
    oauth.update(parse_qs(urlsplit(auth["url"]).query))
    assert oauth["client_id"] == ["dynamic_agent_client"]
    assert oauth["redirect_uri"] == ["http://127.0.0.1:14555/auth/callback"]
    assert chatgpt.PLAN_SCOPE in oauth["scope"][0].split()
    callback = {"code": "test-authorization", "client_id": "oaiapp_unpacman_test"}
    assert client.get("/auth/callback", params=callback | {"state": "wrong"}).status_code == 400
    callback["state"] = oauth["state"][0]
    redirect = client.get("/auth/callback", params=callback, follow_redirects=False)
    assert redirect.status_code == 303 and redirect.headers["location"] == "/#/ready"
    assert wait_job(path)["state"] == "done"
    assert client.get("/auth/callback", params=callback).status_code == 400
    assert browser == [auth["url"]]
    if sys.platform == "win32":
        assert b"test-refresh" not in chatgpt._credentials_path(state.cfg).read_bytes()
    menu = client.get("/api/agents").json()
    assert menu["default"]["account"] == "codex"
    model = menu["groups"][0]["models"][0]
    assert model["name"] == "Test model" and not model["priced"] and model["cap"]["usd"] is None
    slug = upload(client, paper_pdf()).json()["slug"]
    started = client.post(f"/api/papers/{slug}/read", json={"level": "expert"})
    assert started.status_code == 200, started.text
    run_id = started.json()["run_id"]
    result = settled(state, run_id)
    assert result["state"] == "done", result
    summary = client.get(f"/api/papers/{slug}/companion?run={run_id}").json()
    assert any("even integers is even" in part["html"] for part in summary["sections"])
    stored = chatgpt._read(state.cfg)
    chatgpt._active(stored)["expires_at"] = 0
    chatgpt._write(state.cfg, stored)
    answer = client.post(f"/api/papers/{slug}/explain", json={
        "text": "Why is the sum even?", "where": {"kind": "paper", "page": 1}})
    assert answer.status_code == 200 and "Both terms are multiples of two." in answer.text
    assert len(prompts) == 4 and refreshed == [True]
    job = client.post("/api/ready/signout-codex").json()
    assert wait_job(f'/api/ready/job/{job["id"]}')["state"] == "done"
    assert revoked == ["test-refresh-renewed"]
    assert "codex" not in [g["account"] for g in client.get("/api/agents").json()["groups"]]
    job = client.post("/api/ready/signin-codex").json()
    path = f'/api/ready/job/{job["id"]}'
    again = parse_qs(urlsplit(wait_job(path, opened=True)["url"]).query)
    assert again["client_id"] == ["oaiapp_unpacman_test"]
    assert again["ext_agent_host_id"] == oauth["ext_agent_host_id"]
    assert client.post(path + "/cancel").json()["state"] == "cancelled"


@pytest.mark.asyncio
async def test_chatgpt_rejects_unsupported_output_and_partial_streams():
    from deslopify.app import portable_chatgpt as chatgpt

    known = {"models": [{"slug": "gpt-5.4-mini"}]}
    for frame, error in [
        ({"type": "response.output_item.added", "item": {"type": "function_call"}}, "attempted to use a tool"),
        ({"type": "response.output_text.delta", "delta": "Partial"}, "disconnected"),
        ({"type": "response.failed", "response": {"error": {
            "code": "subscription_sharing_usage_limit_exceeded"}}}, "Manage usage"),
    ]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
                200, content=f"data: {json.dumps(frame)}\n\n"))) as client:
            with pytest.raises(portable.ReaderError, match=error):
                await chatgpt._response(client, "test", known, "gpt-5.4-mini", "", "test", "")
