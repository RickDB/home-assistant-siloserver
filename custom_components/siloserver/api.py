"""Async client for SiloServer's native HTTP API."""

from __future__ import annotations

import time
import uuid
from typing import Any

from aiohttp import ClientError, ClientResponse, ClientSession


class SiloError(Exception):
    """Base Silo API error."""


class SiloAuthenticationError(SiloError):
    """Authentication failed."""


class SiloConnectionError(SiloError):
    """The server could not be reached."""


class SiloPermissionError(SiloError):
    """Silo refused the request for the signed-in account (HTTP 403)."""


class SiloApiClient:
    """Small client for the native /api/v2 Silo API."""

    def __init__(
        self,
        session: ClientSession,
        base_url: str,
        *,
        verify_ssl: bool = True,
        access_token: str | None = None,
        refresh_token: str | None = None,
    ) -> None:
        self._session = session
        self.base_url = base_url.rstrip("/")
        self.verify_ssl = verify_ssl
        self.access_token = access_token
        self.refresh_token = refresh_token
        # Once an account has household profiles, Silo only grants admin access
        # to requests that name the primary profile in X-Profile-Id.
        self.profile_id: str | None = None
        self._profile_resolved = False

    async def _request(
        self, method: str, path: str, *, retry_auth: bool = True, **kwargs: Any
    ) -> Any:
        if not path.startswith(("/auth/", "/profiles")):
            await self._async_ensure_profile()
        headers = dict(kwargs.pop("headers", {}))
        headers.setdefault("User-Agent", "Home Assistant SiloServer")
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        if self.profile_id and not path.startswith("/auth/"):
            headers["X-Profile-Id"] = self.profile_id
        try:
            response = await self._session.request(
                method,
                f"{self.base_url}/api/v2{path}",
                headers=headers,
                ssl=self.verify_ssl,
                **kwargs,
            )
        except ClientError as err:
            raise SiloConnectionError(str(err)) from err

        if response.status == 401 and retry_auth and self.refresh_token:
            response.release()
            await self.async_refresh_token()
            return await self._request(method, path, retry_auth=False, **kwargs)
        return await self._decode(response)

    @staticmethod
    async def _decode(response: ClientResponse) -> Any:
        if response.status == 401:
            raise SiloAuthenticationError("Silo rejected the credentials (401)")
        if response.status == 403:
            try:
                body = await response.json()
                detail = body.get("detail") or body.get("title")
            except (ValueError, ClientError):
                detail = None
            raise SiloPermissionError(detail or "Silo denied the request (403)")
        if response.status >= 400:
            try:
                body = await response.json()
                detail = body.get("detail") or body.get("message") or body.get("error")
            except (ValueError, ClientError):
                detail = await response.text()
            raise SiloError(detail or f"Silo API returned HTTP {response.status}")
        if response.status == 204:
            return None
        return await response.json()

    async def async_login(self, username: str, password: str) -> dict[str, Any]:
        data = await self._request(
            "POST",
            "/auth/login",
            retry_auth=False,
            json={"username": username, "password": password},
        )
        self.access_token = data["access_token"]
        self.refresh_token = data["refresh_token"]
        return data

    async def async_refresh_token(self) -> None:
        if not self.refresh_token:
            raise SiloAuthenticationError("No refresh token is available")
        data = await self._request(
            "POST",
            "/auth/refresh",
            retry_auth=False,
            json={"refresh_token": self.refresh_token},
        )
        self.access_token = data["access_token"]
        self.refresh_token = data["refresh_token"]

    async def _async_ensure_profile(self) -> None:
        """Find the account's primary profile once, so admin calls can name it."""
        if self._profile_resolved or not self.access_token:
            return
        self._profile_resolved = True
        try:
            data = await self._request("GET", "/profiles")
        except (SiloAuthenticationError, SiloConnectionError):
            self._profile_resolved = False
            raise
        except SiloError:
            # Servers without household profiles: send no profile header.
            return
        items = data.get("items", []) if isinstance(data, dict) else data or []
        primary = next((p for p in items if p.get("is_primary")), None)
        self.profile_id = primary["id"] if primary else None

    async def async_me(self) -> dict[str, Any]:
        return await self._request("GET", "/auth/me")

    async def _paged(self, path: str, *, paginate: bool = True) -> list[dict[str, Any]]:
        """Collect every item of a cursor-paginated v2 list endpoint."""
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(50):
            params = {}
            if paginate:
                params["limit"] = "200"
                if cursor:
                    params["cursor"] = cursor
            data = await self._request("GET", path, params=params)
            if isinstance(data, list):
                return data
            items.extend(data.get("items") or [])
            page = data.get("page") or {}
            cursor = page.get("next_cursor")
            if not paginate or not page.get("has_more") or not cursor:
                break
        return items

    async def async_sessions(self) -> list[dict[str, Any]]:
        return await self._paged("/admin/sessions")

    async def async_libraries(self) -> list[dict[str, Any]]:
        return await self._paged("/libraries", paginate=False)

    async def async_scan(self, library_id: str | int) -> None:
        """Start a full scan of one library."""
        await self._request("POST", "/scan", json={"library_id": str(library_id)})

    async def async_control(self, session_id: str, command: str) -> None:
        """Send a realtime playback command to an active session."""
        await self._request(
            "POST",
            f"/admin/sessions/{session_id}/{command}",
            json={
                "command_id": str(uuid.uuid4()),
                # Must increase per session; wall-clock ms stays monotonic across restarts.
                "sequence": time.time_ns() // 1_000_000,
                "reason": "Home Assistant",
            },
        )
