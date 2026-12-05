'''
Content digests in object keys
'''
import hashlib
import re
from pathlib import Path

# Hex characters of the SHA-256 kept in a key. 128 bits is far beyond what catching corruption needs and
# keeps keys short.
DIGEST_LENGTH = 32
DIGEST_CHUNK_BYTES = 1024 * 1024
# Bytes moved between a file and the socket at a time by the asyncio upload and download.
STREAM_CHUNK_BYTES = 256 * 1024
# `<stem>.sha256-<digest><suffix>`; the marker keeps a key from before digests from ever matching.
_KEY_DIGEST = re.compile(rf'\.sha256-(?P<digest>[0-9a-f]{{{DIGEST_LENGTH}}})(?:\.[^./]*)?$')

def content_digest(data: bytes) -> str:
    '''
    The digest of some bytes, in the form key_with_digest embeds.
    '''
    return hashlib.sha256(data).hexdigest()[:DIGEST_LENGTH]

def file_digest(file_path: Path) -> str:
    '''
    The digest of a file's content, read in chunks so a large file is never held whole.
    '''
    sha = hashlib.sha256()
    with Path(file_path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(DIGEST_CHUNK_BYTES), b''):
            sha.update(chunk)
    return sha.hexdigest()[:DIGEST_LENGTH]

def key_with_digest(key: str, digest: str) -> str:
    '''
    Embed a content digest in an object key: `queue/a.pcm` becomes `queue/a.sha256-<digest>.pcm`.

    The key then names the exact bytes it should hold. Every upload and download of that key
    checks them, whichever pod does it, without the digest having to travel anywhere else (the broker
    registry, the cache catalog and the HTTP seam only ever carry the key).
    '''
    suffix = Path(key).suffix
    stem = key[:-len(suffix)] if suffix else key
    return f'{stem}.sha256-{digest}{suffix}'

def key_digest(key: str) -> str | None:
    '''
    The digest embedded in an object key, or None for a key without one (every key from before digests).
    '''
    match = _KEY_DIGEST.search(str(key))
    return match.group('digest') if match else None
