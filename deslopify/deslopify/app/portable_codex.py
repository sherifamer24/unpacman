"""The portable reader's ChatGPT sign-in and text-only Codex sessions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from atelier.config import Account, Config

from .portable import ReaderError

VERSION = "0.172.0"
ACCOUNT = "codex"
MODEL = "codex-default"
ARCHIVE_URL = (f"https://github.com/openai/codex/releases/download/rust-v{VERSION}/"
               "codex-package-x86_64-pc-windows-msvc.tar.gz")
ARCHIVE_SIZE = 218_274_372
ARCHIVE_SHA256 = "b723674d7caf26a3f55121a02d6cad8f3ac8ddf5860747a6edde1c904cf593af"
AUTH_CONFIG = ('forced_login_method="chatgpt"', 'cli_auth_credentials_store="file"')
READER_CONFIG = (
    *AUTH_CONFIG, 'approval_policy="never"', 'web_search="disabled"',
    'windows.sandbox="unelevated"', 'mcp_servers={}', 'project_doc_max_bytes=0',
    'features.shell_tool=false', 'features.shell_snapshot=false',
    'features.code_mode.enabled=false', 'features.apps=false', 'features.plugins=false',
    'features.goals=false', 'features.multi_agent=false', 'features.view_image=false',
    'features.browser_use=false', 'features.computer_use=false', 'features.remote_plugin=false',
    'features.skip_host_skill_discovery=true',
)
ENV_KEYS = ("SYSTEMROOT", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
            "TEMP", "TMP", "PATH", "PATHEXT", "COMSPEC", "HOMEDRIVE", "HOMEPATH")


def account(cfg: Config) -> Account:
    return Account(id=ACCOUNT, provider="codex", auth="subscription",
                   label="ChatGPT (Codex)", config_dir=cfg.root / "var" / "codex-account",
                   max_concurrent=1)


def _binary_dir(cfg: Config) -> Path:
    return cfg.root / "runtime" / f"codex-{VERSION}"


def executable(cfg: Config) -> Path:
    return _binary_dir(cfg) / "bin" / "codex.exe"


def signed_in(cfg: Config) -> bool:
    if not executable(cfg).is_file():
        return False
    home = account(cfg).config_dir
    assert home is not None
    try:
        auth = json.loads((home / "auth.json").read_text(encoding="utf-8"))
        tokens = auth.get("tokens") or {}
        return (auth.get("auth_mode", "chatgpt") == "chatgpt"
                and bool(tokens.get("access_token") or tokens.get("refresh_token")))
    except (OSError, ValueError, AttributeError):
        return False


def environment(cfg: Config) -> dict[str, str]:
    home = account(cfg).config_dir
    assert home is not None
    home.mkdir(parents=True, exist_ok=True)
    return {k: os.environ[k] for k in ENV_KEYS if k in os.environ} | {"CODEX_HOME": str(home)}


def install(cfg: Config) -> Path:
    """Install one verified, versioned official Windows package beside unpacman."""
    exe = executable(cfg)
    if exe.is_file():
        return exe
    destination = _binary_dir(cfg)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="codex-install-", dir=destination.parent) as raw:
        temp = Path(raw)
        archive = temp / "codex.tar.gz"
        digest = hashlib.sha256()
        size = 0
        try:
            with urllib.request.urlopen(ARCHIVE_URL, timeout=45) as remote, archive.open("wb") as out:
                while chunk := remote.read(1 << 20):
                    size += len(chunk)
                    if size > ARCHIVE_SIZE:
                        raise ReaderError("OpenAI's Codex download was larger than expected.")
                    digest.update(chunk)
                    out.write(chunk)
        except OSError as exc:
            raise ReaderError("Could not download Codex from OpenAI. Check your connection and try again.") from exc
        if size != ARCHIVE_SIZE or digest.hexdigest() != ARCHIVE_SHA256:
            raise ReaderError("OpenAI's Codex download did not pass its integrity check. Please try again.")
        unpacked = temp / "unpacked"
        unpacked.mkdir()
        with tarfile.open(archive, "r:gz") as packaged:
            packaged.extractall(unpacked, filter="data")
        matches = [binary for binary in unpacked.rglob("codex.exe") if binary.parent.name == "bin"]
        if len(matches) != 1:
            raise ReaderError("OpenAI's Codex download did not contain the Windows CLI.")
        matches[0].parent.parent.rename(destination)
    return exe


def _settings(values: tuple[str, ...]) -> list[str]:
    return [argument for value in values for argument in ("--config", value)]


def auth_command(cfg: Config, command: str) -> list[str]:
    return [str(executable(cfg)), *_settings(AUTH_CONFIG), command]


def reader_command(cfg: Config, *, model: str, effort: str) -> list[str]:
    return [
        str(executable(cfg)), "exec", "--json", "--ephemeral", "--sandbox", "read-only",
        "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules", "--strict-config",
        *_settings((*READER_CONFIG, f"model_reasoning_effort={json.dumps(effort)}")),
        *(["--model", model] if model != MODEL else []), "-",
    ]


def parse_output(output: bytes) -> tuple[str, dict]:
    answer = ""
    usage = None
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind in {"item.started", "item.updated", "item.completed"}:
            item = event.get("item") or {}
            if item.get("type") not in {"agent_message", "reasoning", "todo_list"}:
                raise ReaderError("Codex attempted to use a tool during a text-only reading.")
            if kind == "item.completed" and item.get("type") == "agent_message":
                answer = item.get("text") or ""
        elif kind == "turn.completed":
            usage = event.get("usage") or {}
        elif kind in {"turn.failed", "error"}:
            raise ReaderError("Codex could not complete this request. Check the ChatGPT sign-in and usage limits.")
    if usage is None or not answer.strip():
        raise ReaderError("Codex did not return a complete response. Check the ChatGPT sign-in and try again.")
    cached = int(usage.get("cached_input_tokens") or 0)
    return answer, {"tok_in": max(0, int(usage.get("input_tokens") or 0) - cached),
                    "cache_read": cached, "tok_out": int(usage.get("output_tokens") or 0)}


async def complete(cfg: Config, model: str, system: str, prompt: str,
                   *, effort: str, timeout: float | None) -> tuple[str, dict]:
    if not signed_in(cfg):
        raise ReaderError("Sign in to ChatGPT under Getting ready first.")
    with tempfile.TemporaryDirectory(prefix="unpacman-codex-") as cwd:
        proc = await asyncio.create_subprocess_exec(
            *reader_command(cfg, model=model, effort=effort), cwd=cwd, env=environment(cfg),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        try:
            async with asyncio.timeout(timeout):
                output, _ = await proc.communicate(f"{system}\n\n{prompt}\n".encode())
            answer, counts = parse_output(output)
            if proc.returncode != 0:
                raise ReaderError("Codex could not complete this request. Try signing in again.")
            return answer, counts
        except TimeoutError as exc:
            raise ReaderError("Codex took too long to reply.") from exc
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()
