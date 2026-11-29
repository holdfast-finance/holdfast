"""Ledger refresh endpoints with a synthetic request context and a recording queue."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError

from app.api import errors
from app.api.deps import get_arq_pool, get_context, get_principal
from app.api.routes_ledger_status import router
from app.schemas.ledger_status import LedgerStatusOut
from app.services import refresh
from app.services.errors import ApiError
from app.services.jobs import EnqueueResult
from app.services.sessions import Principal
from tests.jobs.test_job_runs import RecordingQueue


@pytest.fixture
async def api() -> AsyncIterator[tuple[AsyncClient, Principal, RecordingQueue]]:
    app = FastAPI()
    errors.install(app)
    app.include_router(router, prefix="/api")
    principal = Principal(
        session_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        household_id=uuid.uuid4(),
        person_id=uuid.uuid4(),
        role="member",
        email="member@example.test",
        reauth_at=None,
    )
    queue = RecordingQueue()

    async def authenticate() -> Principal:
        raise ApiError("unauthenticated", "Sign in first.")

    # A mocked service accepts the fixture's factory sentinel.
    class Context:
        factory = object()

    app.dependency_overrides[get_principal] = authenticate

    async def context() -> Context:
        return Context()

    async def get_queue() -> RecordingQueue:
        return queue

    async def authenticated() -> Principal:
        return principal

    app.dependency_overrides[get_context] = context
    app.dependency_overrides[get_arq_pool] = get_queue
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/ledger/status")).status_code == 401
        assert (await client.post("/api/ledger/refresh")).status_code == 401
        app.dependency_overrides[get_principal] = authenticated
        yield client, principal, queue


async def test_status_uses_person_scope(
    api: tuple[AsyncClient, Principal, RecordingQueue], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, principal, _ = api
    status = AsyncMock(
        return_value=LedgerStatusOut(refresh=None, transfer_review_count=2, recurring_count=0)
    )
    monkeypatch.setattr(refresh, "ledger_status", status)
    response = await client.get("/api/ledger/status")
    assert response.status_code == 200
    assert response.json() == {"refresh": None, "transfer_review_count": 2, "recurring_count": 0}
    assert status.await_args.args[1:] == (principal.household_id, principal.person_id)


async def test_manual_refresh_returns_accepted_or_queue_unavailable(
    api: tuple[AsyncClient, Principal, RecordingQueue], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, principal, queue = api
    run_id = uuid.uuid4()
    request = AsyncMock(side_effect=[EnqueueResult(run_id, True, "queued"), RedisConnectionError()])
    monkeypatch.setattr(refresh, "request_refresh", request)
    response = await client.post("/api/ledger/refresh")
    assert response.status_code == 202
    assert response.json() == {"run_id": str(run_id), "status": "queued", "created": True}
    assert request.await_args.args[1:] == (queue, principal.household_id)
    assert request.await_args.kwargs == {"manual": True}
    response = await client.post("/api/ledger/refresh")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "server_error"
