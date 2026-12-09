'''
Where requests go, what they are signed with, and how long and how often they are tried
'''
import configparser
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from s3_client.errors import ObjectStorageException

logger = logging.getLogger(__name__)

DEFAULT_REGION = 'us-east-1'
# Defaults for the tunables below; each can be overridden from the environment (see config_from_env).
# Seconds. Objects are whole songs held in memory, so the read timeout is generous.
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_READ_TIMEOUT = 300.0
# Attempts per request, the first included, as AWS_MAX_ATTEMPTS counts them: 5 is boto3's default.
# Retries cover connection errors, throttling and 5xx. The signature stays valid across them: S3
# allows 15 minutes of clock skew.
DEFAULT_MAX_ATTEMPTS = 5
# Seconds; urllib3 doubles it each retry.
DEFAULT_RETRY_BACKOFF = 0.5
# Not configurable: these are the statuses S3 documents as worth retrying.
RETRY_STATUSES = (429, 500, 502, 503, 504)

@dataclass(frozen=True)
class S3Config:
    '''
    Where requests go, what they are signed with, and how long and how often they are tried.
    '''
    endpoint: str
    region: str
    access_key_id: str
    secret_access_key: str
    session_token: str | None = None
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    read_timeout: float = DEFAULT_READ_TIMEOUT
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    retry_backoff: float = DEFAULT_RETRY_BACKOFF

@dataclass(frozen=True)
class OciConfig:
    '''
    Oracle Object Storage's native API: where requests go, the principal they are signed with, and how long
    and how often they are tried. The principal is a resource principal (`rpst_path`, the token the RPST
    sidecar writes, with the key beside it) or, when `rpst_path` is None, an API key (`tenancy`, `user` and
    `fingerprint`, with the key at `private_key_path`).
    '''
    endpoint: str
    region: str
    namespace: str
    private_key_path: Path
    rpst_path: Path | None = None
    tenancy: str | None = None
    user: str | None = None
    fingerprint: str | None = None
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    read_timeout: float = DEFAULT_READ_TIMEOUT
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    retry_backoff: float = DEFAULT_RETRY_BACKOFF

Config = S3Config | OciConfig

def _env_number(env, name: str, default, cast, minimum):
    raw = env.get(name)
    if raw is None or raw == '':
        return default
    try:
        value = cast(raw)
    except ValueError as e:
        raise ObjectStorageException(f'{name} must be a number, got {raw!r}') from e
    if value < minimum:
        raise ObjectStorageException(f'{name} must be at least {minimum}, got {raw!r}')
    return value

def _shared_credentials(env) -> tuple[str, str, str | None] | None:
    '''
    Keys from the shared credentials file, the way boto3 read it: the file named by
    AWS_SHARED_CREDENTIALS_FILE (else ~/.aws/credentials), section AWS_PROFILE (else `default`).
    The deployed pods get theirs here, from a mounted file. None when the file, the section or
    either key is missing or unreadable.
    '''
    path = Path(env.get('AWS_SHARED_CREDENTIALS_FILE') or '~/.aws/credentials').expanduser()
    parser = configparser.RawConfigParser()
    try:
        parser.read(path, encoding='utf-8')
    except (configparser.Error, UnicodeDecodeError) as e:
        logger.warning('Could not parse the credentials file %s: %s', path, e)
        return None
    section = env.get('AWS_PROFILE') or 'default'
    if not parser.has_section(section):
        return None
    access_key_id = parser.get(section, 'aws_access_key_id', fallback=None)
    secret_access_key = parser.get(section, 'aws_secret_access_key', fallback=None)
    if not access_key_id or not secret_access_key:
        return None
    return access_key_id.strip(), secret_access_key.strip(), parser.get(section, 'aws_session_token', fallback=None)

def _tunables(env) -> dict:
    return {
        'connect_timeout': _env_number(env, 'S3_CONNECT_TIMEOUT', DEFAULT_CONNECT_TIMEOUT, float, 0.001),
        'read_timeout': _env_number(env, 'S3_READ_TIMEOUT', DEFAULT_READ_TIMEOUT, float, 0.001),
        'max_attempts': _env_number(env, 'AWS_MAX_ATTEMPTS', DEFAULT_MAX_ATTEMPTS, int, 1),
        'retry_backoff': _env_number(env, 'S3_RETRY_BACKOFF', DEFAULT_RETRY_BACKOFF, float, 0),
    }

def _oci_config_from_env(env) -> OciConfig:
    region = env.get('OCI_REGION') or env.get('OCI_RESOURCE_PRINCIPAL_REGION') or env.get('OCI_CLI_REGION')
    namespace = env.get('OCI_NAMESPACE')
    if not region or not namespace:
        raise ObjectStorageException('S3_BACKEND=oci needs OCI_NAMESPACE and a region '
                                     '(OCI_REGION, or OCI_RESOURCE_PRINCIPAL_REGION as the pods set it)')
    endpoint = env.get('OCI_ENDPOINT_URL') or f'https://objectstorage.{region}.oraclecloud.com'
    rpst, pem = env.get('OCI_RESOURCE_PRINCIPAL_RPST'), env.get('OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM')
    if rpst and pem:
        principal = {'rpst_path': Path(rpst), 'private_key_path': Path(pem)}
    elif all(env.get(name) for name in ('OCI_CLI_TENANCY', 'OCI_CLI_USER', 'OCI_CLI_FINGERPRINT', 'OCI_CLI_KEY_FILE')):
        principal = {'private_key_path': Path(env['OCI_CLI_KEY_FILE']).expanduser(), 'tenancy': env['OCI_CLI_TENANCY'],
                     'user': env['OCI_CLI_USER'], 'fingerprint': env['OCI_CLI_FINGERPRINT']}
    else:
        raise ObjectStorageException('S3_BACKEND=oci needs a principal: OCI_RESOURCE_PRINCIPAL_RPST and '
                                     'OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM, or OCI_CLI_TENANCY, OCI_CLI_USER, '
                                     'OCI_CLI_FINGERPRINT and OCI_CLI_KEY_FILE')
    return OciConfig(endpoint=endpoint.rstrip('/'), region=region, namespace=namespace, **principal, **_tunables(env))

def config_from_env(environ: dict | None = None) -> Config:
    '''
    Read the configuration from the environment: an S3Config, under the variable names boto3 used, or when
    S3_BACKEND=oci an OciConfig for Oracle's native Object Storage API (see below).

    The tunables are optional, each falling back to its DEFAULT_* constant:

        S3_CONNECT_TIMEOUT / S3_READ_TIMEOUT   seconds
        AWS_MAX_ATTEMPTS                       attempts per request, the first included (1 = no retries)
        S3_RETRY_BACKOFF                       seconds before the first retry, doubling after

    With S3_BACKEND=oci:

        OCI_NAMESPACE                          the tenancy's Object Storage namespace
        OCI_REGION                             or OCI_RESOURCE_PRINCIPAL_REGION, as the pods set it
        OCI_ENDPOINT_URL                       optional, default https://objectstorage.<region>.oraclecloud.com
        OCI_RESOURCE_PRINCIPAL_RPST and OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM
                                               the files the RPST sidecar writes (a resource principal), or
        OCI_CLI_TENANCY, OCI_CLI_USER, OCI_CLI_FINGERPRINT and OCI_CLI_KEY_FILE
                                               an API key
    '''
    env = os.environ if environ is None else environ
    backend = (env.get('S3_BACKEND') or 's3').lower()
    if backend == 'oci':
        return _oci_config_from_env(env)
    if backend != 's3':
        raise ObjectStorageException(f'S3_BACKEND must be s3 or oci, got {backend!r}')
    access_key_id = env.get('AWS_ACCESS_KEY_ID')
    secret_access_key = env.get('AWS_SECRET_ACCESS_KEY')
    session_token = env.get('AWS_SESSION_TOKEN')
    if not access_key_id or not secret_access_key:
        shared = _shared_credentials(env)
        if shared is None:
            raise ObjectStorageException('AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY must be set, '
                                         'or AWS_SHARED_CREDENTIALS_FILE must name a credentials file that has them')
        access_key_id, secret_access_key, session_token = shared
    region = env.get('AWS_REGION') or env.get('AWS_DEFAULT_REGION') or DEFAULT_REGION
    endpoint = env.get('AWS_ENDPOINT_URL_S3') or env.get('AWS_ENDPOINT_URL') \
        or f'https://s3.{region}.amazonaws.com'
    return S3Config(
        endpoint=endpoint.rstrip('/'),
        region=region,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        session_token=session_token or None,
        **_tunables(env),
    )
