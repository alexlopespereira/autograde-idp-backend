import httpx
import pytest

from app.main import VERSION, app


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/health", "/healthz"])
async def test_healthz_returns_ok(path: str) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(path)

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": VERSION}
    assert "X-Correlation-Id" in response.headers
