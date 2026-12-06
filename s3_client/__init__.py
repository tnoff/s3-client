'''
A small S3 client for S3-compatible object stores (Oracle Object Storage's S3 API, MinIO, rclone's
`serve s3`), signed with AWS Signature Version 4 and sent with urllib3 (synchronous) or aiohttp
(asyncio). See the README.

Written in place of boto3 because boto3 tracks AWS's defaults, and when those change (the CRC32
checksums of boto3 1.36) other S3 implementations break, while its near-daily releases made every
bump a release for every consumer. The S3 API these calls use has not changed in years.
'''
import importlib
from typing import TYPE_CHECKING

from s3_client.config import S3Config, config_from_env
from s3_client.digest import content_digest, file_digest, key_digest, key_with_digest
from s3_client.errors import ObjectDigestMismatch, ObjectStorageException, PreconditionFailed, S3RequestError
from s3_client.info import ObjectInfo
from s3_client.sync import (
    delete_file, get_bytes, get_file, head_object, list_objects, put_bytes, s3_request, upload_file,
)

if TYPE_CHECKING:
    # For linters and type checkers only: at runtime these names are loaded by __getattr__ below.
    from s3_client.aio import (
        S3Response, delete_file_async, get_bytes_async, get_file_async, head_object_async,
        list_objects_async, put_bytes_async, s3_request_async, upload_file_async,
    )

# The asyncio calls live in s3_client.aio, which needs aiohttp. They are loaded on first use so that
# `import s3_client` works without the `async` extra: a consumer that only makes synchronous calls never
# installs aiohttp, and one that asks for an asyncio name without it gets an ImportError that says why.
ASYNC_NAMES = frozenset({
    'S3Response', 'delete_file_async', 'get_bytes_async', 'get_file_async', 'head_object_async',
    'list_objects_async', 'put_bytes_async', 's3_request_async', 'upload_file_async',
})


def __getattr__(name: str):
    if name in ASYNC_NAMES:
        return getattr(importlib.import_module('s3_client.aio'), name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


__all__ = [
    'ObjectDigestMismatch', 'ObjectInfo', 'ObjectStorageException', 'PreconditionFailed', 'S3Config',
    'S3RequestError', 'S3Response', 'config_from_env', 'content_digest', 'delete_file',
    'delete_file_async', 'file_digest', 'get_bytes', 'get_bytes_async', 'get_file', 'get_file_async',
    'head_object', 'head_object_async', 'key_digest', 'key_with_digest', 'list_objects',
    'list_objects_async', 'put_bytes', 'put_bytes_async', 's3_request', 's3_request_async',
    'upload_file', 'upload_file_async',
]
