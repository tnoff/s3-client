import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from s3_client import config_from_env
from s3_client import sync as s3_sync
from tests.helpers import CONFIG_FOR_SERVER, ENV, FakeServer, FakeStore


@pytest.fixture(autouse=True)
def no_proxy_env(monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def store(monkeypatch):
    for name in ('AWS_ENDPOINT_URL', 'AWS_SESSION_TOKEN', 'AWS_DEFAULT_REGION', 'AWS_MAX_ATTEMPTS',
                 'S3_CONNECT_TIMEOUT', 'S3_READ_TIMEOUT', 'S3_RETRY_BACKOFF'):
        monkeypatch.delenv(name, raising=False)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    fake = FakeStore()
    fake.real_pool = s3_sync._pool  # pylint: disable=protected-access
    monkeypatch.setattr(s3_sync, '_pool', fake)
    return fake


@pytest_asyncio.fixture(name='server')
async def server_fixture(monkeypatch):
    for name in ('AWS_ENDPOINT_URL', 'AWS_SESSION_TOKEN', 'AWS_DEFAULT_REGION', 'AWS_MAX_ATTEMPTS',
                 'S3_CONNECT_TIMEOUT', 'S3_READ_TIMEOUT'):
        monkeypatch.delenv(name, raising=False)
    fake = FakeServer()
    app = web.Application()
    app.router.add_route('*', '/{tail:.*}', fake.handle)
    async with TestServer(app) as test_server:
        for name, value in ENV.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv('AWS_ENDPOINT_URL_S3', f'http://{test_server.host}:{test_server.port}')
        monkeypatch.setenv('S3_RETRY_BACKOFF', '0')
        CONFIG_FOR_SERVER['config'] = config_from_env()
        yield fake
    CONFIG_FOR_SERVER.clear()
