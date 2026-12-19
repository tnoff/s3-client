import pytest
import pytest_asyncio
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from s3_client import config_from_env
from s3_client import sync as s3_sync
from tests.helpers import CONFIG_FOR_SERVER, ENV, FakeOciServer, FakeServer, FakeStore


@pytest.fixture(autouse=True)
def no_proxy_env(monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture(name='variant', params=['sync', 'async'])
def variant_fixture(request):
    return request.param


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


OCI_NAMESPACE = 'testns'
OCI_ENV_NAMES = ('S3_BACKEND', 'OCI_NAMESPACE', 'OCI_REGION', 'OCI_RESOURCE_PRINCIPAL_REGION', 'OCI_CLI_REGION',
                 'OCI_ENDPOINT_URL', 'OCI_RESOURCE_PRINCIPAL_RPST', 'OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM',
                 'OCI_CLI_TENANCY', 'OCI_CLI_USER', 'OCI_CLI_FINGERPRINT', 'OCI_CLI_KEY_FILE',
                 'AWS_ENDPOINT_URL_S3', 'AWS_ENDPOINT_URL', 'AWS_MAX_ATTEMPTS', 'S3_CONNECT_TIMEOUT', 'S3_READ_TIMEOUT')


@pytest.fixture(scope='session', name='oci_private_key')
def oci_private_key_fixture():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(name='oci_pem')
def oci_pem_fixture(tmp_path, oci_private_key):
    path = tmp_path / 'private.pem'
    path.write_bytes(oci_private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    return path


@pytest_asyncio.fixture(name='oci_server')
async def oci_server_fixture(monkeypatch, oci_private_key, oci_pem):
    for name in OCI_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    fake = FakeOciServer(oci_private_key.public_key(), OCI_NAMESPACE)
    app = web.Application()
    app.router.add_route('*', '/{tail:.*}', fake.handle)
    async with TestServer(app) as test_server:
        for name, value in {
                'S3_BACKEND': 'oci', 'OCI_NAMESPACE': OCI_NAMESPACE, 'OCI_REGION': 'us-sanjose-1',
                'OCI_ENDPOINT_URL': f'http://{test_server.host}:{test_server.port}',
                'OCI_CLI_TENANCY': 'ten', 'OCI_CLI_USER': 'usr', 'OCI_CLI_FINGERPRINT': 'fp',
                'OCI_CLI_KEY_FILE': str(oci_pem), 'S3_RETRY_BACKOFF': '0'}.items():
            monkeypatch.setenv(name, value)
        yield fake


_SPANS = InMemorySpanExporter()
_READING = []


@pytest.fixture(name='spans')
def spans_fixture():
    '''The spans finished during the test (the contract plugin owns the global tracer provider; this reads along)'''
    if not _READING:
        trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(_SPANS))
        _READING.append(True)
    _SPANS.clear()
    return _SPANS
