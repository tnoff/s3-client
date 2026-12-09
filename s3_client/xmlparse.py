'''
Reading the XML an S3 store answers with
'''
# The only XML parsed is replies from our own object store.
import xml.etree.ElementTree as ET  # nosec B405
from datetime import datetime

def _local_name(tag: str) -> str:
    # S3 replies are namespaced; match on the local name so a store that omits the namespace parses too.
    return tag.rsplit('}', 1)[-1]

def _child_text(element: ET.Element, name: str) -> str | None:
    for child in element:
        if _local_name(child.tag) == name:
            return child.text
    return None

def error_fields(content: bytes) -> dict[str, str | None]:
    '''
    The <Code>, <Message> and <RequestId> of an S3 error answer; each is None when absent, and all are
    None if the body is not XML
    '''
    try:
        root = ET.fromstring(content)  # nosec B314
    except ET.ParseError:
        return {'code': None, 'message': None, 'request_id': None}
    return {
        'code': _child_text(root, 'Code'),
        'message': _child_text(root, 'Message'),
        'request_id': _child_text(root, 'RequestId'),
    }

def _parse_last_modified(value: str) -> datetime:
    '''
    A listing's LastModified
    '''
    # `2025-01-01T00:00:00.000Z`; fromisoformat reads the Z suffix from Python 3.11 on.
    return datetime.fromisoformat(value)

def parse_listing(content: bytes) -> tuple[list[dict], str | None]:
    '''
    One page of a ListObjectsV2 answer: its objects, and the token for the next page (None on the last).
    '''
    root = ET.fromstring(content)  # nosec B314
    results = []
    for element in root:
        if _local_name(element.tag) != 'Contents':
            continue
        results.append({
            'key': _child_text(element, 'Key'),
            'last_modified': _parse_last_modified(_child_text(element, 'LastModified')),
            'size': int(_child_text(element, 'Size') or 0),
            'etag': (_child_text(element, 'ETag') or '').strip('"'),
        })
    token = _child_text(root, 'NextContinuationToken')
    if _child_text(root, 'IsTruncated') != 'true' or not token:
        token = None
    return results, token

class ListingPager:
    '''
    The state of a ListObjectsV2 listing across its pages: the query to send for the next page, and the
    objects found so far. Shared by the synchronous and asyncio calls, which only differ in how they send
    '''
    def __init__(self, prefix: str):
        self.prefix = prefix
        self.token = None
        self.more = True
        self.found = []

    def params(self) -> list[tuple[str, str]]:
        '''
        The query for the next page
        '''
        params = [('list-type', '2'), ('prefix', self.prefix)]
        if self.token:
            params.append(('continuation-token', self.token))
        return params

    def add(self, content: bytes) -> None:
        '''
        Take a page's answer
        '''
        page, self.token = parse_listing(content)
        self.found.extend(page)
        self.more = self.token is not None

    def results(self) -> list[dict]:
        '''
        Every object found, newest first
        '''
        return sorted(self.found, key=lambda x: x['last_modified'], reverse=True)
