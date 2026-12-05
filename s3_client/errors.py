'''
What the client raises
'''
from contextlib import contextmanager

class ObjectStorageException(Exception):
    '''
    Object Storage exceptions
    '''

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
    def __init__(self, message: str, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code

class PreconditionFailed(ObjectStorageException):
    '''
    A conditional write was refused: `if_none_match` and the object exists, or `if_match` and its
    ETag is not the one given (HTTP 412).

    Whether that is a race lost depends on the store. Behind a gateway that does not implement the
    condition atomically (rclone's `serve s3` does not) two writers can both succeed.
    '''


@contextmanager
def translating(action: str, *also: type[Exception]):
    '''
    Turn a failed request into the ObjectStorageException a caller sees, worded `<action>: <why>`.
    A 412 becomes PreconditionFailed. `also` names other exceptions to treat the same way, such as
    the XML parse error of a listing
    '''
    try:
        yield
    except S3RequestError as e:
        raise (PreconditionFailed if e.status == 412 else ObjectStorageException)(f'{action}: {e}') from e
    except also as e:
        raise ObjectStorageException(f'{action}: {e}') from e
