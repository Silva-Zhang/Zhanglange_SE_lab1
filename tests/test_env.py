"""Check the local toolchain independently of ticket business logic."""
import httpx
import pytest

from scripts.check_env import make_probe


@pytest.fixture
def anyio_backend():
    """Run tests on the same event loop backend as the Windows server."""
    return "asyncio"


def client_for(path):
    """Send requests directly to FastAPI without occupying a local port."""
    transport = httpx.ASGITransport(app=make_probe(path))
    return httpx.AsyncClient(transport=transport, base_url="http://test")


@pytest.mark.anyio
async def test_persistence(tmp_path):
    path = tmp_path / "check.db"
    async with client_for(path) as client:
        assert (await client.get("/health")).json()["rows"] == 0
        for value in (0, 48000, 1000000):
            response = await client.post("/probe", json={"value": value})
            assert response.status_code == 201
            assert response.json()["value"] == value
    async with client_for(path) as client:
        assert (await client.get("/health")).json()["rows"] == 3


@pytest.mark.anyio
@pytest.mark.parametrize("value", [-1, 1000001, True, "48000", 4.5, None])
async def test_bad_prices_never_written(tmp_path, value):
    async with client_for(tmp_path / "check.db") as client:
        assert (await client.post("/probe", json={"value": value})).status_code == 422
        assert (await client.get("/health")).json()["rows"] == 0

