"""Direct ChatGPT plan usage for the portable reader."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlencode
from weakref import WeakValueDictionary

import httpx
import jwt

from atelier.config import Account, Config

from .portable import ReaderError

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
DISCOVERY = ISSUER + "/.well-known/openid-configuration"
JWKS = ISSUER + "/.well-known/jwks.json"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
DYNAMIC_CLIENT = "dynamic_agent_client"
CALLBACK = "/auth/callback"
ACCOUNT = "codex"  # Keep existing reading history and saved agent choices.
DEFAULT_MODEL = "codex-default"
_LOCKS: WeakValueDictionary = WeakValueDictionary()
_FILES = threading.Lock()


def account() -> Account:
    return Account(id=ACCOUNT, provider="codex", auth="subscription",
                   label="ChatGPT plan", max_concurrent=1)


def _lock(cfg: Config) -> asyncio.Lock:
    key = (asyncio.get_running_loop(), cfg.root)
    lock = _LOCKS.get(key)
    if lock is None:
        lock = _LOCKS[key] = asyncio.Lock()
    return lock


def _credentials_path(cfg: Config) -> Path:
    return cfg.root / "var" / "chatgpt-plan.dat"


def _windows_credentials(data: bytes, *, protect: bool) -> bytes:
    """Keep the portable credentials readable only by this Windows user."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    method = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    method.argtypes = (ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob))
    method.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buffer))
    result = Blob()
    if not method(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


def _read(cfg: Config) -> dict:
    try:
        with _FILES:
            payload = _credentials_path(cfg).read_bytes()
    except FileNotFoundError:
        return {"profiles": {}}
    except OSError as exc:
        raise ReaderError("Unpacman could not read the saved ChatGPT connection.") from exc
    try:
        if sys.platform == "win32":
            payload = _windows_credentials(payload, protect=False)
        data = json.loads(payload)
        if not isinstance(data.get("profiles"), dict):
            raise ValueError
        return data
    except (OSError, ValueError, AttributeError) as exc:
        raise ReaderError("Unpacman could not open the ChatGPT connection saved for this Windows user.") from exc


def _write(cfg: Config, data: dict) -> None:
    target = _credentials_path(cfg)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data).encode()
    if sys.platform == "win32":
        payload = _windows_credentials(payload, protect=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        path = Path(stream.name)
        try:
            stream.write(payload)
            stream.close()
            with _FILES:
                path.replace(target)
        finally:
            path.unlink(missing_ok=True)


def _active(storage: dict) -> dict:
    return storage["profiles"].get(storage.get("current"), {})


def _usable(profile: dict) -> bool:
    return (PLAN_SCOPE in profile.get("scopes", []) and bool(profile.get("access_token"))
            and bool(profile.get("refresh_token") or profile.get("expires_at", 0) > time.time()))


def snapshot(cfg: Config) -> dict:
    try:
        storage = _read(cfg)
    except ReaderError:
        return {"connected": False, "profiles": []}
    current = storage.get("current")
    profile = _active(storage)
    connected = _usable(profile)
    return {"connected": connected, "who": profile.get("email", ""),
            "models": profile.get("models", []) if connected else [],
            "profiles": [{"id": ident, "name": p.get("email") or "ChatGPT account",
                          "current": ident == current}
                         for ident, p in storage["profiles"].items() if p.get("subject")]}


class Authorization:
    """One browser authorization, bound to this local app and its callback."""

    def __init__(self, cfg: Config, port: int, choice: str | None) -> None:
        storage = _read(cfg)
        selected = storage.get("current") if choice is None else choice
        profile = storage["profiles"].get(selected, {})
        if selected and not profile:
            raise ReaderError("That ChatGPT account is no longer saved.")
        self.client_id = selected or DYNAMIC_CLIENT
        self.redirect_uri = f"http://127.0.0.1:{port}{CALLBACK}"
        self.state, self.nonce, self.verifier = (secrets.token_urlsafe(32) for _ in range(3))
        self.callback: asyncio.Future[tuple[str, str, str]] = asyncio.get_running_loop().create_future()
        host = storage.get("host_id")
        if not host:
            host = storage["host_id"] = uuid.uuid4().urn
            _write(cfg, storage)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest())
        params = {"client_id": self.client_id, "ext_agent_host_id": host,
                  "response_type": "code", "redirect_uri": self.redirect_uri,
                  "scope": SCOPES, "resource": RESOURCE, "state": self.state, "nonce": self.nonce,
                  "code_challenge": challenge.decode().rstrip("="), "code_challenge_method": "S256"}
        if not selected:
            params["agent_name_hint"] = "Unpacman"
        # The browser URL is also available as a fallback link in Getting ready.
        # Keep ID tokens out of that URL. OpenAI shows its account selector.
        self.url = AUTHORIZE + "?" + urlencode(params)

    def receive(self, query: Mapping[str, str]) -> bool:
        if self.callback.done() or not hmac.compare_digest(
                query.get("state", "").encode(), self.state.encode()):
            return False
        error = query.get("error", "")
        code = query.get("code", "")
        ident = query.get("client_id", "") or self.client_id
        if not error and (not code or not re.fullmatch(r"oaiapp_[A-Za-z0-9_-]{1,128}", ident)
                          or (self.client_id != DYNAMIC_CLIENT and ident != self.client_id)):
            return False
        self.callback.set_result((error, code, ident))
        return True

    async def finish(self, cfg: Config) -> None:
        error, code, ident = await self.callback
        if error:
            raise ReaderError("ChatGPT sign-in was declined or interrupted. Try again and allow plan usage.")
        async with _lock(cfg), _client() as client:
            storage = _read(cfg)
            # Retain the issued registration if the one-time code expires so
            # the next sign-in can reuse it. The active account stays untouched.
            if ident not in storage["profiles"]:
                storage["profiles"][ident] = {}
                if not storage.get("current"):
                    storage["current"] = ident
                _write(cfg, storage)
            data = await _token(client, ident, grant_type="authorization_code",
                                code=code, code_verifier=self.verifier, redirect_uri=self.redirect_uri)
            identity = await _identity(client, data.get("id_token"), ident, self.nonce)
            existing = storage["profiles"][ident]
            if existing.get("subject", identity["sub"]) != identity["sub"]:
                raise ReaderError("ChatGPT returned a different account. Start a separate connection.")
            profile = _with_tokens(existing, data)
            if not _usable(profile):
                raise ReaderError("ChatGPT plan usage was not granted. Sign in again and allow plan usage.")
            profile.update(subject=identity["sub"], email=identity.get("email") or "",
                           models=await _list_models(client, profile["access_token"]))
            storage["profiles"][ident] = profile
            storage["current"] = ident
            _write(cfg, storage)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(120, connect=15), trust_env=False)


class _Reauthorize(ReaderError):
    """A revoked or expired OAuth grant cannot be reused."""


def _object(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


async def _token(client: httpx.AsyncClient, ident: str, **grant: str) -> dict:
    reply = await client.post(TOKEN, data={"client_id": ident, "resource": RESOURCE, **grant},
                              timeout=20)
    data = _object(reply)
    if data.get("error") in ("invalid_grant", "invalid_client"):
        raise _Reauthorize("This ChatGPT connection expired or was revoked. Sign in again in Getting ready.")
    if not reply.is_success or not data.get("access_token") or not isinstance(data["access_token"], str):
        raise ReaderError("OpenAI could not authorize this ChatGPT connection. Try again in Getting ready.")
    return data


async def _identity(client: httpx.AsyncClient, token: str | None, ident: str, nonce: str) -> dict:
    if not token:
        raise ReaderError("ChatGPT did not return a verifiable account.")
    reply = await client.get(JWKS, timeout=15)
    reply.raise_for_status()
    try:
        header = jwt.get_unverified_header(token)
        keys = _object(reply).get("keys", [])
        key = next(k for k in keys if k["kid"] == header["kid"])
        claims = jwt.decode(token, jwt.PyJWK.from_dict(key).key, algorithms=["RS256"],
                            audience=ident, issuer=ISSUER,
                            options={"require": ["exp", "sub", "nonce", "iss", "aud"]})
        if claims["nonce"] != nonce or claims.get("azp", ident) != ident:
            raise ValueError
        return claims
    except (jwt.PyJWTError, ValueError, KeyError, StopIteration, TypeError) as exc:
        raise ReaderError("Unpacman could not verify the ChatGPT account. Start sign-in again.") from exc


def _with_tokens(profile: dict, data: dict) -> dict:
    scopes = data.get("scope")
    expiry = data.get("expires_in")
    if (not isinstance(expiry, (int, float)) or not 0 < expiry <= 86400
            or str(data.get("token_type", "")).casefold() != "bearer"):
        raise ReaderError("OpenAI returned an incomplete ChatGPT connection.")
    return profile | {
        "access_token": data["access_token"], "refresh_token": data.get("refresh_token", ""),
        "scopes": scopes.split() if isinstance(scopes, str) else profile.get("scopes", []),
        "expires_at": time.time() + expiry,
    }


async def sign_out(cfg: Config) -> None:
    async with _lock(cfg), _client() as client:
        storage = _read(cfg)
        profile = _active(storage)
        refresh = profile.get("refresh_token")
        try:
            if refresh:
                # Keep local sign-out available even when OpenAI cannot be reached.
                with contextlib.suppress(httpx.HTTPError):
                    discovery = await client.get(DISCOVERY, timeout=8)
                    revoke = _object(discovery).get("revocation_endpoint", "")
                    if discovery.is_success and revoke == ISSUER + "/api/accounts/oauth/revoke":
                        await client.post(revoke, timeout=8, data={"token": refresh,
                                          "token_type_hint": "refresh_token",
                                          "client_id": storage["current"]})
        finally:
            if profile:
                _forget_tokens(profile)
                _write(cfg, storage)


def _forget_tokens(profile: dict) -> None:
    for key in ("access_token", "refresh_token", "scopes", "expires_at"):
        profile.pop(key, None)


async def _renew_or_get_access(cfg: Config, rejected: str) -> tuple[str, dict]:
    async with _lock(cfg):
        storage = _read(cfg)
        profile = _active(storage)
        if not _usable(profile):
            raise ReaderError("Continue with ChatGPT in Getting ready before reading.")
        token = profile["access_token"]
        if profile["expires_at"] > time.time() and token != rejected:
            return token, profile
        refresh = profile.get("refresh_token")
        try:
            if not refresh:
                raise _Reauthorize("The ChatGPT connection expired. Sign in again in Getting ready.")
            async with _client() as client:
                data = await _token(client, storage["current"], grant_type="refresh_token", refresh_token=refresh)
        except _Reauthorize:
            _forget_tokens(profile)
            _write(cfg, storage)
            raise
        renewed = _with_tokens(profile, data)
        storage["profiles"][storage["current"]] = renewed
        _write(cfg, storage)
        if not _usable(renewed):
            raise ReaderError("ChatGPT plan usage is disabled. Sign in again and allow plan usage.")
        return renewed["access_token"], renewed


async def _access(cfg: Config, rejected: str = "") -> tuple[str, dict]:
    # A stopped reading must not interrupt saving a rotated refresh token.
    task = asyncio.create_task(_renew_or_get_access(cfg, rejected))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        raise


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _inference_error(error: dict, status: int = 0) -> ReaderError:
    code = error.get("code")
    if code == "subscription_sharing_user_not_eligible":
        return ReaderError("The selected ChatGPT account or workspace cannot share its plan.")
    if code == "subscription_sharing_usage_limit_exceeded" or status == 429:
        return ReaderError("ChatGPT plan limit reached. Open Manage usage in Getting ready.")
    if code == "subscription_sharing_usage_unavailable" or status in (502, 503, 504):
        return ReaderError("ChatGPT plan usage is temporarily unavailable. Try again later.")
    if status == 401:
        return _Reauthorize("ChatGPT no longer accepts this connection. Sign in again in Getting ready.")
    return ReaderError("ChatGPT could not complete this request. Check the selected model and try again.")


async def _list_models(client: httpx.AsyncClient, token: str) -> list[dict]:
    response = await client.get(RESOURCE + "/models", headers=_headers(token), timeout=20)
    data = _object(response)
    if not response.is_success:
        raise _inference_error(data.get("error") or {}, response.status_code)
    models = [{"slug": m["slug"], "name": m.get("display_name") or m["slug"]}
              for m in data.get("models", []) if m.get("visibility") == "list" and m.get("slug")]
    if not models:
        raise ReaderError("No models are available through this ChatGPT connection.")
    return models


async def complete(cfg: Config, model: str, system: str, prompt: str, *,
                   effort: str, timeout: float | None) -> tuple[str, dict]:
    try:
        async with asyncio.timeout(timeout), _client() as client:
            token, profile = await _access(cfg)
            try:
                return await _response(client, token, profile, model, system, prompt, effort)
            except _Reauthorize:
                token, profile = await _access(cfg, rejected=token)
                return await _response(client, token, profile, model, system, prompt, effort)
    except (httpx.RequestError, TimeoutError) as exc:
        raise ReaderError("ChatGPT could not be reached or took too long.") from exc
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        if isinstance(exc, ReaderError):
            raise
        raise ReaderError("ChatGPT returned an invalid reply.") from exc


async def _response(client: httpx.AsyncClient, token: str, profile: dict, model: str,
                    system: str, prompt: str, effort: str) -> tuple[str, dict]:
    models = [m["slug"] for m in profile["models"]]
    if model == DEFAULT_MODEL:
        model = models[0]
    if model not in models:
        raise ReaderError("This model is unavailable for the selected ChatGPT plan. Choose another model.")
    body = {"model": model, "instructions": system, "input": [{"role": "user", "content": prompt}],
            "store": False, "stream": True}
    if effort in ("low", "medium", "high"):
        body["reasoning"] = {"effort": effort}
    chunks = []
    headers = _headers(token) | {"Accept": "text/event-stream"}
    async with client.stream("POST", RESOURCE + "/responses", headers=headers, json=body) as response:
        if not response.is_success:
            await response.aread()
            raise _inference_error(_object(response).get("error") or {}, response.status_code)
        async for line in response.aiter_lines():
            data = line[5:].strip() if line.startswith("data:") else ""
            if not data or data == "[DONE]":
                continue
            event = json.loads(data)
            kind = event.get("type")
            if kind == "response.output_text.delta":
                chunks.append(event["delta"])
            elif kind == "response.output_item.added" and event["item"]["type"] not in ("message", "reasoning"):
                raise ReaderError("ChatGPT attempted to use a tool during a text-only reading.")
            elif kind in ("response.failed", "error"):
                raise _inference_error((event.get("response") or {}).get("error") or event)
            elif kind == "response.incomplete":
                raise ReaderError("ChatGPT stopped before finishing its answer.")
            elif kind == "response.completed":
                answer = "".join(chunks)
                if not answer.strip():
                    raise ReaderError("ChatGPT returned an empty answer.")
                usage = event["response"].get("usage") or {}
                cached = int((usage.get("input_tokens_details") or {}).get("cached_tokens") or 0)
                counts = {"tok_in": max(0, int(usage.get("input_tokens") or 0) - cached),
                          "cache_read": cached, "tok_out": int(usage.get("output_tokens") or 0)}
                return answer, counts
    raise ReaderError("ChatGPT disconnected before finishing its answer.")
