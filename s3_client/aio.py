'''
The asyncio calls, sent with aiohttp. Uploads and downloads stream an object a chunk at a time
between the file and the socket, so a large object costs a chunk of memory rather than its size;
file reads and writes happen in a worker thread. Every call takes an optional `config`, read from
the environment when not given (see config.config_from_env)
'''
import asyncio
import base64
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, Mapping, TypeVar

try:
    import aiohttp
    from yarl import URL
except ImportError as e:  # the `async` extra is not installed
    raise ImportError('the asyncio calls need aiohttp: install s3-client[async]') from e

from s3_client.config import RETRY_STATUSES, Config, config_from_env
from s3_client.errors import S3RequestError, translating
from s3_client.info import (
    ObjectInfo, check_range_honoured, found_object, head_failure, listed, range_header, write_headers,
)
from s3_client.protocol import protocol_for
from s3_client.signing import EMPTY_PAYLOAD_HASH, payload_hash_for
from s3_client.telemetry import note, traced
from s3_client.sync import STREAM_CHUNK_BYTES, check_download, hash_for_upload, status_error
from s3_client.xmlparse import ET

@dataclass(frozen=True)
class S3Response:
    '''
    What `s3_request_async` returns: the answer, read to the end.
    '''
    status: int
    headers: Mapping[str, str]
    content: bytes

T = TypeVar('T')

async def _send_async(method: str, bucket: str, key: str, *, #pylint:disable=too-many-arguments,too-many-locals
                      params: list[tuple[str, str]] | None, payload_hash: str,
                      headers: dict[str, str] | None, config: Config,
                      make_body: Callable[[], bytes | AsyncIterator[bytes] | None],
                      content_length: int | None, body_length: int,
                      consume: Callable[[aiohttp.ClientResponse], Awaitable[T]]) -> T | S3Response:
    '''
    The retrying request loop under every asyncio call. A fresh body comes from `make_body` on each
    attempt (a stream cannot be replayed). A 2xx answer goes to `consume`, which reads it however it
    likes and returns the result; any other answer is read whole and raised as an S3RequestError.
    A connection error or timeout, in `consume` too, retries the whole attempt: `consume` must start
    over cleanly. Anything else it raises propagates at once.
    '''
    # No overall limit, only per-read ones: a song takes as long as it takes, as with the synchronous calls.
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=config.connect_timeout, sock_read=config.read_timeout)
    protocol = protocol_for(config)
    failure = None
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
        for attempt in range(config.max_attempts):
            if attempt:
                await asyncio.sleep(config.retry_backoff * 2 ** (attempt - 1))
            url, signed = protocol.prepare_request(method, bucket, key, params, payload_hash, headers, body_length)
            if content_length is not None:
                signed['Content-Length'] = str(content_length)
            try:
                # encoded=True: yarl must send the URL as signed, not normalise it.
                async with session.request(method, URL(url, encoded=True), data=make_body(), headers=signed) as response:
                    if response.status < 300:
                        return await consume(response)
                    result = S3Response(response.status, response.headers, await response.read())
            except (aiohttp.ClientError, TimeoutError) as e:
                failure = S3RequestError(f'{method} {bucket}/{key} failed: {e}')
                failure.__cause__ = e
                continue
            failure = status_error(protocol, method, bucket, key, result.status, result.content, result.headers)
            if result.status not in RETRY_STATUSES:
                break
    raise failure

async def s3_request_async(method: str, bucket: str, key: str = '', *, #pylint:disable=too-many-arguments
                           params: list[tuple[str, str]] | None = None, body: bytes = b'',
                           headers: dict[str, str] | None = None, config: Config | None = None) -> S3Response:
    '''
    `s3_request` for the event loop: the same signed request, sent with aiohttp.

    Retries as the synchronous one does (connection errors, timeouts and the RETRY_STATUSES, up to
    `max_attempts` tries, waiting `retry_backoff` before the first retry and doubling after).
    Raises S3RequestError when the store cannot be reached or answers with an error status.
    Cancelling the task abandons the request at once.
    '''
    async def read_whole(response: aiohttp.ClientResponse) -> S3Response:
        return S3Response(response.status, response.headers, await response.read())
    return await _send_async(method, bucket, key, params=params, payload_hash=payload_hash_for(body),
                             headers=headers, config=config or config_from_env(),
                             make_body=lambda: body or None, content_length=None, body_length=len(body),
                             consume=read_whole)


async def _file_chunks(handle) -> AsyncIterator[bytes]:
    '''
    An open file's bytes a chunk at a time, read in a worker thread. The caller closes the file:
    aiohttp stops reading once it has sent the Content-Length it was given, so this generator is not
    always run to its end.
    '''
    while chunk := await asyncio.to_thread(handle.read, STREAM_CHUNK_BYTES):
        yield chunk

@traced
async def upload_file_async(bucket_name: str, file_path: Path, object_name: str = None, *, #pylint:disable=too-many-arguments
                            config: Config | None = None, if_match: str | None = None,
                            if_none_match: str | None = None) -> bool:
    '''
    `upload_file` for the event loop. The file is hashed first (the signature needs its SHA-256 up
    front), then streamed to the store from disk a chunk at a time. Takes the same conditions.
    '''
    file_path = Path(file_path) # Double check its a path
    object_name = object_name or str(file_path)
    payload_hash, content_md5, size = await asyncio.to_thread(hash_for_upload, file_path, object_name)
    note(bytes=size)

    async def discard(_response: aiohttp.ClientResponse) -> bool:
        return True
    opened = []
    def make_body() -> AsyncIterator[bytes] | None:
        if not size:
            return None
        # Each attempt streams the file from the start. Opening is quick, so it is done inline.
        opened.append(file_path.open('rb')) #pylint:disable=consider-using-with
        return _file_chunks(opened[-1])
    try:
        with translating('Error uploading file'):
            await _send_async('PUT', bucket_name, object_name, params=None, payload_hash=payload_hash,
                              headers=write_headers(content_md5=content_md5, if_match=if_match, if_none_match=if_none_match),
                              config=config or config_from_env(), make_body=make_body, content_length=size, body_length=size, consume=discard)
        return True
    finally:
        for handle in opened:
            await asyncio.to_thread(handle.close)

@traced
async def put_bytes_async(bucket_name: str, object_name: str, data: bytes, *, #pylint:disable=too-many-arguments
                          config: Config | None = None, content_type: str | None = None,
                          if_match: str | None = None, if_none_match: str | None = None) -> bool:
    '''
    `put_bytes` for the event loop.
    '''
    # bandit B324: MD5 is mandated by the S3 Content-MD5 protocol header, not used for security
    content_md5 = base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode('utf-8')
    note(bytes=len(data))
    with translating('Error storing object'):
        await s3_request_async('PUT', bucket_name, object_name, body=data, config=config,
                               headers=write_headers(content_md5=content_md5, content_type=content_type,
                                                     if_match=if_match, if_none_match=if_none_match))
    return True

@traced
async def head_object_async(bucket_name: str, object_name: str, *, config: Config | None = None) -> ObjectInfo | None:
    '''
    `head_object` for the event loop.
    '''
    try:
        response = await s3_request_async('HEAD', bucket_name, object_name, config=config)
    except S3RequestError as e:
        return head_failure(e)
    return found_object(response.headers)

@traced
async def get_bytes_async(bucket_name: str, object_name: str, *, config: Config | None = None,
                          start: int | None = None, end: int | None = None) -> bytes:
    '''
    `get_bytes` for the event loop.
    '''
    with translating('Error downloading object'):
        response = await s3_request_async('GET', bucket_name, object_name, config=config, headers=range_header(start, end))
    check_range_honoured(response.status, bucket_name, object_name, start, end)
    note(bytes=len(response.content))
    return response.content

def _write_chunk(handle, chunk: bytes, sha, md5) -> None:
    handle.write(chunk)
    sha.update(chunk)
    md5.update(chunk)

@traced
async def get_file_async(bucket_name: str, object_name: str, file_path: Path, *, config: Config | None = None) -> bool:
    '''
    The object streams to a temporary file beside the destination,
    a chunk at a time, and replaces the destination only once it has passed the same checks the
    synchronous call makes; a failed or mismatched download leaves nothing behind.
    '''
    config = config or config_from_env()
    protocol = protocol_for(config)
    file_path = Path(file_path) # Double check its a path
    partial = file_path.with_name(file_path.name + '.s3part')

    async def stream_to_file(response: aiohttp.ClientResponse) -> bool:
        sha = hashlib.sha256()
        # bandit B324: comparing against S3 ETag (MD5 is dictated by S3 protocol), not used for security
        md5 = hashlib.md5(usedforsecurity=False)
        await asyncio.to_thread(file_path.parent.mkdir, parents=True, exist_ok=True)
        handle = await asyncio.to_thread(partial.open, 'wb')
        try:
            async for chunk in response.content.iter_chunked(STREAM_CHUNK_BYTES):
                await asyncio.to_thread(_write_chunk, handle, chunk, sha, md5)
            await asyncio.to_thread(handle.close)
            note(bytes=partial.stat().st_size)
            check_download(protocol, sha, md5, response.headers.get('ETag', ''), object_name)
            await asyncio.to_thread(os.replace, partial, file_path)
        except BaseException:
            await asyncio.to_thread(handle.close)
            await asyncio.to_thread(partial.unlink, missing_ok=True)
            raise
        return True
    with translating('Error downloading file'):
        return await _send_async('GET', bucket_name, object_name, params=None, payload_hash=EMPTY_PAYLOAD_HASH,
                                 headers=None, config=config, make_body=lambda: None,
                                 content_length=None, body_length=0, consume=stream_to_file)

@traced
async def list_objects_async(bucket_name: str, prefix: str, *, config: Config | None = None) -> list[dict]:
    '''
    List objects in an S3 bucket with the given prefix, sorted by last_modified descending.
    Returns [{'key', 'last_modified', 'size', 'etag'}] or [] if no objects found.
    '''
    config = config or config_from_env()
    pager = protocol_for(config).listing(prefix)
    with translating('Error listing objects', ET.ParseError, TypeError, ValueError):
        while pager.more:
            pager.add((await s3_request_async('GET', bucket_name, params=pager.params(), config=config)).content)
    return listed(pager)

@traced
async def delete_file_async(bucket_name: str, object_name: str, *, config: Config | None = None) -> bool:
    '''
    Delete an object from object storage. Deleting an object that is not there succeeds, as it does on S3.
    '''
    config = config or config_from_env()
    with translating('Error deleting file'):
        try:
            await s3_request_async('DELETE', bucket_name, object_name, config=config)
        except S3RequestError as e:
            if not protocol_for(config).is_missing_object(e):
                raise
    return True
