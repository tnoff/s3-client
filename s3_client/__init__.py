'''
A small S3 client for S3-compatible object stores (Oracle Object Storage's S3 API, MinIO, rclone's
`serve s3`), signed with AWS Signature Version 4 and sent with urllib3 (synchronous) or aiohttp
(asyncio, in `s3_client.aio`). See the README.

Written in place of boto3 because boto3 tracks AWS's defaults, and when those change (the CRC32
checksums of boto3 1.36) other S3 implementations break, while its near-daily releases made every
bump a release for every consumer. The S3 API these calls use has not changed in years.
'''
from s3_client.config import OciConfig, S3Config, config_from_env
from s3_client.digest import content_digest, file_digest, key_digest, key_with_digest
from s3_client.errors import ObjectDigestMismatch, ObjectStorageException, PreconditionFailed, S3RequestError
from s3_client.info import ObjectInfo
from s3_client.sync import (
    delete_file, get_bytes, get_file, head_object, list_objects, put_bytes, s3_request, upload_file,
)

# The asyncio calls are in s3_client.aio, which needs the `async` extra (aiohttp); they are not imported
# here so that `import s3_client` works without it.
__all__ = [
    'ObjectDigestMismatch', 'ObjectInfo', 'ObjectStorageException', 'OciConfig', 'PreconditionFailed', 'S3Config',
    'S3RequestError', 'config_from_env', 'content_digest', 'delete_file', 'file_digest', 'get_bytes',
    'get_file', 'head_object', 'key_digest', 'key_with_digest', 'list_objects', 'put_bytes', 's3_request',
    'upload_file',
]
