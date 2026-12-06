import urllib3
import pytest

from s3_client import config_from_env
from s3_client import sync as s3_sync
from tests.helpers import ENV


def make_pool(endpoint='https://objects.example.com'):
    return s3_sync._pool(config_from_env({**ENV, 'AWS_ENDPOINT_URL_S3': endpoint}))  # pylint: disable=protected-access


def test_no_proxy_variables_connects_directly():
    assert not isinstance(make_pool(), urllib3.ProxyManager)


def test_https_proxy_is_used_for_an_https_endpoint(monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.internal:3128')
    pool = make_pool()
    assert isinstance(pool, urllib3.ProxyManager)
    assert pool.proxy.host == 'proxy.internal'
    assert pool.proxy.port == 3128
    assert pool.connection_pool_kw['retries'].total == 4


def test_http_proxy_is_used_for_an_http_endpoint_only(monkeypatch):
    monkeypatch.setenv('HTTP_PROXY', 'http://proxy.internal:3128')
    assert isinstance(make_pool('http://objects.example.com'), urllib3.ProxyManager)
    assert not isinstance(make_pool('https://objects.example.com'), urllib3.ProxyManager)


def test_lowercase_variable_is_read(monkeypatch):
    monkeypatch.setenv('https_proxy', 'http://proxy.internal:3128')
    assert isinstance(make_pool(), urllib3.ProxyManager)


def test_proxy_without_scheme_is_http(monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'proxy.internal:3128')
    pool = make_pool()
    assert (pool.proxy.scheme, pool.proxy.host, pool.proxy.port) == ('http', 'proxy.internal', 3128)


@pytest.mark.parametrize('no_proxy', ['objects.example.com', '.example.com', 'other.test,objects.example.com'])
def test_no_proxy_skips_the_proxy(monkeypatch, no_proxy):
    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.internal:3128')
    monkeypatch.setenv('NO_PROXY', no_proxy)
    assert not isinstance(make_pool(), urllib3.ProxyManager)


def test_no_proxy_not_matching_keeps_the_proxy(monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.internal:3128')
    monkeypatch.setenv('NO_PROXY', 'localhost,other.test')
    assert isinstance(make_pool(), urllib3.ProxyManager)


def test_credentials_become_a_proxy_authorization_header(monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'http://us%40er:p%3Ass@proxy.internal:3128')
    pool = make_pool()
    # base64 of "us@er:p:ss"
    assert pool.proxy_headers == {'proxy-authorization': 'Basic dXNAZXI6cDpzcw=='}
    assert pool.proxy.auth is None
    assert pool.proxy.host == 'proxy.internal'


def test_proxy_url_without_credentials_sends_no_header(monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.internal:3128')
    assert make_pool().proxy_headers == {}
