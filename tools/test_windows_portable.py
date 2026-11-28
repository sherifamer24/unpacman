"""Exercise the extracted package with a real HTTP server and a browser.

The document and streamed model responses are synthetic. Only --live-arxiv
contacts a public service. No model credentials or charges are needed.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SERVER = Path("var/unpacman-server.json")
TITLE = "On sums of even integers"
EXPLANATION = "Both summands are multiples of two."


def serve_mock(port: int) -> int:
    """Run the packaged entry point with only the model HTTP transport mocked."""
    import httpx
    from atelier.config import load_config
    from deslopify.app import openweight, portable
    from deslopify.app.__main__ import main

    account = openweight.DEEPSEEK
    key = "sk-" + "0123456789abcdef" * 2
    openweight.save_key(load_config(), key, account)
    openweight.Discovery.deepseek_listed = lambda self, fetch=True: []

    guide = f"# Reader’s companion to {TITLE}\n\n## Main results\nThe sum is even.\n"
    finding = {"id": "F1", "kind": "clarity", "severity": "worth-fixing",
               "where": "guide:Main results", "quote": "The sum is even.",
               "problem": "The proof step is missing.", "fix": "Factor out two."}
    revision = {"guide": guide + "\n## About the proofs\nFactor out two: $2a+2b=2(a+b)$.\n",
                "dispositions": [{"id": "F1", "disposition": "fixed",
                                  "where": "guide:About the proofs", "note": "Added the calculation."}]}

    def respond(request):
        assert str(request.url) == portable.ENDPOINTS[account]
        assert request.headers["Authorization"] == f"Bearer {key}"
        body = json.loads(request.content)
        assert body["stream"] is True and not {"tools", "tool_choice"} & body.keys()
        system, source = (message["content"] for message in body["messages"])
        if "Audit the guide" in system:
            answer = json.dumps({"findings": [finding], "summary": finding["problem"]})
        elif "Revise the whole companion" in system:
            answer = json.dumps(revision)
        elif "<source>" in source:
            assert "proceeds by induction" in source
            answer = guide
        else:
            answer = EXPLANATION
        chunks = [{"choices": [{"delta": {"content": answer}, "finish_reason": None}]},
                  {"choices": [{"delta": {}, "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": 200, "completion_tokens": 30}}]
        return httpx.Response(200, content="".join(
            f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n")

    http_client = httpx.AsyncClient
    portable.httpx.AsyncClient = lambda **kwargs: http_client(
        transport=httpx.MockTransport(respond), **kwargs)
    return main(["--no-browser", "--port", str(port)])


def request(record: dict, endpoint: str, body: dict | None = None) -> bytes:
    req = urllib.request.Request(record["url"].rstrip("/") + endpoint, headers={
        "X-Unpacman-Token": record["token"], "Content-Type": "application/json",
    }, data=None if body is None else json.dumps(body).encode())
    # All URLs are the test's own loopback server.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=35) as reply:
        return reply.read()


def quit_and_wait(record: dict) -> None:
    # The server clears its record just before interpreter shutdown. Get a
    # process handle before quitting so Windows releases the folder before move.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, record["pid"])  # SYNCHRONIZE
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        request(record, "/api/quit", {"force": True})
        if kernel.WaitForSingleObject(handle, 15_000) != 0:
            raise TimeoutError("Unpacman did not exit after Quit")
    finally:
        kernel.CloseHandle(handle)


@contextlib.contextmanager
def installed_server(app: Path, *, mock: bool = False):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = os.environ.copy()
    system = Path(os.environ["SYSTEMROOT"])
    env["PATH"] = os.pathsep.join((str(system / "System32"), str(system)))
    python = app / "runtime/python.exe"
    script = Path(__file__).resolve()
    probe = app / "browser-launch.txt"
    if mock:
        env.update(ATELIER_ROOT=str(app), UNPACMAN_PORTABLE="1")
        command = [str(python), "-X", "utf8", "-B", str(script), "--mock-server", str(port)]
    else:
        env.pop("ATELIER_ROOT", None)
        env.pop("UNPACMAN_PORTABLE", None)
        # Receive the URL chosen by the Windows launcher without relying on a
        # default browser association on a headless Windows test runner.
        env["BROWSER"] = (f'"{python.as_posix()}" -X utf8 "{script.as_posix()}" '
                          f'--browser-probe "{probe.as_posix()}" "--browser-url=%s"')
        command = [str(app / "Unpacman.exe"), "--port", str(port)]
    log = app.parent / ("mock-server.log" if mock else "server.log")
    record = {}
    process = None
    try:
        with log.open("wb") as output:
            process = subprocess.Popen(command, cwd=app, env=env, stdout=output,
                                       stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            code = process.poll()
            if code is not None and (mock or code != 0):
                raise RuntimeError(f"The portable launch exited with {code}")
            try:
                current = json.loads((app / SERVER).read_bytes())
                if current["port"] == port:
                    hello = json.loads(request(current, "/api/hello"))
                    assert Path(hello["root"]) == app
                    record = current
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.15)
        else:
            raise TimeoutError("The portable app did not start")
        if not mock:
            assert process.wait(timeout=15) == 0
            assert record["background"]
            assert probe.read_text(encoding="utf-8") == record["url"] + "#auth=" + record["token"]
            # Starting the EXE again from another working directory reopens
            # the same instance. Its server keeps running after both launches.
            subprocess.run(command, cwd=app.parent, env=env, timeout=15, check=True)
            assert json.loads((app / SERVER).read_bytes())["pid"] == record["pid"]
            assert json.loads(request(record, "/api/hello"))["pid"] == record["pid"]
        yield record
    except BaseException:
        for path in (log, app / "var" / "unpacman.log"):
            if path.is_file():
                line = path.read_text(encoding="utf-8", errors="replace")
                print(re.sub(r"#auth=[A-Za-z0-9_-]+", "#auth=[test token]", line), file=sys.stderr)
        raise
    finally:
        if record:
            quit_and_wait(record)
            if process is not None and mock:
                process.wait(timeout=10)
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def open_app(page, record: dict) -> None:
    page.goto(record["url"] + "#auth=" + record["token"])


def browser_smoke(archive: Path) -> None:
    from playwright.sync_api import expect, sync_playwright

    sys.path.insert(0, str(REPO / "deslopify/tests"))
    from test_app import paper_pdf

    with tempfile.TemporaryDirectory(prefix="unpacman portable - ") as temporary:
        directory = Path(temporary).resolve()
        with zipfile.ZipFile(archive) as unpacman:
            unpacman.extractall(directory)
        app = directory / "unpacman-windows-portable"
        launcher = (app / "Unpacman.exe").read_bytes()
        pe_offset, = struct.unpack_from("<I", launcher, 0x3C)
        # IMAGE_SUBSYSTEM_WINDOWS_GUI. The EXE has no console of its own.
        assert struct.unpack_from("<H", launcher, pe_offset + 24 + 68) == (2,)
        dataset = {"name": "test paper.pdf", "mimeType": "application/pdf", "buffer": paper_pdf()}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            panel = browser.new_page()
            panel.set_default_timeout(20_000)
            errors = []
            panel.on("pageerror", lambda error: errors.append(str(error)))

            with installed_server(app) as record:
                open_app(panel, record)
                expect(panel.get_by_role("heading", name="Getting ready")).to_be_visible()
                expect(panel.get_by_role("button", name="Sign in with ChatGPT")).to_be_visible()
                panel.get_by_role("button", name="Look around first").click()
                with panel.expect_response(lambda r: r.url.endswith("/api/papers")
                                           and r.request.method == "POST") as added:
                    panel.locator("#file").set_input_files(dataset)
                assert added.value.ok, added.value.text()
                slug = added.value.json()["slug"]
                for asset, mime in (("pdf.min.mjs", "text/javascript"),
                                    ("pdf.worker.min.mjs", "text/javascript"),
                                    ("wasm/openjpeg.wasm", "application/wasm")):
                    response = panel.request.get(record["url"] + "vendor/pdfjs/" + asset)
                    assert response.ok and response.headers["content-type"] == mime, (
                        asset, response.status, response.headers.get("content-type"))
                panel.get_by_role("link", name="Look at the paper first").click()
                expect(panel.locator(".pdf-page canvas").first).to_be_visible(timeout=15_000)
                expect(panel.locator(".pdf-page .textLayer").first).to_contain_text(TITLE, timeout=15_000)
                print("PASS: GUI EXE opened the browser URL twice using one server; PDF upload and display")

            moved = directory / "Relocated copy"
            app.rename(moved)
            with installed_server(moved, mock=True) as record:
                open_app(panel, record)
                with panel.expect_response(lambda r: r.url.endswith("/api/papers")
                                           and r.request.method == "POST") as added:
                    panel.locator("#file").set_input_files(dataset)
                assert added.value.json()["existing"], added.value.text()
                panel.locator('label[data-level="expert"]').click()
                with panel.expect_response(lambda r: r.url.endswith(f"/api/papers/{slug}/read")
                                           and r.request.method == "POST") as started:
                    panel.locator("#start-reading").click()
                assert started.value.ok, started.value.text()
                run_id = started.value.json()["run_id"]
                export = panel.get_by_role("link", name="Download companion as Markdown")
                expect(export).to_be_visible(timeout=30_000)
                with panel.expect_download() as download:
                    export.click()
                assert "Factor out two" in download.value.path().read_text(encoding="utf-8")
                result = json.loads((moved / "runs" / run_id / "result.json").read_bytes())
                assert result["state"] == "done", result
                answer = request(record, f"/api/papers/{slug}/explain", {
                    "text": "The sum is even.", "where": {"kind": "paper", "page": 1},
                })
                assert EXPLANATION in answer.decode(), answer
                print("PASS: Relocation, preserved library, three-stage reading, Markdown download, explanation")

            with installed_server(moved) as record:
                companion = request(record, f"/api/papers/{slug}/companion?run={run_id}")
                assert b"Factor out two" in companion and b"companion.md" in companion
                print("PASS: Companion persisted across a clean Windows launcher restart")
            assert not errors, errors
            browser.close()


def live_arxiv(archive: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="unpacman arxiv - ") as temporary:
        with zipfile.ZipFile(archive) as unpacman:
            unpacman.extractall(temporary)
        app = Path(temporary).resolve() / "unpacman-windows-portable"
        with installed_server(app) as record:
            query = "robust control"
            slug = json.loads(request(record, "/api/searches", {"query": query}))["slug"]
            run = json.loads(request(record, f"/api/papers/{slug}/read", {"level": "search"}))
            run_id = run["run_id"]
            result_path = app / "runs" / run_id / "result.json"
            deadline = time.monotonic() + 45
            result = None
            while time.monotonic() < deadline:
                try:
                    result = json.loads(result_path.read_bytes())
                    break
                except (OSError, ValueError):
                    time.sleep(0.2)
            assert result and result["state"] == "done", result
            data = json.loads(request(record, f"/api/papers/{slug}/companion?run={run_id}"))
            results = data["results"]
            assert results and all(item["pdf"].startswith("https://arxiv.org/pdf/") for item in results)
            print(f"PASS: Live arXiv search returned {len(results)} papers on Windows without a model API key")



def check_native_codex(archive: Path) -> None:
    """Download the real Windows CLI and exercise the official OAuth entry point."""
    from urllib.parse import urlsplit

    with tempfile.TemporaryDirectory(prefix="unpacman codex - ") as temporary:
        with zipfile.ZipFile(archive) as package:
            package.extractall(temporary)
        app = Path(temporary).resolve() / "unpacman-windows-portable"
        with installed_server(app) as record:
            job = json.loads(request(record, "/api/ready/signin-codex", {}))
            path = f'/api/ready/job/{job["id"]}'
            try:
                deadline = time.monotonic() + 180
                while time.monotonic() < deadline:
                    job = json.loads(request(record, path))
                    if job["url"]:
                        url = urlsplit(job["url"])
                        assert url.scheme == "https" and url.hostname == "auth.openai.com"
                        break
                    if job["state"] != "running":
                        detail = job["error"] or job["step"]
                        raise RuntimeError(f"The official Codex CLI could not start login: {detail}")
                    time.sleep(1)
                else:
                    raise TimeoutError("The official Codex sign-in page did not open")
            finally:
                stopped = json.loads(request(record, path + "/cancel", {}))
            assert stopped["state"] == "cancelled", stopped["state"]
            print("PASS: Official Windows Codex download, ChatGPT OAuth sign-in link and cancellation")
        python = str(app / "runtime/python.exe")
        probe = subprocess.run([python, "-X", "utf8", str(Path(__file__).resolve()),
                                "--probe-codex-config"], cwd=app, capture_output=True,
                               text=True, encoding="utf-8", timeout=45)
        if probe.returncode:
            raise RuntimeError(probe.stderr or probe.stdout)
        print("PASS: The official Windows CLI accepted the reader's tool configuration")


def probe_codex_config() -> None:
    from atelier.config import load_config
    from deslopify.app import portable_codex

    cfg = load_config()
    executable = str(portable_codex.executable(cfg))
    result = subprocess.run(
        [executable, *portable_codex._settings(portable_codex.READER_CONFIG), "features", "list"],
        env=portable_codex.environment(cfg), capture_output=True, text=True,
        encoding="utf-8", timeout=20)
    if result.returncode:
        raise RuntimeError(result.stderr[:2000])
    assert any(row.split()[0] == "shell_tool" and row.split()[-1] == "false"
               for row in result.stdout.splitlines() if row.strip()), result.stdout[:1500]
    reader = portable_codex.reader_command(cfg, model=portable_codex.MODEL, effort="high")
    subprocess.run([*reader[:-1], "--help"], env=portable_codex.environment(cfg),
                   capture_output=True, check=True, timeout=20)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, nargs="?")
    parser.add_argument("--live-arxiv", action="store_true")
    parser.add_argument("--check-native-codex", action="store_true")
    parser.add_argument("--probe-codex-config", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--mock-server", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--browser-probe", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--browser-url", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.probe_codex_config:
        probe_codex_config()
        sys.exit(0)
    if args.browser_probe:
        args.browser_probe.write_text(args.browser_url, encoding="utf-8")
        sys.exit(0)
    if args.mock_server:
        sys.exit(serve_mock(args.mock_server))
    if args.archive is None:
        parser.error("Provide the Windows portable ZIP.")
    test = (live_arxiv if args.live_arxiv else
            check_native_codex if args.check_native_codex else browser_smoke)
    test(args.archive)
