'''
What the client raises
'''
from contextlib import contextmanager

# Response headers kept on an error: enough to match a failure to a store or gateway log line, and
# none that carry credentials.
KEPT_HEADERS = ('x-amz-request-id', 'x-amz-id-2', 'opc-request-id', 'date', 'etag')
# Bytes of the answer's body kept on an error.
BODY_EXCERPT_BYTES = 500

class ObjectStorageException(Exception):
    '''
    Object Storage exceptions.

    When the store answered with an error, these describe the answer (None when they do not apply):
    `status` (HTTP), `code` (the <Code>), `message` (the <Message>), `request_id` (the <RequestId>),
    `body` (the first 500 bytes of the body, decoded) and `headers` (`x-amz-request-id`, `x-amz-id-2`,
    `opc-request-id`, `Date` and `ETag`, keyed in lower case).
    '''
    def __init__(self, *args, status: int | None = None, code: str | None = None, message: str | None = None,  # pylint: disable=too-many-arguments
                 request_id: str | None = None, body: str | None = None, headers: dict[str, str] | None = None):
        super().__init__(*args)
        self.status = status
        self.code = code
        self.message = message
        self.request_id = request_id
        self.body = body
        self.headers = headers

    def copy_answer(self, other: 'ObjectStorageException') -> None:
        '''
        Take over what `other` says about the store's answer
        '''
        self.status = other.status
        self.code = other.code
        self.message = other.message
        self.request_id = other.request_id
        self.body = other.body
        self.headers = other.headers

class ObjectDigestMismatch(ObjectStorageException):
    '''
    A fetched object's bytes do not match the digest in its key.

    Its own type because a caller can act on it: a cached object that fails this check will fail it
    on every later fetch, so it is worth reporting to whoever can evict it. A fetch can also be cut
    short in transit, so whoever evicts should verify with a read of its own first.
    '''

class S3RequestError(ObjectStorageException):
    '''
    A request that failed: the store answered with an error, or could not be reached at all.
    '''

class PreconditionFailed(ObjectStorageException):
    '''
    A conditional write was refused: `if_none_match` and the object exists, or `if_match` and its
    ETag is not the one given (HTTP 412).

    Whether that is a race lost depends on the store. Behind a gateway that does not implement the
    condition atomically (rclone's `serve s3` does not) two writers can both succeed.
    '''


def body_excerpt(content: bytes) -> str | None:
    '''
    The first BODY_EXCERPT_BYTES of an answer's body as text, or None when it is empty
    '''
    if not content:
        return None
    return content[:BODY_EXCERPT_BYTES].decode('utf-8', errors='replace')

def answer_headers(headers) -> dict[str, str] | None:
    '''
    The KEPT_HEADERS of an answer, keyed in lower case, or None when it has none of them
    '''
    kept = {name.lower(): value for name, value in (headers or {}).items() if name.lower() in KEPT_HEADERS}
    return kept or None

@contextmanager
def translating(action: str, *also: type[Exception]):
    '''
    Turn a failed request into the ObjectStorageException a caller sees, worded `<action>: <why>`.
    A 412 becomes PreconditionFailed. `also` names other exceptions to treat the same way, such as
    the XML parse error of a listing.

    The exception raised carries the failed answer's `status`, `code`, `message`, `request_id`, `body`
    and `headers`, so a caller need not read `__cause__`
    '''
    try:
        yield
    except S3RequestError as e:
        raised = (PreconditionFailed if e.status == 412 else ObjectStorageException)(f'{action}: {e}')
        raised.copy_answer(e)
        raise raised from e
    except also as e:
        raise ObjectStorageException(f'{action}: {e}') from e
