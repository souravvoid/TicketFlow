"""Basic waiting-room admission with capacity=2."""

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from tests.conftest import test_settings as make_test_settings


@pytest.fixture
async def capped_app(clean_db):
    application = create_app(make_test_settings(waiting_room_capacity=2))
    try:
        yield application
    finally:
        await application.state.redis_client.aclose()
        await application.state.engine.dispose()


async def test_waiting_room_admission_and_leave(capped_app, show_id):
    transport = ASGITransport(app=capped_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:

        async def join(user):
            return await client.post(
                "/api/v1/waiting-room/join", json={"show_id": str(show_id)}, headers={"X-User-Id": user}
            )

        r1 = (await join("w1")).json()
        r2 = (await join("w2")).json()
        r3 = (await join("w3")).json()
        assert r1["position"] == 0 and r1["admitted"] is True
        assert r2["position"] == 1 and r2["admitted"] is True
        assert r3["position"] == 2 and r3["admitted"] is False and r3["total_waiting"] == 3

        # Re-join is idempotent (same position, no duplicate member).
        assert (await join("w3")).json()["position"] == 2

        leave = await client.delete(
            f"/api/v1/waiting-room/{show_id}/leave", headers={"X-User-Id": "w1"}
        )
        assert leave.status_code == 204
        status = await client.get(
            f"/api/v1/waiting-room/{show_id}/status", headers={"X-User-Id": "w3"}
        )
        assert status.json()["position"] == 1 and status.json()["admitted"] is True
