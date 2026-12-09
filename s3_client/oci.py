'''
Oracle Object Storage's native API: requests signed with OCI's HTTP signature scheme, answers in JSON.

Pods that hold a federated resource principal (an RPST token and a private key, written by the RPST
sidecar) cannot use OCI's S3 compatibility endpoint, which only takes customer secret keys; the native
API takes the principal directly. An API key (tenancy, user and fingerprint) signs the same way.

RSA signing needs `cryptography`, from the `oci` extra. Importing this module without it works; using
an OciConfig does not.
'''
import base64
import functools
import json
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import quote, urlsplit

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
except ImportError:  # the `oci` extra is not installed
    hashes = serialization = padding = None

from s3_client.config import OciConfig
from s3_client.errors import ObjectStorageException

# What a listing asks OCI to return for each object.
LISTING_FIELDS = 'name,size,etag,timeModified'
LISTING_PAGE_SIZE = '1000'
# Headers of a write that are signed along with the request line, host and date. The order is the one the
# OCI SDK signs in; the signature is over these lines in this order.
BODY_HEADERS = ('content-length', 'content-type', 'x-content-sha256')
BODY_METHODS = ('PUT', 'POST', 'PATCH')

def _require_cryptography() -> None:
    if serialization is None:
        raise ObjectStorageException('Talking to OCI Object Storage needs cryptography: install s3-client[oci]')

@functools.lru_cache(maxsize=4)
def _private_key(pem: bytes):
    return serialization.load_pem_private_key(pem, password=None)

def principal(config: OciConfig):
    '''
    The keyId and private key a request is signed with. Read on every call, because the RPST sidecar
    rewrites both files as the token rotates.
    '''
    _require_cryptography()
    try:
        key = _private_key(config.private_key_path.read_bytes())
        if config.rpst_path is None:
            return f'{config.tenancy}/{config.user}/{config.fingerprint}', key
        return f'ST${config.rpst_path.read_text(encoding="utf-8").strip()}', key
    except (OSError, ValueError) as e:
        raise ObjectStorageException(f'Cannot read the OCI principal: {e}') from e

def sign_headers(method: str, url: str, headers: dict[str, str], payload_hash: str, content_length: int, #pylint:disable=too-many-arguments,too-many-positional-arguments,too-many-locals
                 key_id: str, private_key, now: datetime) -> dict[str, str]:
    '''
    Sign a request (draft-cavage-12, rsa-sha256) and return its headers, Authorization included, and
    without Host or Content-Length: the HTTP client sets Host from the URL, and the transport sends the
    length of the body, to the values that were signed.

    GET, HEAD and DELETE sign the request line, host and date; a write adds its length, type and the
    base64 SHA-256 of its body (`payload_hash` is the hex one, as for SigV4).
    '''
    parts = urlsplit(url)
    target = parts.path + (f'?{parts.query}' if parts.query else '')
    signed = {k.lower(): v for k, v in headers.items()}
    signed['host'] = parts.netloc
    signed['date'] = format_datetime(now.astimezone(timezone.utc), usegmt=True)
    names = ['date', '(request-target)', 'host']
    if method in BODY_METHODS:
        signed['x-content-sha256'] = base64.b64encode(bytes.fromhex(payload_hash)).decode('utf-8')
        signed['content-length'] = str(content_length)
        signed.setdefault('content-type', 'application/octet-stream')
        names += BODY_HEADERS
    lines = [f'(request-target): {method.lower()} {target}' if name == '(request-target)' else f'{name}: {signed[name]}'
             for name in names]
    signature = base64.b64encode(
        private_key.sign('\n'.join(lines).encode('utf-8'), padding.PKCS1v15(), hashes.SHA256())).decode('utf-8')
    signed['authorization'] = (f'Signature algorithm="rsa-sha256",headers="{" ".join(names)}",'
                               f'keyId="{key_id}",signature="{signature}",version="1"')
    del signed['host']
    signed.pop('content-length', None)
    return signed

def _quote(value: str) -> str:
    return quote(value, safe='')

def prepare_request(config: OciConfig, method: str, bucket: str, key: str, #pylint:disable=too-many-arguments,too-many-positional-arguments
                    params: list[tuple[str, str]] | None, payload_hash: str, headers: dict[str, str] | None,
                    content_length: int) -> tuple[str, dict[str, str]]:
    '''
    The URL and signed headers for one request, `<endpoint>/n/<namespace>/b/<bucket>/o/<key>`. Signed
    afresh on every call, so a retry carries a current date.

    The whole key is encoded, `/` included, so a key never reads as a path; only a key that is itself `.`
    or `..` is refused, because an HTTP client would resolve it.
    '''
    if key in ('.', '..'):
        raise ObjectStorageException(f'Key {key!r} would be resolved by an HTTP client into another key')
    endpoint = urlsplit(config.endpoint)
    path = f'{endpoint.path.rstrip("/")}/n/{_quote(config.namespace)}/b/{_quote(bucket)}/o'
    if key:
        path += f'/{_quote(key)}'
    query = '&'.join(f'{_quote(name)}={_quote(value)}' for name, value in params or [])
    url = f'{endpoint.scheme}://{endpoint.netloc}{path}' + (f'?{query}' if query else '')
    headers = dict(headers or {})
    for name in headers:
        if name.lower() == 'if-match':
            # OCI's entity tags are not quoted, and it compares the header as it is given.
            headers[name] = headers[name].strip('"')
    key_id, private_key = principal(config)
    return url, sign_headers(method, url, headers, payload_hash, content_length, key_id, private_key,
                             datetime.now(timezone.utc))

def _header(headers, name: str) -> str | None:
    for header, value in (headers or {}).items():
        if header.lower() == name:
            return value
    return None

def error_fields(content: bytes, headers) -> dict[str, str | None]:
    '''
    The `code` and `message` of an OCI error answer (JSON), and its `opc-request-id` header as the
    `request_id`; each None when absent. A HEAD answer has no body, so no code, as with S3.
    '''
    try:
        data = json.loads(content)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        data = {}
    return {'code': data.get('code'), 'message': data.get('message'), 'request_id': _header(headers, 'opc-request-id')}

class OciListing:
    '''
    The state of a listing across its pages: the query for the next one and the objects found so far
    '''
    def __init__(self, prefix: str):
        self.prefix = prefix
        self.start = None
        self.more = True
        self.found = []

    def params(self) -> list[tuple[str, str]]:
        '''
        The query for the next page
        '''
        params = [('fields', LISTING_FIELDS), ('limit', LISTING_PAGE_SIZE)]
        if self.prefix:
            params.append(('prefix', self.prefix))
        if self.start:
            params.append(('start', self.start))
        return params

    def add(self, content: bytes) -> None:
        '''
        Take a page's answer
        '''
        page = json.loads(content)
        for element in page.get('objects') or []:
            self.found.append({
                'key': element.get('name'),
                'last_modified': datetime.fromisoformat(element.get('timeModified')),
                'size': int(element.get('size') or 0),
                'etag': (element.get('etag') or '').strip('"'),
            })
        self.start = page.get('nextStartWith')
        self.more = bool(self.start)

    def results(self) -> list[dict]:
        '''
        Every object found, newest first
        '''
        return sorted(self.found, key=lambda x: x['last_modified'], reverse=True)
