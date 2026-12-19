'''
The synchronous calls, sent with urllib3. Every call takes an optional `config`, read from the
environment when not given (see config.config_from_env)
'''
import base64
import hashlib
import logging
import os
from pathlib import Path
from collections.abc import Mapping
from typing import BinaryIO
from urllib.parse import unquote, urlsplit, urlunsplit
from urllib.request import getproxies, proxy_bypass

import urllib3
from urllib3.exceptions import HTTPError
from urllib3.util import make_headers
from urllib3.util.retry import Retry

from s3_client.config import RETRY_STATUSES, Config, config_from_env
from s3_client.digest import DIGEST_CHUNK_BYTES, DIGEST_LENGTH, key_digest
from s3_client.errors import ObjectDigestMismatch, ObjectStorageException, S3RequestError, answer_headers, body_excerpt, translating
from s3_client.info import (
    ObjectInfo, check_range_honoured, found_object, head_failure, listed, range_header, write_headers,
)
from s3_client.protocol import Protocol, protocol_for
from s3_client.signing import EMPTY_PAYLOAD_HASH, payload_hash_for
from s3_client.telemetry import note, traced
from s3_client.xmlparse import ET

logger = logging.getLogger(__name__)

# Bytes moved between the socket and a file at a time by get_file.
STREAM_CHUNK_BYTES = 256 * 1024

def _proxy_for(endpoint: str) -> tuple[str, dict[str, str]] | None:
    '''
    The proxy URL and headers to reach `endpoint` through, from `HTTP_PROXY`, `HTTPS_PROXY` and
    `NO_PROXY` (either case), or None to connect directly. This is what aiohttp's `trust_env` does for
    the asyncio calls. Credentials in the proxy URL become a Proxy-Authorization header, since urllib3
    does not read them from the URL
    '''
    parts = urlsplit(endpoint)
    proxy = getproxies().get(parts.scheme)
    if not proxy or proxy_bypass(parts.hostname or ''):
        return None
    proxy_parts = urlsplit(proxy if '//' in proxy else f'//{proxy}', scheme='http')
    headers = {}
    if proxy_parts.username:
        credentials = f'{unquote(proxy_parts.username)}:{unquote(proxy_parts.password or "")}'
        headers = make_headers(proxy_basic_auth=credentials)
    host = proxy_parts.netloc.rpartition('@')[2]
    return urlunsplit((proxy_parts.scheme, host, '', '', '')), headers

def _pool(config: Config) -> urllib3.PoolManager:
    '''
    The connection pool one call sends its requests through, with the retries and timeouts of `config`,
    going through the proxy the environment names for the endpoint, if any.
    A retry re-sends the request as it was signed: the signature stays valid because S3 allows 15
    minutes of clock skew, and a file body is rewound
    '''
    retry = Retry(
        total=config.max_attempts - 1,
        backoff_factor=config.retry_backoff,
        status_forcelist=RETRY_STATUSES,
        allowed_methods=frozenset({'GET', 'PUT', 'DELETE', 'HEAD'}),
        raise_on_status=False,
    )
    timeout = urllib3.Timeout(connect=config.connect_timeout, read=config.read_timeout)
    proxy = _proxy_for(config.endpoint)
    if proxy is None:
        return urllib3.PoolManager(retries=retry, timeout=timeout)
    return urllib3.ProxyManager(proxy[0], proxy_headers=proxy[1], retries=retry, timeout=timeout)

def status_error(protocol: Protocol, method: str, bucket: str, key: str, status: int, content: bytes, #pylint:disable=too-many-arguments,too-many-positional-arguments
                 headers: Mapping[str, str] | None = None) -> S3RequestError:
    '''
    The error for an answer with a failing status: its code and message in the text, with the request id,
    a body excerpt and a few headers kept on the exception to match against the store's own logs
    '''
    fields = protocol.error_fields(content, headers)
    body = body_excerpt(content)
    text = f'{method} {bucket}/{key} returned {status} {fields["code"] or ""}'.rstrip()
    if fields['message']:
        text += f': {fields["message"]}'
    logger.debug('%s %s/%s returned %s, body: %s', method, bucket, key, status, body)
    return S3RequestError(text, status=status, body=body, headers=answer_headers(headers), **fields)

def s3_request(method: str, bucket: str, key: str = '', *, #pylint:disable=too-many-arguments
               params: list[tuple[str, str]] | None = None, body: bytes | BinaryIO = b'',
               headers: dict[str, str] | None = None, config: Config | None = None,
               payload_hash: str | None = None, content_length: int | None = None) -> urllib3.BaseHTTPResponse:
    '''
    Send one signed request to `<endpoint>/<bucket>/<key>` and return the response, read to the end
    (`.status`, `.headers`, `.data`).

    `body` is bytes, or an open binary file that is streamed from disk; for a file the caller must pass
    its SHA-256 as `payload_hash`, since the signature covers it and it cannot be read twice, and its size
    as `content_length`, since S3 does not take a chunked body. A retry rewinds the file.

    Raises S3RequestError when the store cannot be reached or answers with an error status.
    '''
    config = config or config_from_env()
    if payload_hash is None:
        payload_hash = payload_hash_for(body)
    protocol = protocol_for(config)
    url, signed = protocol.prepare_request(method, bucket, key, params, payload_hash, headers,
                                           len(body) if content_length is None else content_length)
    if content_length is not None:
        signed['Content-Length'] = str(content_length)
    try:
        with _pool(config) as pool:
            response = pool.request(method, url, body=body or None, headers=signed)
    except HTTPError as e:
        raise S3RequestError(f'{method} {bucket}/{key} failed: {e}') from e
    if response.status >= 300:
        raise status_error(protocol, method, bucket, key, response.status, response.data, response.headers)
    return response

def hash_for_upload(file_path: Path, object_name: str) -> tuple[str, str, int]:
    '''
    The file's SHA-256 (hex, for the signature), its Content-MD5 header value and its size, after
    checking the file is there and matches the digest in its key. Reads the file in chunks, so it is
    never held whole; blocking.
    '''
    if not file_path.exists() or not file_path.is_file():
        raise ObjectStorageException(f'Invalid file path {str(file_path)}')
    sha = hashlib.sha256()
    # bandit B324: MD5 is mandated by the S3 Content-MD5 protocol header, not used for security
    md5 = hashlib.md5(usedforsecurity=False)
    size = 0
    with file_path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(DIGEST_CHUNK_BYTES), b''):
            sha.update(chunk)
            md5.update(chunk)
            size += len(chunk)
    expected = key_digest(object_name)
    if expected is not None and sha.hexdigest()[:DIGEST_LENGTH] != expected:
        raise ObjectStorageException(f'{file_path} does not match the digest in its key {object_name}')
    return sha.hexdigest(), base64.b64encode(md5.digest()).decode('utf-8'), size

@traced
def upload_file(bucket_name: str, file_path: Path, object_name: str = None, *, #pylint:disable=too-many-arguments
                config: Config | None = None, if_match: str | None = None,
                if_none_match: str | None = None) -> bool:
    '''
    Upload a file to object storage. The file is hashed first (the signature needs its SHA-256 up
    front), then streamed from disk, so it is never held whole in memory.

    if_none_match='*' writes only if the key is free, if_match=<etag> only over that version;
    otherwise PreconditionFailed is raised. See write_headers.
    '''
    file_path = Path(file_path) # Double check its a path
    object_name = object_name or str(file_path)
    payload_hash, content_md5, size = hash_for_upload(file_path, object_name)
    note(bytes=size)
    with translating('Error uploading file'), file_path.open('rb') as handle:
        s3_request('PUT', bucket_name, object_name, body=handle if size else b'', config=config,
                   headers=write_headers(content_md5=content_md5, if_match=if_match, if_none_match=if_none_match),
                   payload_hash=payload_hash, content_length=size)
    return True

@traced
def put_bytes(bucket_name: str, object_name: str, data: bytes, *, #pylint:disable=too-many-arguments
              config: Config | None = None, content_type: str | None = None,
              if_match: str | None = None, if_none_match: str | None = None) -> bool:
    '''
    Store bytes under a key. Held whole in memory: for anything large use upload_file.
    Takes the same conditions as upload_file.
    '''
    # bandit B324: MD5 is mandated by the S3 Content-MD5 protocol header, not used for security
    content_md5 = base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode('utf-8')
    note(bytes=len(data))
    with translating('Error storing object'):
        s3_request('PUT', bucket_name, object_name, body=data, config=config,
                   headers=write_headers(content_md5=content_md5, content_type=content_type,
                                         if_match=if_match, if_none_match=if_none_match))
    return True

@traced
def head_object(bucket_name: str, object_name: str, *, config: Config | None = None) -> ObjectInfo | None:
    '''
    Size, ETag, modification time and content type of an object, or None if there is no such object.
    '''
    try:
        response = s3_request('HEAD', bucket_name, object_name, config=config)
    except S3RequestError as e:
        return head_failure(e)
    return found_object(response.headers)

@traced
def get_bytes(bucket_name: str, object_name: str, *, config: Config | None = None,
              start: int | None = None, end: int | None = None) -> bytes:
    '''
    The content of an object, held whole in memory: for anything large use get_file, or read it in
    ranges. `start` and `end` select bytes `start` through `end`, both inclusive as in HTTP; `end` None
    reads to the end of the object. A store that ignores Range is an error rather than a silently wrong
    answer.
    '''
    with translating('Error downloading object'):
        response = s3_request('GET', bucket_name, object_name, config=config, headers=range_header(start, end))
    check_range_honoured(response.status, bucket_name, object_name, start, end)
    note(bytes=len(response.data))
    return response.data

def check_download(protocol: Protocol, sha, md5, etag: str, object_name: str) -> None:
    '''
    The checks made on a downloaded object: the ETag (a mismatch only warns) and the key's digest.
    '''
    computed_md5 = md5.hexdigest()
    expected_md5 = protocol.md5_of_etag(etag)
    if expected_md5 is not None and expected_md5 != computed_md5:
        logger.warning('S3 checksum mismatch: etag=%s computed=%s key=%s', expected_md5, computed_md5, object_name)
    expected = key_digest(object_name)
    if expected is not None and sha.hexdigest()[:DIGEST_LENGTH] != expected:
        raise ObjectDigestMismatch(f'Checksum mismatch downloading {object_name}')

@traced
def get_file(bucket_name: str, object_name: str, file_path: Path, *, config: Config | None = None) -> bool:
    '''
    Download an object to a file. It streams to a temporary file beside the destination a chunk at a
    time, and replaces the destination only once it has passed the same checks get_file_async makes; a
    failed or mismatched download leaves nothing behind. A connection that drops mid-body fails the
    call (get_file_async retries it).
    '''
    config = config or config_from_env()
    file_path = Path(file_path) # Double check its a path
    partial = file_path.with_name(file_path.name + '.s3part')
    protocol = protocol_for(config)
    url, signed = protocol.prepare_request('GET', bucket_name, object_name, None, EMPTY_PAYLOAD_HASH, None, 0)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256()
    # bandit B324: comparing against S3 ETag (MD5 is dictated by S3 protocol), not used for security
    md5 = hashlib.md5(usedforsecurity=False)
    try:
        with _pool(config) as pool:
            response = pool.request('GET', url, headers=signed, preload_content=False)
            try:
                if response.status >= 300:
                    raise status_error(protocol, 'GET', bucket_name, object_name, response.status, response.data, response.headers)
                with partial.open('wb') as handle:
                    for chunk in response.stream(STREAM_CHUNK_BYTES):
                        handle.write(chunk)
                        sha.update(chunk)
                        md5.update(chunk)
                note(bytes=partial.stat().st_size)
                check_download(protocol, sha, md5, response.headers.get('ETag', ''), object_name)
                os.replace(partial, file_path)
            finally:
                response.release_conn()
        return True
    except (S3RequestError, HTTPError) as e:
        raise ObjectStorageException(f'Error downloading file: {e}') from e
    finally:
        partial.unlink(missing_ok=True)

@traced
def list_objects(bucket_name: str, prefix: str, *, config: Config | None = None) -> list[dict]:
    '''
    List objects in an S3 bucket with the given prefix, sorted by last_modified descending.
    Returns [{'key', 'last_modified', 'size', 'etag'}] or [] if no objects found.
    '''
    config = config or config_from_env()
    pager = protocol_for(config).listing(prefix)
    with translating('Error listing objects', ET.ParseError, TypeError, ValueError):
        while pager.more:
            pager.add(s3_request('GET', bucket_name, params=pager.params(), config=config).data)
    return listed(pager)

@traced
def delete_file(bucket_name: str, object_name: str, *, config: Config | None = None) -> bool:
    '''
    Delete an object from object storage. Deleting an object that is not there succeeds, as it does on S3,
    whichever store is behind the config.
    '''
    config = config or config_from_env()
    with translating('Error deleting file'):
        try:
            s3_request('DELETE', bucket_name, object_name, config=config)
        except S3RequestError as e:
            if not protocol_for(config).is_missing_object(e):
                raise
    return True
