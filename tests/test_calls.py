import asyncio
import base64
import hashlib
from datetime import datetime, timezone

import pytest

import s3_client
from s3_client import aio as s3_aio
from s3_client import (
    ObjectDigestMismatch, ObjectInfo, ObjectStorageException, PreconditionFailed,
    config_from_env, content_digest, key_with_digest,
)
from tests.helpers import patch_everywhere

# ---------------------------------------------------------------------------
# Every call, synchronous and asyncio, against the signature-checking server above. The synchronous
# calls block, so they run in a thread to leave the server's event loop free.
# ---------------------------------------------------------------------------

@pytest.fixture(name='variant', params=['sync', 'async'])
def variant_fixture(request):
    return request.param

async def call(variant, name, *args, **kwargs):
    if variant == 'async':
        return await getattr(s3_aio, f'{name}_async')(*args, **kwargs)
    return await asyncio.to_thread(getattr(s3_client, name), *args, **kwargs)

LISTING = b'''<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><IsTruncated>false</IsTruncated>
<Contents><Key>a/one.mp3</Key><LastModified>2025-01-01T00:00:00.000Z</LastModified><ETag>"abc"</ETag><Size>12</Size></Contents>
<Contents><Key>a/two.mp3</Key><LastModified>2025-02-01T00:00:00.000Z</LastModified><ETag>"def"</ETag><Size>34</Size></Contents>
</ListBucketResult>'''

@pytest.mark.parametrize('key, path', [
    ('a b', '/bucket/a%20b'),
    ('a&b', '/bucket/a%26b'),
    ('a+b', '/bucket/a%2Bb'),
    ('100%', '/bucket/100%25'),
    ('k=v', '/bucket/k%3Dv'),
    ('café/日本.mp3', '/bucket/caf%C3%A9/%E6%97%A5%E6%9C%AC.mp3'),
    ('dir/sub dir/a&b+c=d%e.mp3', '/bucket/dir/sub%20dir/a%26b%2Bc%3Dd%25e.mp3'),
])
@pytest.mark.asyncio
async def test_keys_are_encoded_as_signed(server, variant, key, path):  # pylint: disable=redefined-outer-name
    await call(variant, 'put_bytes', 'bucket', key, b'x')
    await call(variant, 'head_object', 'bucket', key)
    assert [c['path'] for c in server.calls] == [path, path]
    assert not server.bad_signatures

@pytest.mark.parametrize('key', ['a/../b', 'a/./b', '..', './a'])
@pytest.mark.asyncio
async def test_a_key_with_a_dot_segment_is_refused(server, variant, key):  # pylint: disable=redefined-outer-name
    with pytest.raises(ObjectStorageException, match='segment'):
        await call(variant, 'put_bytes', 'bucket', key, b'x')
    assert not server.calls

@pytest.mark.parametrize('key', ['x//y', 'trail/', 'a.b/c..d', '.hidden', '...'])
@pytest.mark.asyncio
async def test_odd_but_plain_keys_are_sent_as_they_are(server, variant, key):  # pylint: disable=redefined-outer-name
    await call(variant, 'put_bytes', 'bucket', key, b'x')
    assert server.calls[0]['path'] == f'/bucket/{key}'
    assert not server.bad_signatures

@pytest.mark.asyncio
async def test_head_object_reads_the_headers(server, variant):  # pylint: disable=redefined-outer-name
    server.answers.append((200, b'', {'Content-Length': '1234', 'ETag': '"abc123"',
                                      'Last-Modified': 'Wed, 01 Jan 2025 10:00:00 GMT', 'Content-Type': 'audio/mpeg'}))
    info = await call(variant, 'head_object', 'bucket', 'a.mp3')
    assert info == ObjectInfo(size=1234, etag='abc123', last_modified=datetime(2025, 1, 1, 10, tzinfo=timezone.utc),
                              content_type='audio/mpeg')
    assert server.calls[0]['method'] == 'HEAD'
    assert not server.bad_signatures

@pytest.mark.asyncio
async def test_head_object_without_optional_headers(server, variant):  # pylint: disable=redefined-outer-name
    server.answers.append((200, b'', {'Content-Length': '0'}))
    info = await call(variant, 'head_object', 'bucket', 'a')
    assert (info.size, info.etag, info.last_modified) == (0, '', None)

@pytest.mark.asyncio
async def test_head_object_of_a_missing_key_is_none(server, variant):  # pylint: disable=redefined-outer-name
    server.answers.append((404, b'', {}))
    assert await call(variant, 'head_object', 'bucket', 'missing') is None

@pytest.mark.asyncio
async def test_head_object_failure(server, variant, monkeypatch):  # pylint: disable=redefined-outer-name
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    server.answers.append((403, b'', {}))
    with pytest.raises(ObjectStorageException, match='Error reading object info'):
        await call(variant, 'head_object', 'bucket', 'a')

@pytest.mark.asyncio
async def test_head_object_with_unreadable_headers(server, variant):  # pylint: disable=redefined-outer-name
    server.answers.append((200, b'', {'Content-Length': '1', 'Last-Modified': 'not a date'}))
    with pytest.raises(ObjectStorageException, match='Unreadable object headers'):
        await call(variant, 'head_object', 'bucket', 'a')

@pytest.mark.parametrize('start, end, header', [(0, 9, 'bytes=0-9'), (5, None, 'bytes=5-'), (7, 7, 'bytes=7-7')])
@pytest.mark.asyncio
async def test_get_bytes_reads_a_range(server, variant, start, end, header):  # pylint: disable=redefined-outer-name
    server.answers.append((206, b'0123', {'Content-Range': 'bytes 0-3/10'}))
    assert await call(variant, 'get_bytes', 'bucket', 'a', start=start, end=end) == b'0123'
    assert server.calls[0]['headers']['Range'] == header
    # Range is one of the signed headers
    assert not server.bad_signatures

@pytest.mark.asyncio
async def test_get_bytes_reads_the_whole_object(server, variant):  # pylint: disable=redefined-outer-name
    server.answers.append((200, b'whole', {}))
    assert await call(variant, 'get_bytes', 'bucket', 'a') == b'whole'
    assert 'Range' not in server.calls[0]['headers']

@pytest.mark.asyncio
async def test_get_bytes_from_the_start_accepts_a_whole_object(server, variant):  # pylint: disable=redefined-outer-name
    server.answers.append((200, b'whole', {}))
    assert await call(variant, 'get_bytes', 'bucket', 'a', start=0) == b'whole'

@pytest.mark.parametrize('start, end', [(3, None), (0, 3)])
@pytest.mark.asyncio
async def test_get_bytes_refuses_a_store_that_ignores_range(server, variant, start, end):  # pylint: disable=redefined-outer-name
    server.answers.append((200, b'whole object', {}))
    with pytest.raises(ObjectStorageException, match='ignored the Range'):
        await call(variant, 'get_bytes', 'bucket', 'a', start=start, end=end)

@pytest.mark.parametrize('start, end', [(None, 5), (-1, 5), (5, 4)])
@pytest.mark.asyncio
async def test_get_bytes_rejects_a_bad_range(server, variant, start, end):  # pylint: disable=redefined-outer-name
    with pytest.raises(ObjectStorageException, match='Invalid byte range'):
        await call(variant, 'get_bytes', 'bucket', 'a', start=start, end=end)
    assert not server.calls

@pytest.mark.asyncio
async def test_get_bytes_failure(server, variant, monkeypatch):  # pylint: disable=redefined-outer-name
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    server.answers.append((416, b'<Error><Code>InvalidRange</Code></Error>', {}))
    with pytest.raises(ObjectStorageException, match='InvalidRange'):
        await call(variant, 'get_bytes', 'bucket', 'a', start=999)

@pytest.mark.asyncio
async def test_put_bytes_sends_the_content_and_its_md5(server, variant):  # pylint: disable=redefined-outer-name
    assert await call(variant, 'put_bytes', 'bucket', 'a', b'hello', content_type='text/plain')
    headers = server.calls[0]['headers']
    assert server.calls[0]['body'] == b'hello'
    assert headers['Content-MD5'] == base64.b64encode(hashlib.md5(b'hello').digest()).decode()
    assert headers['Content-Type'] == 'text/plain'
    assert 'If-None-Match' not in headers and 'If-Match' not in headers
    assert not server.bad_signatures

@pytest.mark.asyncio
async def test_put_bytes_if_none_match_only_creates(server, variant):  # pylint: disable=redefined-outer-name
    await call(variant, 'put_bytes', 'bucket', 'a', b'x', if_none_match='*')
    assert server.calls[0]['headers']['If-None-Match'] == '*'
    assert not server.bad_signatures

@pytest.mark.parametrize('given, sent', [('abc', '"abc"'), ('"abc"', '"abc"'), ('W/"abc"', 'W/"abc"')])
@pytest.mark.asyncio
async def test_put_bytes_if_match_quotes_the_etag(server, variant, given, sent):  # pylint: disable=redefined-outer-name
    await call(variant, 'put_bytes', 'bucket', 'a', b'x', if_match=given)
    assert server.calls[0]['headers']['If-Match'] == sent
    assert not server.bad_signatures

@pytest.mark.asyncio
async def test_a_refused_condition_is_precondition_failed(server, variant):  # pylint: disable=redefined-outer-name
    server.answers.append((412, b'<Error><Code>PreconditionFailed</Code></Error>', {}))
    with pytest.raises(PreconditionFailed, match='PreconditionFailed'):
        await call(variant, 'put_bytes', 'bucket', 'a', b'x', if_none_match='*')
    # and it is not retried
    assert len(server.calls) == 1

@pytest.mark.asyncio
async def test_upload_file_takes_conditions_too(server, variant, tmp_path):  # pylint: disable=redefined-outer-name
    path = tmp_path / 'a.bin'
    path.write_bytes(b'content')
    await call(variant, 'upload_file', 'bucket', path, 'obj', if_none_match='*')
    assert server.calls[0]['headers']['If-None-Match'] == '*'
    server.answers.append((412, b'', {}))
    with pytest.raises(PreconditionFailed):
        await call(variant, 'upload_file', 'bucket', path, 'obj', if_match='old')
    assert not server.bad_signatures

@pytest.mark.asyncio
async def test_put_bytes_failure(server, variant, monkeypatch):  # pylint: disable=redefined-outer-name
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    server.answers.append((403, b'', {}))
    with pytest.raises(ObjectStorageException, match='Error storing object') as raised:
        await call(variant, 'put_bytes', 'bucket', 'a', b'x')
    assert not isinstance(raised.value, PreconditionFailed)

@pytest.mark.asyncio
async def test_an_explicit_config_replaces_the_environment(server, variant, monkeypatch):  # pylint: disable=redefined-outer-name
    config = config_from_env()
    for name in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_ENDPOINT_URL_S3'):
        monkeypatch.delenv(name)
    await call(variant, 'put_bytes', 'bucket', 'a', b'x', config=config)
    await call(variant, 'delete_file', 'bucket', 'a', config=config)
    assert [c['method'] for c in server.calls] == ['PUT', 'DELETE']
    assert not server.bad_signatures

@pytest.mark.asyncio
async def test_list_objects_reports_size_and_etag(server, variant):  # pylint: disable=redefined-outer-name
    server.answers.append((200, LISTING, {}))
    listed = await call(variant, 'list_objects', 'bucket', 'a/')
    assert [(o['key'], o['size'], o['etag']) for o in listed] == [('a/two.mp3', 34, 'def'), ('a/one.mp3', 12, 'abc')]

@pytest.mark.asyncio
async def test_list_objects_failure(server, variant, monkeypatch):  # pylint: disable=redefined-outer-name
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    server.answers.append((500, b'', {}))
    with pytest.raises(ObjectStorageException, match='Error listing objects'):
        await call(variant, 'list_objects', 'bucket', 'a/')

@pytest.mark.asyncio
async def test_delete_file_and_its_failure(server, variant, monkeypatch):  # pylint: disable=redefined-outer-name
    assert await call(variant, 'delete_file', 'bucket', 'a b')
    assert server.calls[0]['method'] == 'DELETE'
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    server.answers.append((403, b'', {}))
    with pytest.raises(ObjectStorageException, match='Error deleting file'):
        await call(variant, 'delete_file', 'bucket', 'a')
    assert not server.bad_signatures

@pytest.mark.asyncio
async def test_get_file_writes_the_object(server, variant, tmp_path):  # pylint: disable=redefined-outer-name
    server.answers.append((200, b'audio', {'ETag': f'"{hashlib.md5(b"audio").hexdigest()}"'}))
    target = tmp_path / 'sub' / 'a.mp3'
    assert await call(variant, 'get_file', 'bucket', 'a.mp3', target)
    assert target.read_bytes() == b'audio'
    assert not list(target.parent.glob('*.s3part'))
    assert not server.bad_signatures

@pytest.mark.asyncio
async def test_get_file_rejects_bytes_that_do_not_match_the_key(server, variant, tmp_path):  # pylint: disable=redefined-outer-name
    key = key_with_digest('a.mp3', content_digest(b'expected'))
    server.answers.append((200, b'tampered', {}))
    target = tmp_path / 'a.mp3'
    target.write_bytes(b'old')
    with pytest.raises(ObjectDigestMismatch):
        await call(variant, 'get_file', 'bucket', key, target)
    assert target.read_bytes() == b'old'
    assert not list(tmp_path.glob('*.s3part'))

@pytest.mark.asyncio
async def test_get_file_failure(server, variant, tmp_path, monkeypatch):  # pylint: disable=redefined-outer-name
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    server.answers.append((404, b'<Error><Code>NoSuchKey</Code></Error>', {}))
    with pytest.raises(ObjectStorageException, match='NoSuchKey'):
        await call(variant, 'get_file', 'bucket', 'a.mp3', tmp_path / 'a.mp3')
    assert not list(tmp_path.iterdir())

@pytest.mark.asyncio
async def test_get_file_warns_on_an_etag_mismatch(server, variant, tmp_path, caplog):  # pylint: disable=redefined-outer-name
    server.answers.append((200, b'audio', {'ETag': '"deadbeef"'}))
    with caplog.at_level('WARNING'):
        await call(variant, 'get_file', 'bucket', 'a.mp3', tmp_path / 'a.mp3')
    assert 'S3 checksum mismatch' in caplog.text

@pytest.mark.asyncio
async def test_get_file_streams_in_chunks(server, tmp_path, monkeypatch):  # pylint: disable=redefined-outer-name
    patch_everywhere(monkeypatch, 'STREAM_CHUNK_BYTES', 4)
    server.answers.append((200, b'0123456789', {}))
    assert await asyncio.to_thread(s3_client.get_file, 'bucket', 'a', tmp_path / 'a')
    assert (tmp_path / 'a').read_bytes() == b'0123456789'

@pytest.mark.asyncio
async def test_sync_get_file_wraps_a_connection_error(tmp_path, monkeypatch):
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'k')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 's')
    monkeypatch.setenv('AWS_ENDPOINT_URL_S3', 'http://127.0.0.1:1')
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    with pytest.raises(ObjectStorageException, match='Error downloading file'):
        await asyncio.to_thread(s3_client.get_file, 'bucket', 'a', tmp_path / 'a')
    assert not list(tmp_path.iterdir())
