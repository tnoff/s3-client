'''
What differs between the object stores the calls can talk to: how a request is built and signed, how an
error answer and a listing are read. The sending (urllib3, aiohttp, retries) is shared and lives in
`sync.py` and `aio.py`; a call asks `protocol_for(config)` for the rest.
'''
from abc import ABC, abstractmethod
from typing import Protocol as TypingProtocol

from s3_client.config import S3Config
from s3_client.errors import ObjectStorageException
from s3_client.signing import prepare_request
from s3_client.xmlparse import ListingPager, error_fields

class Listing(TypingProtocol):
    '''
    The state of a listing across its pages: what to send for the next page, and what was found so far
    '''
    more: bool

    def params(self) -> list[tuple[str, str]]:
        '''
        The query for the next page
        '''

    def add(self, content: bytes) -> None:
        '''
        Take a page's answer
        '''

    def results(self) -> list[dict]:
        '''
        Every object found, newest first, as {'key', 'last_modified', 'size', 'etag'}
        '''

class Protocol(ABC):
    '''
    One object store's way of building requests and reading answers
    '''
    @abstractmethod
    def prepare_request(self, method: str, bucket: str, key: str, params: list[tuple[str, str]] | None,
                        payload_hash: str, headers: dict[str, str] | None) -> tuple[str, dict[str, str]]: #pylint:disable=too-many-arguments,too-many-positional-arguments
        '''
        The URL and the signed headers for one request, made afresh on every attempt so a retry carries a
        current timestamp. `payload_hash` is the hex SHA-256 of the body.
        '''

    @abstractmethod
    def error_fields(self, content: bytes) -> dict[str, str | None]:
        '''
        The `code`, `message` and `request_id` of an error answer, each None when it has none
        '''

    @abstractmethod
    def listing(self, prefix: str) -> Listing:
        '''
        A listing of the objects under `prefix`
        '''

    @abstractmethod
    def md5_of_etag(self, etag: str) -> str | None:
        '''
        The MD5 an ETag stands for, or None when it is not one (a multipart upload's, say) and a download
        cannot be checked against it
        '''

class S3Protocol(Protocol):
    '''
    The S3 API: SigV4, XML answers, ListObjectsV2
    '''
    def __init__(self, config: S3Config):
        self.config = config

    def prepare_request(self, method, bucket, key, params, payload_hash, headers):
        return prepare_request(self.config, method, bucket, key, params, payload_hash, headers)

    def error_fields(self, content):
        return error_fields(content)

    def listing(self, prefix):
        return ListingPager(prefix)

    def md5_of_etag(self, etag):
        etag = etag.strip('"')
        # A multipart upload's ETag is a hash of hashes with a `-<parts>` suffix, not the object's MD5.
        return etag if etag and '-' not in etag else None

def protocol_for(config) -> Protocol:
    '''
    The protocol a config speaks
    '''
    if isinstance(config, S3Config):
        return S3Protocol(config)
    raise ObjectStorageException(f'No protocol for a {type(config).__name__}')
