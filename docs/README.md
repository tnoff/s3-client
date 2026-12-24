# s3-client

A small S3 client for S3-compatible object stores (Oracle Object Storage's S3 API, the
`rclone serve s3` gateway, MinIO), with a synchronous API (urllib3) and an asyncio one (aiohttp). Requests are signed
with AWS Signature Version 4 by this library, path-style addressing only.

It can also talk to Oracle Object Storage's native API, signed with an OCI resource principal or API key, which is
what a pod that holds a federated principal needs (the S3 endpoint on OCI only takes secret keys). The same calls work
either way; the environment picks the backend (see Configuration).

It exists in place of boto3 because boto3 tracks AWS's defaults, and when those change (the CRC32
checksums of boto3 1.36) other S3 implementations break, while its near-daily releases made every bump a
release for every project that uses it. The calls here have not changed in years.

Install it from a release tag; it is not published to PyPI:

```
s3-client @ https://github.com/tnoff/s3-client/archive/refs/tags/v0.5.0.tar.gz
```

That installs the synchronous calls, whose only dependency is urllib3. The asyncio calls need aiohttp, which is
the `async` extra:

```
s3-client[async] @ https://github.com/tnoff/s3-client/archive/refs/tags/v0.5.0.tar.gz
```

Without the extra, `import s3_client` still works; `import s3_client.aio` raises an `ImportError` that says to install it.

### Installing for Oracle's native API

Oracle's native API signs with RSA, which needs cryptography: the `oci` extra. Install it on its own, or with the
asyncio calls:

```
s3-client[oci] @ https://github.com/tnoff/s3-client/archive/refs/tags/v0.5.0.tar.gz
s3-client[async,oci] @ https://github.com/tnoff/s3-client/archive/refs/tags/v0.5.0.tar.gz
```

Those are the lines for `requirements.txt` or a project's `dependencies`. As a command:

```
pip install "s3-client[async,oci] @ https://github.com/tnoff/s3-client/archive/refs/tags/v0.5.0.tar.gz"
```

The extra arrived in v0.5.0. Without it everything else works, and using an `OciConfig` raises an error that says to
install it. Then pick the backend with `S3_BACKEND=oci` (see Configuration below).

## Configuration

Read from the environment, under the names boto3 used, so a deployment that already sets them needs no
change. Or build an `S3Config` yourself and pass it as `config=` to any call.

| Variable | |
|---|---|
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | static keys (on Oracle, a Customer Secret Key) |
| `AWS_SESSION_TOKEN` | optional, for temporary credentials |
| `AWS_SHARED_CREDENTIALS_FILE`, `AWS_PROFILE` | where to read the keys when the two above are unset (default `~/.aws/credentials`, profile `default`) |
| `AWS_REGION`, `AWS_DEFAULT_REGION` | the signing region (Oracle: for example `us-ashburn-1`) |
| `AWS_ENDPOINT_URL_S3`, `AWS_ENDPOINT_URL` | the endpoint; AWS's regional one when unset |
| `AWS_MAX_ATTEMPTS` | attempts per request, the first included (default 5) |
| `S3_CONNECT_TIMEOUT`, `S3_READ_TIMEOUT` | seconds (default 10 and 300) |
| `S3_RETRY_BACKOFF` | seconds before the first retry, doubling after (default 0.5) |

There is no instance role lookup, and only the credentials file is read, not `~/.aws/config`.

### Oracle's native API

Set `S3_BACKEND=oci` (the default is `s3`) and the same calls go to Oracle Object Storage's own API instead, as
`<endpoint>/n/<namespace>/b/<bucket>/o/<key>`. Or build an `OciConfig` yourself. The tunables above apply as they are.

| Variable | |
|---|---|
| `OCI_NAMESPACE` | the tenancy's Object Storage namespace |
| `OCI_REGION`, `OCI_RESOURCE_PRINCIPAL_REGION` | the region (the pods already set the second) |
| `OCI_ENDPOINT_URL` | optional; `https://objectstorage.<region>.oraclecloud.com` when unset |
| `OCI_RESOURCE_PRINCIPAL_RPST`, `OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM` | the two files the RPST sidecar writes: a resource principal, read again on every request so a rotated token is picked up |
| `OCI_CLI_TENANCY`, `OCI_CLI_USER`, `OCI_CLI_FINGERPRINT`, `OCI_CLI_KEY_FILE` | an API key, when there is no resource principal |

Differences from S3 that a caller can see:

- The ETag is a UUID, not an MD5, so a download is checked against the digest in its key and not against the ETag.
- `if_none_match='*'` and `if_match` are real preconditions: a write that loses raises `PreconditionFailed`.
- A missing bucket and a bucket you may not read both answer 404.
- Uploads are a single request, as for S3, so an object is limited to what OCI takes in one PUT; there is no multipart upload.

## Telemetry

If `opentelemetry-api` is installed (the `otel` extra), every call is one CLIENT span, `s3_client.<call>` (`s3_client.get_file`,
`s3_client.get_file_async`, ...), with the `bucket` and, where the call knows them, the `bytes` moved, the
`objects` listed or whether a HEAD `found` the object. Object keys and prefixes are never recorded. A failed
call ends its span with an error status and the exception, a cancelled one with an error status and the description `cancelled`, and any other call with an OK status. Without the API nothing is imported or wrapped, and
with the API but no SDK the spans are no-ops, so the library has no OpenTelemetry dependency and a consumer
that does not export telemetry sees no change. Install the `otel` extra (`pip install "s3-client[otel]"`, which
is `opentelemetry-api`) to get them; an application that already has the SDK has the API and needs nothing
more. The spans are listed in the [telemetry reference](docs/TELEMETRY.md).

## Calls

Every call exists twice: `name(...)` is synchronous and comes from `s3_client`, `name_async(...)` is for the event loop and comes from `s3_client.aio` (`from s3_client.aio import upload_file_async`). Both take
`config=` and raise `ObjectStorageException` (or a subclass) on failure.

| Call | |
|---|---|
| `upload_file(bucket, path, key=None)` | streams a file from disk; hashed first, never held whole |
| `put_bytes(bucket, key, data)` | small objects, held in memory |
| `get_file(bucket, key, path)` | streams to a temporary file beside `path` and replaces it once verified |
| `get_bytes(bucket, key, start=None, end=None)` | held in memory; `start` and `end` read a byte range (inclusive, as in HTTP) |
| `head_object(bucket, key)` | an `ObjectInfo` (size, etag, last_modified, content_type), or `None` if there is no such object |
| `list_objects(bucket, prefix)` | `[{'key', 'last_modified', 'size', 'etag'}]`, newest first, following every page |
| `delete_file(bucket, key)` | |
| `s3_request(...)` | one signed request, for anything not above |

`upload_file` and `put_bytes` also take `if_none_match='*'` (write only if the key is free) and
`if_match=<etag>` (write only over that version). A refused condition raises `PreconditionFailed`, which
is not retried.

**What the conditions guarantee depends on the store.** Behind `rclone serve s3`, the gateway used to
reach Oracle Object Storage without stored keys, `If-None-Match: *` is **not atomic**: in a test, two of
twenty parallel creates both succeeded. Do not build a lock on it there.

A ranged read from a store that ignores `Range` and answers with the whole object is an error, not a
silently wrong answer.

### Digests in keys

`key_with_digest('queue/a.pcm', content_digest(data))` gives `queue/a.sha256-<digest>.pcm`. Every upload and
download of such a key checks the bytes against the digest in it (`ObjectDigestMismatch` on a download that
does not match), so the key names exactly what it should hold. A download is also compared with the ETag,
which only warns, since a multipart ETag is not an MD5.

### Keys

Keys are encoded for you: spaces, `&`, `+`, `%`, `=` and unicode all work, and the URL is sent exactly as
it was signed. Pass the key as you mean it, not percent-encoded. A key with a `.` or `..` segment (`a/../b`) is refused, because an HTTP client would resolve it into a different key than the one signed; `x//y` and `a/` are fine.

### Proxies

Both forms honour `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY` (either case): the proxy for the endpoint's scheme is used unless `NO_PROXY` matches its host. Credentials in the proxy URL are sent as basic proxy authentication.
