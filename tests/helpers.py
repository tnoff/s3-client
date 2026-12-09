import asyncio
import base64
import hashlib
import io
import re
import uuid
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import parse_qsl, unquote

import urllib3
from aiohttp import web
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

import s3_client
from s3_client import aio as s3_aio, digest as s3_digest, sync as s3_sync
from s3_client.signing import sign_headers

async def call(variant, name, *args, **kwargs):
    '''
    A call of the library, synchronous or asyncio. The synchronous calls block, so they run in a thread to
    leave the test server's event loop free.
    '''
    if variant == 'async':
        return await getattr(s3_aio, f'{name}_async')(*args, **kwargs)
    return await asyncio.to_thread(getattr(s3_client, name), *args, **kwargs)

def patch_everywhere(monkeypatch, name, value):
    '''
    Set a module level tunable in every module that imported it by name
    '''
    for module in (s3_digest, s3_sync, s3_aio):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, value)

ENV = {
    'AWS_ACCESS_KEY_ID': 'test-key',
    'AWS_SECRET_ACCESS_KEY': 'test-secret',
    'AWS_REGION': 'us-ashburn-1',
    'AWS_ENDPOINT_URL_S3': 'https://ns.compat.objectstorage.us-ashburn-1.oraclecloud.com',
}


def make_response(status: int = 200, content: bytes = b'', headers: dict | None = None) -> urllib3.HTTPResponse:
    return urllib3.HTTPResponse(body=io.BytesIO(content), status=status, headers=headers or {}, preload_content=False)


class FakeStore:
    '''
    Stands in for the connection pool: records each request and answers from a queue.
    '''
    def __init__(self):
        self.calls = []
        self.responses = []
        self.error = None

    def __call__(self, config):
        self.config = config  # pylint: disable=attribute-defined-outside-init
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def request(self, method, url, body=None, headers=None, preload_content=True):
        if hasattr(body, 'read'):
            # A streamed file: take its bytes now, the caller closes it once the call returns.
            body = body.read()
        self.calls.append({'method': method, 'url': url, 'data': body, 'headers': headers})
        if self.error:
            raise self.error
        response = self.responses.pop(0) if self.responses else make_response()
        if preload_content:
            _ = response.data  # reads and keeps the body, as a preloaded response does
        return response


class FakeServer:
    '''
    An S3 stand-in: records every request it gets and answers from a queue of (status, body, headers).
    Each request is also checked as a store would check it: its signature is recomputed from what
    actually arrived on the wire, which catches a URL that was signed one way and sent another.
    '''
    def __init__(self):
        self.calls = []
        self.answers = []
        self.bad_signatures = []

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        self.calls.append({'method': request.method, 'path': request.raw_path, 'headers': dict(request.headers), 'body': body})
        self._check_signature(request, body)
        status, content, headers = self.answers.pop(0) if self.answers else (200, b'', {})
        if headers.get('X-Drop-After'):
            # Promise the whole body, send part of it, then hang up.
            cut = int(headers['X-Drop-After'])
            response = web.StreamResponse(status=status, headers={'Content-Length': str(len(content))})
            await response.prepare(request)
            await response.write(content[:cut])
            request.transport.close()
            return response
        return web.Response(status=status, body=content, headers=headers)

    def _check_signature(self, request: web.Request, body: bytes):
        auth = request.headers['Authorization']
        signed_names = auth.split('SignedHeaders=', 1)[1].split(',', 1)[0].split(';')
        extra = {name: request.headers[name] for name in signed_names
                 if name not in ('host', 'x-amz-date', 'x-amz-content-sha256', 'x-amz-security-token')}
        path, _, query = request.raw_path.partition('?')
        expected = sign_headers(
            CONFIG_FOR_SERVER['config'], request.method, request.host, path, query, extra,
            request.headers['x-amz-content-sha256'],
            datetime.strptime(request.headers['x-amz-date'], '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc))
        if expected['authorization'] != auth or request.headers['x-amz-content-sha256'] != hashlib.sha256(body).hexdigest():
            self.bad_signatures.append(request.raw_path)


CONFIG_FOR_SERVER = {}


class FakeOciServer:
    '''
    An Object Storage stand-in with a bucket in memory. Every request is checked as OCI checks it: the
    signature is verified with the public key against what arrived on the wire, and a write's body must
    match the hash and length that were signed. `answers` is a queue of (status, body, headers) that take
    precedence over the bucket.
    '''
    def __init__(self, public_key, namespace: str):
        self.public_key = public_key
        self.namespace = namespace
        self.calls = []
        self.answers = []
        self.bad_signatures = []
        self.key_ids = []
        self.objects = {}

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        self.calls.append({'method': request.method, 'path': request.raw_path, 'headers': dict(request.headers), 'body': body})
        self._check_signature(request, body)
        if self.answers:
            status, content, headers = self.answers.pop(0)
            return web.Response(status=status, body=content, headers=headers)
        return self._route(request, body)

    def _check_signature(self, request: web.Request, body: bytes):
        fields = dict(re.findall(r'(\w+)="([^"]*)"', request.headers['Authorization']))
        names = fields['headers'].split()
        lines = [f'(request-target): {request.method.lower()} {request.raw_path}' if name == '(request-target)'
                 else f'{name}: {request.headers[name]}' for name in names]
        self.key_ids.append(fields['keyId'])
        try:
            self.public_key.verify(base64.b64decode(fields['signature']), '\n'.join(lines).encode(),
                                   padding.PKCS1v15(), hashes.SHA256())
        except Exception:  # pylint: disable=broad-exception-caught
            self.bad_signatures.append(request.raw_path)
            return
        if request.method == 'PUT' and (
                request.headers['x-content-sha256'] != base64.b64encode(hashlib.sha256(body).digest()).decode()
                or int(request.headers['content-length']) != len(body)):
            self.bad_signatures.append(request.raw_path)

    @staticmethod
    def _error(status: int, code: str, message: str) -> web.Response:
        return web.json_response({'code': code, 'message': message}, status=status,
                                 headers={'opc-request-id': f'req-{uuid.uuid4().hex[:8]}'})

    def _route(self, request: web.Request, body: bytes) -> web.Response:
        path, _, query = request.raw_path.partition('?')
        _, _, namespace, _, bucket, _, *rest = path.split('/')
        if namespace != self.namespace:
            return self._error(404, 'NamespaceNotFound', f'The namespace {namespace} was not found')
        if not rest:
            return self._listing(bucket, dict(parse_qsl(query)))
        return self._object(request, bucket, unquote(rest[0]), body)

    def _object(self, request, bucket, key, body):
        found = self.objects.get((bucket, key))
        if request.method == 'PUT':
            return self._put(request, bucket, key, body, found)
        if found is None:
            return self._missing(request, bucket, key)
        if request.method == 'DELETE':
            del self.objects[(bucket, key)]
            return web.Response(status=204)
        headers = {'ETag': found['etag'], 'Last-Modified': format_datetime(found['modified'], usegmt=True),
                   'Content-Type': found['content_type']}
        if request.method == 'HEAD':
            return web.Response(headers={**headers, 'Content-Length': str(len(found['body']))})
        return web.Response(body=found['body'], headers=headers)

    def _missing(self, request, bucket, key):
        if request.method == 'HEAD':
            return web.Response(status=404)
        return self._error(404, 'ObjectNotFound', f"The object '{key}' was not found in the bucket '{bucket}'")

    def _put(self, request, bucket, key, body, found):
        if request.headers.get('If-None-Match') == '*' and found:
            return self._error(412, 'IfNoneMatchFailed', "The If-None-Match header is '*' but there is an existing entity")
        if 'If-Match' in request.headers and (not found or request.headers['If-Match'] != found['etag']):
            return self._error(412, 'IfMatchFailed', f"The If-Match header is '{request.headers['If-Match']}'")
        etag = str(uuid.uuid4())
        self.objects[(bucket, key)] = {'body': body, 'etag': etag, 'modified': datetime.now(timezone.utc),
                                       'content_type': request.headers.get('Content-Type', 'application/octet-stream')}
        return web.Response(headers={'ETag': etag, 'opc-request-id': 'req-put'})

    def _listing(self, bucket, query):
        names = sorted(name for (b, name) in self.objects if b == bucket and name.startswith(query.get('prefix', ''))
                       and name >= query.get('start', ''))
        limit = int(query.get('limit', 1000))
        page = {'objects': [{'name': name, 'size': len(self.objects[(bucket, name)]['body']),
                             'etag': self.objects[(bucket, name)]['etag'],
                             'timeModified': self.objects[(bucket, name)]['modified'].isoformat()}
                            for name in names[:limit]]}
        if len(names) > limit:
            page['nextStartWith'] = names[limit]
        return web.json_response(page)
