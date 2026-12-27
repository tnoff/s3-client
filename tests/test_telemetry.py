import asyncio
import importlib
import sys

import pytest
from opentelemetry.trace import SpanKind, StatusCode

from s3_client import ObjectStorageException
from s3_client import telemetry
from tests.helpers import call

LISTING = b'''<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><IsTruncated>false</IsTruncated>
<Contents><Key>a/one.mp3</Key><LastModified>2025-01-01T00:00:00.000Z</LastModified><ETag>"abc"</ETag><Size>12</Size></Contents>
</ListBucketResult>'''


def name_of(variant, call_name):
    return f's3_client.{call_name}{"_async" if variant == "async" else ""}'


def only(spans, name):
    [span] = [span for span in spans.get_finished_spans() if span.name == name]
    return span


@pytest.mark.asyncio
async def test_bytes_calls_get_a_client_span_with_the_bytes(server, variant, spans):
    await call(variant, 'put_bytes', 'bucket', 'secret/key.mp3', b'12345')
    server.answers.append((200, b'abc', {'Content-Length': '3'}))
    await call(variant, 'get_bytes', 'bucket', 'secret/key.mp3')
    put, get = only(spans, name_of(variant, 'put_bytes')), only(spans, name_of(variant, 'get_bytes'))
    assert (put.kind, dict(put.attributes)) == (SpanKind.CLIENT, {'bucket': 'bucket', 'bytes': 5})
    assert dict(get.attributes) == {'bucket': 'bucket', 'bytes': 3}


@pytest.mark.asyncio
async def test_files_get_spans_and_the_key_is_never_recorded(server, variant, spans, tmp_path):
    source = tmp_path / 'up.bin'
    source.write_bytes(b'0123456789')
    await call(variant, 'upload_file', 'bucket', source, 'secret/key.mp3')
    server.answers.append((200, b'abcd', {'Content-Length': '4'}))
    await call(variant, 'get_file', 'bucket', 'secret/key.mp3', tmp_path / 'down.bin')
    assert dict(only(spans, name_of(variant, 'upload_file')).attributes) == {'bucket': 'bucket', 'bytes': 10}
    assert dict(only(spans, name_of(variant, 'get_file')).attributes) == {'bucket': 'bucket', 'bytes': 4}
    assert 'secret' not in str([dict(span.attributes) for span in spans.get_finished_spans()])


@pytest.mark.asyncio
async def test_head_says_whether_the_object_was_found(server, variant, spans):
    server.answers.append((200, b'', {'Content-Length': '1'}))
    await call(variant, 'head_object', 'bucket', 'here')
    server.answers.append((404, b'', {}))
    await call(variant, 'head_object', 'bucket', 'gone')
    assert [dict(span.attributes)['found'] for span in spans.get_finished_spans() if span.name == name_of(variant, 'head_object')] == [True, False]


@pytest.mark.asyncio
async def test_list_and_delete_get_spans(server, variant, spans):
    server.answers.append((200, LISTING, {}))
    await call(variant, 'list_objects', 'bucket', 'a/')
    await call(variant, 'delete_file', 'bucket', 'a/one.mp3')
    assert dict(only(spans, name_of(variant, 'list_objects')).attributes) == {'bucket': 'bucket', 'objects': 1}
    assert dict(only(spans, name_of(variant, 'delete_file')).attributes) == {'bucket': 'bucket'}


@pytest.mark.asyncio
async def test_a_failed_call_ends_its_span_with_an_error(server, variant, spans, monkeypatch):
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    server.answers.append((403, b'', {}))
    with pytest.raises(ObjectStorageException):
        await call(variant, 'get_bytes', 'bucket', 'a')
    span = only(spans, name_of(variant, 'get_bytes'))
    assert span.status.status_code == StatusCode.ERROR
    assert span.events[0].name == 'exception'


@pytest.mark.asyncio
async def test_reading_a_missing_object_still_raises_but_is_not_an_error_span(server, variant, spans, monkeypatch):
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    server.answers.append((404, b'<Error><Code>NoSuchKey</Code><Message>gone</Message></Error>', {}))
    with pytest.raises(ObjectStorageException) as raised:
        await call(variant, 'get_bytes', 'bucket', 'a')
    assert raised.value.status == 404
    span = only(spans, name_of(variant, 'get_bytes'))
    assert span.status.status_code == StatusCode.OK
    assert dict(span.attributes)['found'] is False
    assert not span.events


@pytest.mark.asyncio
async def test_a_missing_bucket_is_still_an_error_span(server, variant, spans, monkeypatch):
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    server.answers.append((404, b'<Error><Code>NoSuchBucket</Code><Message>gone</Message></Error>', {}))
    with pytest.raises(ObjectStorageException):
        await call(variant, 'get_bytes', 'bucket', 'a')
    assert only(spans, name_of(variant, 'get_bytes')).status.status_code == StatusCode.ERROR


@pytest.mark.asyncio
async def test_a_call_that_succeeds_ends_ok_not_unset(server, variant, spans):
    server.answers.append((200, LISTING, {}))
    await call(variant, 'list_objects', 'bucket', 'a/')
    assert only(spans, name_of(variant, 'list_objects')).status.status_code == StatusCode.OK


@pytest.mark.asyncio
async def test_a_cancelled_async_call_ends_in_error_not_unset(spans):
    started = asyncio.Event()

    # Named for a documented call, since the span takes its name from the function
    @telemetry.traced
    async def list_objects_async(_bucket):
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(list_objects_async('bucket'))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    span = only(spans, 's3_client.list_objects_async')
    assert (span.status.status_code, span.status.description) == (StatusCode.ERROR, 'cancelled')


def test_note_outside_a_call_does_nothing():
    telemetry.note(bytes=1)


def test_without_opentelemetry_the_calls_are_left_as_they_are(monkeypatch):
    monkeypatch.setitem(sys.modules, 'opentelemetry', None)
    try:
        importlib.reload(telemetry)
        assert telemetry.TRACER is None

        def plain():
            return 1
        assert telemetry.traced(plain) is plain
    finally:
        monkeypatch.undo()
        importlib.reload(telemetry)
    assert telemetry.TRACER is not None
