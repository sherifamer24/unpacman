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
    app = server.create_app(app_cfg, trusted_hosts=("testserver",))
    with TestClient(app) as client:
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


def test_portable_codex_sign_in_and_reading(native, monkeypatch):
    from deslopify.app import portable_codex, ready

    client, state = native
    assert "codex" not in [g["account"] for g in client.get("/api/agents").json()["groups"]]

    def install(cfg):
        target = portable_codex.executable(cfg)
        target.parent.mkdir(parents=True)
        target.touch()
        return target

    async def run_signin(job, argv, *, env, **_):
        assert argv[-1] == "login"
        assert 'forced_login_method="chatgpt"' in argv
        assert "OPENAI_API_KEY" not in env
        from pathlib import Path

        path = Path(env["CODEX_HOME"]) / "auth.json"
        path.write_text('{"auth_mode":"chatgpt","tokens":{"access_token":"synthetic"}}',
                        encoding="utf-8")
        return 0

    monkeypatch.setattr(portable_codex, "install", install)
    monkeypatch.setattr(ready.Job, "run", run_signin)
    monkeypatch.setenv("OPENAI_API_KEY", "never-inherit-this")
    job = client.post("/api/ready/signin-codex")
    assert job.status_code == 200, job.text
    job_url = f'/api/ready/job/{job.json()["id"]}'
    deadline = time.monotonic() + 5
    auth = client.get(job_url).json()
    while auth["state"] == "running" and time.monotonic() < deadline:
        time.sleep(0.02)
        auth = client.get(job_url).json()
    assert auth["state"] == "done", auth
    menu = client.get("/api/agents").json()
    assert menu["default"]["account"] == "codex"
    model = menu["default"]["model"]
    assert model == "codex-default"
    args = portable_codex.reader_command(state.cfg, model=model, effort="high")
    assert "--model" not in args and "--ephemeral" in args
    assert "read-only" in args and "features.shell_tool=false" in args

    import sys

    fake_cli = """
import json, sys
text = sys.stdin.read()
if 'You are an independent mathematical reader.' not in text:
    sys.exit(1)
if 'Audit the guide' in text:
    result = '{"summary":"Good","findings":[]}'
elif '<source>' in text:
    assert 'proceeds by induction' in text
    result = '# Reader’s companion\\n\\n## Main results\\nA sum of two even integers is even.'
else:
    result = 'Both terms are multiples of two.'
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": result}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 320, "output_tokens": 25}}))
"""
    monkeypatch.setattr(portable_codex, "reader_command",
                        lambda *a, **kw: [sys.executable, "-X", "utf8", "-c", fake_cli])
    slug = upload(client, paper_pdf()).json()["slug"]
    started = client.post(f"/api/papers/{slug}/read", json={"level": "expert"})
    assert started.status_code == 200, started.text
    run_id = started.json()["run_id"]
    assert settled(state, run_id)["state"] == "done"
    summary = client.get(f"/api/papers/{slug}/companion?run={run_id}").json()
    assert any("even integers is even" in part["html"] for part in summary["sections"])
    answer = client.post(f"/api/papers/{slug}/explain", json={
        "text": "Why is the sum even?", "where": {"kind": "paper", "page": 1}})
    assert answer.status_code == 200 and "Both terms are multiples of two." in answer.text


def test_portable_codex_rejects_non_text_event():
    from deslopify.app.portable_codex import parse_output

    with pytest.raises(portable.ReaderError, match="attempted to use a tool"):
        parse_output(b'{"type":"item.started","item":{"type":"command_execution"}}')
