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
