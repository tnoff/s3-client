'''
What the calls share beyond signing: what HEAD tells about an object, and the request headers
for ranges and conditional writes
'''
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Mapping

from s3_client.errors import ObjectStorageException, S3RequestError
from s3_client.telemetry import note

@dataclass(frozen=True)
class ObjectInfo:
    '''
    What a HEAD request says about an object.
    '''
    size: int
    etag: str
    last_modified: datetime | None
    content_type: str | None

def object_info(headers: Mapping[str, str]) -> ObjectInfo:
    '''
    The ObjectInfo for the headers of a HEAD (or GET) answer. The ETag comes without its quotes.
    '''
    last_modified = headers.get('Last-Modified')
    try:
        return ObjectInfo(size=int(headers.get('Content-Length', 0)),
                          etag=headers.get('ETag', '').strip('"'),
                          last_modified=parsedate_to_datetime(last_modified) if last_modified else None,
                          content_type=headers.get('Content-Type'))
    except (TypeError, ValueError) as e:
        raise ObjectStorageException(f'Unreadable object headers: {e}') from e

def found_object(headers: Mapping[str, str]) -> ObjectInfo:
    '''
    What a HEAD that found the object returns: its ObjectInfo, noted on the call's span as found
    '''
    note(found=True)
    return object_info(headers)

def listed(pager) -> list[dict]:
    '''
    What a finished listing returns: the pager's results, with their number noted on the call's span
    '''
    results = pager.results()
    note(objects=len(results))
    return results

def range_header(start: int | None, end: int | None) -> dict[str, str]:
    '''
    The Range header for bytes `start` to `end`, both inclusive as in HTTP. `end` None reads to
    the end of the object, `start` None with an `end` is not supported.
    '''
    if start is None and end is None:
        return {}
    if start is None or start < 0 or (end is not None and end < start):
        raise ObjectStorageException(f'Invalid byte range {start}-{end}')
    return {'Range': f'bytes={start}-{"" if end is None else end}'}

def range_honoured(status: int, start: int | None, end: int | None) -> bool:
    '''
    Whether an answer to a ranged GET is what was asked for. A store that ignores Range answers
    200 with the whole object, which is only right when the whole object was wanted
    '''
    return status == 206 or (status == 200 and not start and end is None)

def write_headers(*, content_md5: str | None = None, content_type: str | None = None,
                  if_match: str | None = None, if_none_match: str | None = None) -> dict[str, str]:
    '''
    The headers of a PUT: the Content-MD5 the store checks the body against, and the optional
    conditions it must hold for the write to happen (HTTP 412 otherwise).

    if_none_match   '*' writes only if there is no object under the key
    if_match        an ETag: writes only over the object that has it
    '''
    headers = {}
    if content_md5:
        headers['Content-MD5'] = content_md5
    if content_type:
        headers['Content-Type'] = content_type
    if if_match is not None:
        headers['If-Match'] = if_match if if_match.startswith(('"', 'W/')) else f'"{if_match}"'
    if if_none_match is not None:
        headers['If-None-Match'] = if_none_match
    return headers

def head_failure(error: S3RequestError) -> None:
    '''
    What a failed HEAD means: None for a key that is not there, an ObjectStorageException for anything else
    '''
    if error.status == 404:
        note(found=False)
        return None
    raise ObjectStorageException(f'Error reading object info: {error}') from error

def check_range_honoured(status: int, bucket: str, key: str, start: int | None, end: int | None) -> None:
    '''
    Raise unless the answer to a ranged GET is what was asked for (see range_honoured)
    '''
    if not range_honoured(status, start, end):
        raise ObjectStorageException(f'Error downloading object: the store ignored the Range header for {bucket}/{key}')
