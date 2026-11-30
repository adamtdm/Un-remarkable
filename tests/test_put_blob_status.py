"""put_blob must accept any 2xx: the cloud answers 202 Accepted for a blob it already holds."""

import asyncio

import httpx
import pytest

from rmcompanion.cloud.client import RMCloudClient, RMCloudError


def _client(status: int) -> RMCloudClient:
    client = RMCloudClient.__new__(RMCloudClient)
    client.settings = type("S", (), {"rm_sync_host": "https://sync.example"})()
    client._semaphore = asyncio.Semaphore(1)

    async def fake_request(method, url, headers=None, **kwargs):
        return httpx.Response(status, request=httpx.Request(method, url))

    client._request = fake_request  # type: ignore[method-assign]
    return client


@pytest.mark.parametrize("status", [200, 201, 202])
def test_put_blob_accepts_success_statuses(status):
    asyncio.run(_client(status).put_blob("abc", b"data", filename="x.pagedata"))


@pytest.mark.parametrize("status", [400, 412, 500])
def test_put_blob_raises_on_failure(status):
    with pytest.raises(RMCloudError):
        asyncio.run(_client(status).put_blob("abc", b"data", filename="x.pagedata"))
