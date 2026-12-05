import hashlib
import io
from datetime import datetime, timezone

import urllib3
from aiohttp import web

from s3_client import aio as s3_aio, digest as s3_digest, sync as s3_sync
from s3_client.signing import sign_headers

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
