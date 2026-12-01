"""HTTP client for the local Holdfast API.

The cookie stays in the client and the session file. Request and response
bodies are not logged. Redirects are not followed, so the cookie cannot walk
onto another host. ``trust_env`` is off, so a proxy in the environment does
not see the traffic.
"""

from __future__ import annotations

import json

import httpx

from app import __version__
from app.console.errors import ControlError
from app.console.store import SavedSession

COOKIE_NAME = "hf_session"
_MAX_BODY = 2_000_000
_TIMEOUT = httpx.Timeout(10.0)  # money-lint: allow http timeout seconds, not money


def _safe_message(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 160:
        return None
    if any(ord(ch) < 32 for ch in value):
        return None
    return value


def _refusal(response: httpx.Response) -> ControlError:
    if len(response.content) > _MAX_BODY:
        return ControlError("The server's answer was too large.")
    if response.status_code == 401:
        return ControlError("Sign in first.")
    message: str | None = None
    try:
        payload = response.json()
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = _safe_message(error.get("message"))
    if message is not None:
        return ControlError(message)
    return ControlError(f"The server answered {response.status_code}.")


class ApiClient:
    def __init__(self, session: SavedSession, transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(
            base_url=session.base_url,
            verify=not session.insecure,
            timeout=_TIMEOUT,
            follow_redirects=False,
            trust_env=False,
            headers={
                "user-agent": f"holdfast-console/{__version__}",
                "accept": "application/json",
            },
            transport=transport,
        )
        if session.cookie:
            self._http.cookies.set(COOKIE_NAME, session.cookie)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> ApiClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, object] | None = None,
    ) -> httpx.Response:
        headers: dict[str, str] = {}
        if method != "GET":
            headers["x-holdfast-csrf"] = "1"
        try:
            response = self._http.request(
                method, path, params=params, json=json_body, headers=headers
            )
        except httpx.HTTPError as exc:
            text = str(exc).lower()
            if "certificate" in text or "ssl" in text:
                raise ControlError(
                    "The server certificate was not trusted. Pass --insecure on a read "
                    "command, or on auth login, only if you mean to skip that check."
                ) from None
            raise ControlError("The server did not answer.") from None
        if response.is_redirect:
            raise ControlError("The server redirected the request. Refusing to follow it.")
        return response

    def get_json(self, path: str, params: dict[str, str] | None = None) -> object:
        response = self.send("GET", path, params=params)
        if response.status_code >= 400:
            raise _refusal(response)
        if len(response.content) > _MAX_BODY:
            raise ControlError("The server's answer was too large.")
        try:
            body: object = response.json()
        except json.JSONDecodeError:
            raise ControlError("The server's answer was not JSON.") from None
        return body

    def post_json(self, path: str, body: dict[str, object]) -> httpx.Response:
        response = self.send("POST", path, json_body=body)
        if response.status_code >= 400:
            raise _refusal(response)
        return response

    def post_empty(self, path: str) -> None:
        response = self.send("POST", path)
        if response.status_code >= 400:
            raise _refusal(response)

    @staticmethod
    def take_cookie(response: httpx.Response) -> str | None:
        for header in response.headers.get_list("set-cookie"):
            name, _, rest = header.partition("=")
            if name.strip() != COOKIE_NAME:
                continue
            value = rest.split(";", 1)[0].strip()
            if value:
                return value
        return None
