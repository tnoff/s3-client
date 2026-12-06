'''
SigV4 signing and the URL and headers of one request
'''
import hashlib
import hmac
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from s3_client.config import S3Config
from s3_client.errors import ObjectStorageException

SIGNING_ALGORITHM = 'AWS4-HMAC-SHA256'
EMPTY_PAYLOAD_HASH = hashlib.sha256(b'').hexdigest()
# RFC 3986 unreserved characters, which SigV4 leaves unencoded.
_UNRESERVED = '-_.~'

def _uri_encode(value: str, safe: str = '') -> str:
    return quote(value, safe=_UNRESERVED + safe)

def canonical_query(params: list[tuple[str, str]]) -> str:
    '''
    The query string SigV4 signs: each name and value encoded, sorted by name then value.
    The request must send exactly this string.
    '''
    encoded = sorted((_uri_encode(k), _uri_encode(v)) for k, v in params)
    return '&'.join(f'{k}={v}' for k, v in encoded)

def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode('utf-8'), hashlib.sha256).digest()

def signing_key(secret_access_key: str, date: str, region: str, service: str = 's3') -> bytes:
    '''
    The key a day's requests are signed with, derived from the secret so the secret itself is never used.
    '''
    k_date = _hmac(f'AWS4{secret_access_key}'.encode('utf-8'), date)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, service)
    return _hmac(k_service, 'aws4_request')

def sign_headers(config: S3Config, method: str, host: str, canonical_uri: str, query: str, #pylint:disable=too-many-arguments,too-many-positional-arguments,too-many-locals
                 headers: dict[str, str], payload_hash: str, now: datetime) -> dict[str, str]:
    '''
    Sign a request with SigV4 and return its headers, Authorization included.

    `canonical_uri` and `query` must already be encoded, exactly as they will be sent. Every header
    passed in is signed, along with host, x-amz-date and x-amz-content-sha256 (which S3 requires).
    '''
    amz_date = now.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    date = amz_date[:8]
    signed = {k.lower(): ' '.join(str(v).split()) for k, v in headers.items()}
    signed['host'] = host
    signed['x-amz-date'] = amz_date
    signed['x-amz-content-sha256'] = payload_hash
    if config.session_token:
        signed['x-amz-security-token'] = config.session_token
    names = sorted(signed)
    signed_header_names = ';'.join(names)
    canonical_request = '\n'.join([
        method,
        canonical_uri,
        query,
        ''.join(f'{name}:{signed[name]}\n' for name in names),
        signed_header_names,
        payload_hash,
    ])
    scope = f'{date}/{config.region}/s3/aws4_request'
    string_to_sign = '\n'.join([
        SIGNING_ALGORITHM,
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode('utf-8')).hexdigest(),
    ])
    signature = hmac.new(signing_key(config.secret_access_key, date, config.region),
                         string_to_sign.encode('utf-8'), hashlib.sha256).hexdigest()
    signed['authorization'] = (
        f'{SIGNING_ALGORITHM} Credential={config.access_key_id}/{scope}, '
        f'SignedHeaders={signed_header_names}, Signature={signature}'
    )
    # The HTTP client sets Host from the URL itself, to the same value.
    del signed['host']
    return signed

def prepare_request(config: S3Config, method: str, bucket: str, key: str,
                     params: list[tuple[str, str]] | None, payload_hash: str,
                     headers: dict[str, str] | None) -> tuple[str, dict[str, str]]: #pylint:disable=too-many-arguments,too-many-positional-arguments
    '''
    The URL and the signed headers for one request. Signed afresh on every call, so a retry carries a
    current timestamp.

    A key with a `.` or `..` segment (`a/../b`) is refused: HTTP clients resolve those before sending, so
    the request would go to a different key than the one that was signed.
    '''
    if {'.', '..'} & set(key.split('/')):
        raise ObjectStorageException(f'Key {key!r} has a "." or ".." segment, which an HTTP client would resolve into another key')
    endpoint = urlsplit(config.endpoint)
    canonical_uri = endpoint.path.rstrip('/') + '/' + _uri_encode(bucket)
    if key:
        canonical_uri += '/' + _uri_encode(key, safe='/')
    query = canonical_query(params or [])
    signed = sign_headers(config, method, endpoint.netloc, canonical_uri, query,
                          headers or {}, payload_hash, datetime.now(timezone.utc))
    # The URL goes out already encoded, so it is sent exactly as signed: urllib3 leaves %XX escapes
    # and unreserved characters alone, and the encoding above produces nothing else.
    return f'{endpoint.scheme}://{endpoint.netloc}{canonical_uri}' + (f'?{query}' if query else ''), signed

def payload_hash_for(body: bytes) -> str:
    '''
    The SHA-256 a request signs for its body
    '''
    return hashlib.sha256(body).hexdigest() if body else EMPTY_PAYLOAD_HASH
