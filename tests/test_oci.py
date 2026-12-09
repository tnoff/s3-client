import base64
import hashlib
import importlib
import logging
import subprocess
import sys

import pytest

import s3_client
from s3_client import oci as s3_oci
from s3_client import (
    ObjectInfo, ObjectStorageException, OciConfig, PreconditionFailed, S3Config, config_from_env, key_with_digest,
    content_digest,
)
from s3_client.protocol import OciProtocol, protocol_for
from tests.conftest import OCI_NAMESPACE
from tests.helpers import call

# ---------------------------------------------------------------------------
# Every call, synchronous and asyncio, against a signature-checking Object Storage stand-in.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_round_trip_through_every_call(oci_server, variant, tmp_path):
    assert await call(variant, 'put_bytes', 'bucket', 'queue/song one.mp3', b'hello oci', content_type='audio/mpeg')
    info = await call(variant, 'head_object', 'bucket', 'queue/song one.mp3')
    assert (info.size, info.content_type) == (9, 'audio/mpeg')
    assert info.etag and info.last_modified
    assert await call(variant, 'get_bytes', 'bucket', 'queue/song one.mp3') == b'hello oci'
    assert await call(variant, 'get_file', 'bucket', 'queue/song one.mp3', tmp_path / 'out.mp3')
    assert (tmp_path / 'out.mp3').read_bytes() == b'hello oci'
    listed = await call(variant, 'list_objects', 'bucket', 'queue/')
    assert [(o['key'], o['size']) for o in listed] == [('queue/song one.mp3', 9)]
    assert await call(variant, 'delete_file', 'bucket', 'queue/song one.mp3')
    assert await call(variant, 'head_object', 'bucket', 'queue/song one.mp3') is None
    assert not oci_server.bad_signatures
    assert set(oci_server.key_ids) == {'ten/usr/fp'}

@pytest.mark.asyncio
async def test_a_file_is_streamed_up_and_signed_with_its_hash(oci_server, variant, tmp_path):
    source = tmp_path / 'in.bin'
    source.write_bytes(b'x' * 100_000)
    assert await call(variant, 'upload_file', 'bucket', source, 'big.bin')
    assert oci_server.objects[('bucket', 'big.bin')]['body'] == b'x' * 100_000
    empty = tmp_path / 'empty.bin'
    empty.write_bytes(b'')
    assert await call(variant, 'upload_file', 'bucket', empty, 'empty.bin')
    assert oci_server.objects[('bucket', 'empty.bin')]['body'] == b''
    assert await call(variant, 'put_bytes', 'bucket', 'empty2', b'')
    assert oci_server.objects[('bucket', 'empty2')]['body'] == b''
    assert not oci_server.bad_signatures

@pytest.mark.parametrize('key, path', [
    ('a b', '/o/a%20b'),
    ('dir/a+b', '/o/dir%2Fa%2Bb'),
    ('café/日本.mp3', '/o/caf%C3%A9%2F%E6%97%A5%E6%9C%AC.mp3'),
    ('100%', '/o/100%25'),
    ('a/../b', '/o/a%2F..%2Fb'),
])
@pytest.mark.asyncio
async def test_the_whole_key_is_encoded_as_signed(oci_server, variant, key, path):
    await call(variant, 'put_bytes', 'bucket', key, b'x')
    assert await call(variant, 'get_bytes', 'bucket', key) == b'x'
    assert {c['path'] for c in oci_server.calls} == {f'/n/{OCI_NAMESPACE}/b/bucket{path}'}
    assert not oci_server.bad_signatures

@pytest.mark.parametrize('key', ['.', '..'])
@pytest.mark.asyncio
async def test_a_key_an_http_client_would_resolve_is_refused(oci_server, variant, key):
    with pytest.raises(ObjectStorageException, match='resolved'):
        await call(variant, 'put_bytes', 'bucket', key, b'x')
    assert not oci_server.calls

@pytest.mark.asyncio
async def test_deleting_a_missing_object_succeeds_as_it_does_on_s3(oci_server, variant):
    assert await call(variant, 'delete_file', 'bucket', 'never-there')
    assert [c['method'] for c in oci_server.calls] == ['DELETE']
    await call(variant, 'put_bytes', 'bucket', 'k', b'x')
    assert await call(variant, 'delete_file', 'bucket', 'k')
    assert await call(variant, 'delete_file', 'bucket', 'k')

@pytest.mark.parametrize('status, body, code', [
    (404, b'{"code": "BucketNotFound", "message": "no bucket"}', 'BucketNotFound'),
    (403, b'{"code": "NotAuthorizedOrNotFound", "message": "no"}', 'NotAuthorizedOrNotFound'),
    (404, b'', None),
])
@pytest.mark.asyncio
async def test_any_other_failed_delete_still_raises(oci_server, variant, status, body, code):
    oci_server.answers.append((status, body, {}))
    with pytest.raises(ObjectStorageException, match='Error deleting file') as caught:
        await call(variant, 'delete_file', 'bucket', 'k')
    assert (caught.value.status, caught.value.code) == (status, code)

@pytest.mark.asyncio
async def test_a_listing_follows_start_across_pages_newest_first(oci_server, variant, monkeypatch):
    monkeypatch.setattr(s3_oci, 'LISTING_PAGE_SIZE', '2')
    for name in ('p/a', 'p/b', 'p/c', 'p/d', 'p/e', 'other'):
        await call(variant, 'put_bytes', 'bucket', name, name.encode())
    listed = await call(variant, 'list_objects', 'bucket', 'p/')
    assert sorted(o['key'] for o in listed) == ['p/a', 'p/b', 'p/c', 'p/d', 'p/e']
    assert [o['last_modified'] for o in listed] == sorted((o['last_modified'] for o in listed), reverse=True)
    pages = [c['path'] for c in oci_server.calls if c['method'] == 'GET']
    assert len(pages) == 3 and 'start=p%2Fc' in pages[1]
    assert await call(variant, 'list_objects', 'bucket', 'nothing') == []
    assert len(await call(variant, 'list_objects', 'bucket', '')) == 6   # no prefix: none is sent

@pytest.mark.asyncio
async def test_a_listing_that_is_not_json_is_an_error(oci_server, variant):
    oci_server.answers.append((200, b'<not json>', {}))
    with pytest.raises(ObjectStorageException, match='Error listing objects'):
        await call(variant, 'list_objects', 'bucket', 'p/')

@pytest.mark.asyncio
async def test_conditional_writes_are_preconditions(oci_server, variant):
    await call(variant, 'put_bytes', 'bucket', 'k', b'one', if_none_match='*')
    with pytest.raises(PreconditionFailed) as caught:
        await call(variant, 'put_bytes', 'bucket', 'k', b'two', if_none_match='*')
    assert (caught.value.status, caught.value.code) == (412, 'IfNoneMatchFailed')
    assert oci_server.objects[('bucket', 'k')]['body'] == b'one'
    etag = (await call(variant, 'head_object', 'bucket', 'k')).etag
    await call(variant, 'put_bytes', 'bucket', 'k', b'three', if_match=etag)
    with pytest.raises(PreconditionFailed, match='IfMatchFailed') as caught:
        await call(variant, 'put_bytes', 'bucket', 'k', b'four', if_match=etag)
    assert caught.value.code == 'IfMatchFailed'
    assert oci_server.objects[('bucket', 'k')]['body'] == b'three'
    # the ETag goes out as OCI gives it, without the quotes S3 wants around one
    assert oci_server.calls[-1]['headers']['If-Match'] == etag
    assert not oci_server.bad_signatures

@pytest.mark.asyncio
async def test_an_error_keeps_the_code_message_and_request_id(oci_server, variant):
    with pytest.raises(ObjectStorageException) as caught:
        await call(variant, 'get_bytes', 'bucket', 'missing')
    error = caught.value
    assert (error.status, error.code) == (404, 'ObjectNotFound')
    assert error.message == "The object 'missing' was not found in the bucket 'bucket'"
    assert error.request_id.startswith('req-')
    assert error.headers['opc-request-id'] == error.request_id
    assert str(error) == f"Error downloading object: GET bucket/missing returned 404 ObjectNotFound: {error.message}"
    assert 'ObjectNotFound' in error.body

@pytest.mark.asyncio
async def test_throttling_and_server_errors_are_retried_and_signed_afresh(oci_server, variant):
    oci_server.answers.extend([(503, b'', {}), (429, b'{"code": "TooManyRequests"}', {})])
    assert await call(variant, 'put_bytes', 'bucket', 'k', b'x')
    assert [c['method'] for c in oci_server.calls] == ['PUT'] * 3
    assert not oci_server.bad_signatures

@pytest.mark.asyncio
async def test_an_oci_etag_is_not_checked_as_an_md5_but_the_keys_digest_still_is(oci_server, variant, tmp_path, caplog):
    key = key_with_digest('song.mp3', content_digest(b'right'))
    await call(variant, 'put_bytes', 'bucket', key, b'right')
    with caplog.at_level(logging.WARNING):
        await call(variant, 'get_file', 'bucket', key, tmp_path / 'ok')
    assert 'checksum mismatch' not in caplog.text
    oci_server.objects[('bucket', key)]['body'] = b'wrong'
    with pytest.raises(ObjectStorageException, match='Checksum mismatch'):
        await call(variant, 'get_file', 'bucket', key, tmp_path / 'bad')
    assert not (tmp_path / 'bad').exists()

@pytest.mark.asyncio
async def test_head_object_reads_the_headers(oci_server, variant):
    oci_server.answers.append((200, b'', {'Content-Length': '1234', 'ETag': 'abc', 'Content-Type': 'audio/mpeg',
                                          'Last-Modified': 'Wed, 01 Jan 2025 10:00:00 GMT'}))
    info = await call(variant, 'head_object', 'bucket', 'a.mp3')
    assert (info.size, info.etag, info.content_type) == (1234, 'abc', 'audio/mpeg')
    assert isinstance(info, ObjectInfo)

# ---------------------------------------------------------------------------
# The principal
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_resource_principal_signs_as_the_token_and_is_read_again_as_it_rotates(oci_server, variant, tmp_path, monkeypatch, oci_pem):
    rpst = tmp_path / 'rpst'
    rpst.write_text('token-one\n')
    monkeypatch.setenv('OCI_RESOURCE_PRINCIPAL_RPST', str(rpst))
    monkeypatch.setenv('OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM', str(oci_pem))
    monkeypatch.delenv('OCI_CLI_USER')
    await call(variant, 'put_bytes', 'bucket', 'k', b'x')
    rpst.write_text('token-two\n')
    await call(variant, 'head_object', 'bucket', 'k')
    assert oci_server.key_ids == ['ST$token-one', 'ST$token-two']
    assert not oci_server.bad_signatures

@pytest.mark.asyncio
async def test_unreadable_principal_files_are_named(oci_server, variant, tmp_path, monkeypatch):
    monkeypatch.setenv('OCI_RESOURCE_PRINCIPAL_RPST', str(tmp_path / 'absent'))
    monkeypatch.setenv('OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM', str(tmp_path / 'absent.pem'))
    with pytest.raises(ObjectStorageException, match='Cannot read the OCI principal'):
        await call(variant, 'put_bytes', 'bucket', 'k', b'x')
    assert not oci_server.calls

@pytest.mark.asyncio
async def test_a_key_file_that_is_not_a_key_is_named(oci_server, variant, oci_pem):
    oci_pem.write_text('not a pem')
    with pytest.raises(ObjectStorageException, match='Cannot read the OCI principal'):
        await call(variant, 'put_bytes', 'bucket', 'k', b'x')

def test_without_cryptography_using_oci_names_the_extra(monkeypatch, oci_pem):
    config = OciConfig('http://x', 'r', 'ns', oci_pem, tenancy='t', user='u', fingerprint='f')
    for name in ('cryptography', 'cryptography.hazmat.primitives', 'cryptography.hazmat.primitives.asymmetric'):
        monkeypatch.setitem(sys.modules, name, None)
    importlib.reload(s3_oci)   # importing the module is fine without the extra
    try:
        with pytest.raises(ObjectStorageException, match=r's3-client\[oci\]'):
            protocol_for(config).prepare_request('GET', 'b', 'k', None, hashlib.sha256(b'').hexdigest(), None, 0)
    finally:
        monkeypatch.undo()
        importlib.reload(s3_oci)

# ---------------------------------------------------------------------------
# Configuration and the protocol itself
# ---------------------------------------------------------------------------

OCI_ENV = {'S3_BACKEND': 'oci', 'OCI_NAMESPACE': 'ns', 'OCI_REGION': 'us-sanjose-1',
           'OCI_CLI_TENANCY': 't', 'OCI_CLI_USER': 'u', 'OCI_CLI_FINGERPRINT': 'f', 'OCI_CLI_KEY_FILE': '/k.pem'}

def test_an_api_key_config_from_the_environment():
    config = config_from_env(OCI_ENV)
    assert config == OciConfig(endpoint='https://objectstorage.us-sanjose-1.oraclecloud.com', region='us-sanjose-1',
                               namespace='ns', private_key_path=config.private_key_path, tenancy='t', user='u',
                               fingerprint='f')
    assert str(config.private_key_path) == '/k.pem' and config.rpst_path is None
    assert isinstance(protocol_for(config), OciProtocol)

def test_a_resource_principal_config_as_the_pods_set_it():
    env = {'S3_BACKEND': 'OCI', 'OCI_NAMESPACE': 'ns', 'OCI_RESOURCE_PRINCIPAL_REGION': 'us-sanjose-1',
           'OCI_RESOURCE_PRINCIPAL_RPST': '/rpst', 'OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM': '/pem',
           'OCI_ENDPOINT_URL': 'http://localhost:9/', 'AWS_MAX_ATTEMPTS': '2', 'S3_RETRY_BACKOFF': '0'}
    config = config_from_env(env)
    assert (str(config.rpst_path), str(config.private_key_path)) == ('/rpst', '/pem')
    assert config.endpoint == 'http://localhost:9'
    assert (config.max_attempts, config.retry_backoff) == (2, 0)

@pytest.mark.parametrize('drop, message', [
    ('OCI_NAMESPACE', 'OCI_NAMESPACE'),
    ('OCI_REGION', 'region'),
    ('OCI_CLI_FINGERPRINT', 'needs a principal'),
])
def test_an_incomplete_oci_environment_says_what_is_missing(drop, message):
    with pytest.raises(ObjectStorageException, match=message):
        config_from_env({k: v for k, v in OCI_ENV.items() if k != drop})

def test_an_unknown_backend_is_refused():
    with pytest.raises(ObjectStorageException, match='S3_BACKEND must be s3 or oci'):
        config_from_env({**OCI_ENV, 'S3_BACKEND': 'gcs'})

def test_the_default_backend_is_still_s3():
    config = config_from_env({'AWS_ACCESS_KEY_ID': 'k', 'AWS_SECRET_ACCESS_KEY': 's'})
    assert isinstance(config, S3Config)
    assert s3_client.OciConfig is OciConfig

@pytest.mark.parametrize('content, headers, fields', [
    (b'{"code": "NotFound", "message": "gone"}', {'Opc-Request-Id': 'r1'}, ('NotFound', 'gone', 'r1')),
    (b'{"code": "X"}', {}, ('X', None, None)),
    (b'', {'opc-request-id': 'r2'}, (None, None, 'r2')),
    (b'<xml/>', None, (None, None, None)),
    (b'[1, 2]', {}, (None, None, None)),
])
def test_error_answers_are_read_as_json_with_the_request_id_from_the_header(content, headers, fields):
    assert tuple(s3_oci.error_fields(content, headers).values()) == fields

def test_the_signature_is_over_the_headers_the_sdk_signs(oci_pem, oci_private_key):
    config = OciConfig('http://localhost:9', 'r', 'ns', oci_pem, tenancy='t', user='u', fingerprint='f')
    payload = hashlib.sha256(b'hello').hexdigest()
    url, headers = protocol_for(config).prepare_request('PUT', 'b', 'k', [('a', 'b c')], payload, {'Content-Type': 'text/plain'}, 5)
    assert url == 'http://localhost:9/n/ns/b/b/o/k?a=b%20c'
    assert 'host' not in headers
    assert 'headers="date (request-target) host content-length content-type x-content-sha256"' in headers['authorization']
    assert headers['x-content-sha256'] == base64.b64encode(hashlib.sha256(b'hello').digest()).decode()
    assert 'content-length' not in headers   # signed, but the transport sends it
    assert headers['content-type'] == 'text/plain'
    _, get_headers = protocol_for(config).prepare_request('GET', 'b', 'k', None, payload, None, 0)
    assert 'headers="date (request-target) host"' in get_headers['authorization']
    assert 'x-content-sha256' not in get_headers

# Runs in a clean interpreter where cryptography cannot be imported, as in an install without the `oci` extra.
WITHOUT_CRYPTOGRAPHY = '''
import sys
for name in ('cryptography', 'cryptography.hazmat', 'cryptography.hazmat.primitives'):
    sys.modules[name] = None
import s3_client
from s3_client import config_from_env, put_bytes
assert 'cryptography' not in {name for name, mod in sys.modules.items() if mod is not None}
print(type(config_from_env({'AWS_ACCESS_KEY_ID': 'k', 'AWS_SECRET_ACCESS_KEY': 's'})).__name__)
try:
    put_bytes('b', 'k', b'x', config=config_from_env({'S3_BACKEND': 'oci', 'OCI_NAMESPACE': 'n', 'OCI_REGION': 'r',
                                                      'OCI_CLI_TENANCY': 't', 'OCI_CLI_USER': 'u',
                                                      'OCI_CLI_FINGERPRINT': 'f', 'OCI_CLI_KEY_FILE': '/k.pem'}))
except s3_client.ObjectStorageException as e:
    print(e)
'''

def test_an_install_without_the_oci_extra_still_makes_s3_calls_and_explains_oci():
    result = subprocess.run([sys.executable, '-c', WITHOUT_CRYPTOGRAPHY], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == 'S3Config'
    assert 'install s3-client[oci]' in result.stdout
