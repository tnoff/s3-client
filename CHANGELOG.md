# Changelog

All notable changes to s3-client will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
## [0.6.2] - 2026-12-27

### Changed

- Fixed a read of an object that is not there ending its span in ERROR. `get_bytes`, `get_file` and their asyncio forms still raise `ObjectStorageException` (status 404) as before, but the span now ends OK with `found` false, as a HEAD's does, so a caller that reads a cache before filling it no longer shows an error span, or trips the S3 Client Calls Failing alert, on every miss. A 404 for a missing bucket (`NoSuchBucket`, `BucketNotFound`) and every other failure still end the span in ERROR with the exception recorded.

## [0.6.1] - 2026-12-24

### Changed

- A Grafana dashboard (S3 Client, with a Service selector) and an alert rule for failing S3 calls now live in this repo's `observability/` folder and are applied to Grafana from here. The library itself is unchanged.
- Every call's span now ends with a status. A call that succeeded left its span UNSET, which a consumer counting OK and ERROR spans saw as a third kind of outcome (the db pod's `s3_client.upload_file_async` spans were UNSET in Tempo). A successful call ends its span OK, and an asyncio call that was cancelled ends it ERROR with the description `cancelled`, since a cancellation is not an exception and the SDK did not mark it. A failed call is unchanged: ERROR with the exception recorded.

## [0.6.0] - 2026-12-19

### Changed

- Added optional OpenTelemetry spans: when `opentelemetry-api` is installed (the new `otel` extra, `pip install "s3-client[otel]"`), every call, synchronous and asyncio, is a CLIENT span named `s3_client.<call>` with the `bucket` and, where known, the `bytes` moved, the `objects` listed or whether a HEAD `found` the object; keys and prefixes are never recorded and a failed call ends its span with an error status. Nothing is imported or wrapped without the API, and it is not a dependency of the library, only an optional extra. The spans are documented in `docs/TELEMETRY.md`.

## [0.5.2] - 2026-12-16

### Changed

- Bumped urllib3 to v2.8.1

## [0.5.1] - 2026-12-09

### Changed

- Fixed `delete_file` and `delete_file_async` raising when the object is not there on Oracle's native API (`S3_BACKEND=oci`), which answers 404 `ObjectNotFound`. They now succeed, as they do on S3, so the same call behaves the same whichever store is behind it. A missing bucket and every other failure still raise.

## [0.5.0] - 2026-12-09

### Changed

- Added Oracle Object Storage's native API as a second backend, for pods that hold a federated resource principal and so cannot use OCI's S3 endpoint. Set `S3_BACKEND=oci` (or build an `OciConfig`) and the same calls, synchronous and asyncio, go to `<endpoint>/n/<namespace>/b/<bucket>/o/<key>`, signed with the resource principal the RPST sidecar writes (`OCI_RESOURCE_PRINCIPAL_RPST`, `OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM`, read again on every request so a rotated token is picked up) or with an API key (`OCI_CLI_*`), together with `OCI_NAMESPACE` and a region. It needs the new `oci` extra (`cryptography`); installs without it are unchanged, and using an `OciConfig` without it says to install it. Errors keep OCI's JSON `code` and `message` and its `opc-request-id`, and `If-None-Match`/`If-Match` writes are real preconditions that raise `PreconditionFailed`. The ETag on OCI is not an MD5, so downloads are checked against the digest in the key only. `config_from_env` now returns an `S3Config` or an `OciConfig`, and `OciConfig` is exported.

## [0.4.1] - 2026-12-09

### Changed

- Moved the parts of a call that are specific to S3 (building and signing a request, reading an error answer and a listing, and what an ETag means for a download check) behind a `Protocol` interface in the new `s3_client.protocol` module, with `S3Protocol` as its only implementation, so another store can be added without changing the synchronous and asyncio calls. Nothing changes for callers of the public functions. `s3_client.sync.status_error` and `check_download` now take the protocol as their first argument; they are not part of the public API.

## [0.4.0] - 2026-12-09

### Changed

- A failed request now keeps more of the store's answer: `S3RequestError` and the exception the calls raise carry `status`, `code`, `message`, `request_id`, `body` (the first 500 bytes, also logged at DEBUG) and `headers` (`x-amz-request-id`, `x-amz-id-2`, `Date` and `ETag`), and the error text includes the store's `<Message>` when it sent one, such as `PUT b/k returned 500 InternalError: corrupted on transfer`. A caller that catches `ObjectStorageException` or `PreconditionFailed` can read `status` and `code` directly instead of walking `__cause__`.

## [0.3.0] - 2026-12-06

### Changed

- The asyncio calls now need the `async` extra: `s3-client` itself depends only on `urllib3==2.8.0`, and `s3-client[async]` adds `aiohttp==3.14.5`, so a consumer that only makes synchronous calls no longer installs aiohttp. The asyncio calls (`upload_file_async` and the rest, and `S3Response`) are no longer re-exported from `s3_client`: import them from `s3_client.aio`, which raises an `ImportError` that says to install `s3-client[async]` when aiohttp is missing. A consumer that uses them must change its requirement to `s3-client[async]` and its imports to `s3_client.aio`.

## [0.2.1] - 2026-12-06

### Changed

- The synchronous calls honour `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY` again (either case), as the asyncio calls do: they go through the proxy the environment names for the endpoint unless `NO_PROXY` matches its host, and credentials in the proxy URL are sent as basic proxy authentication. This restores what 0.2.0 dropped when requests was replaced.

## [0.2.0] - 2026-12-06

### Changed

- The synchronous calls are now sent with urllib3 instead of requests, and the runtime dependencies are reduced to the two the code imports, `urllib3==2.8.0` and `aiohttp==3.14.5` (`requests` and `yarl` are no longer declared; yarl comes with aiohttp), so a sync-only consumer no longer has to install requests. `s3_request` now returns a urllib3 response (`.status`, `.headers`, `.data`), the synchronous calls no longer read `HTTP_PROXY` or `NO_PROXY`, and a key with a `.` or `..` segment is refused on both transports, since an HTTP client would resolve it into a different key than the one signed.

## [0.1.0] - 2026-12-05

### Changed

- First release: the S3 client discord-bot used, moved out of it into its own library, with the same calls in a synchronous and an asyncio form (upload, download, list, delete), and new ones: HEAD (`head_object`), byte-range reads (`get_bytes`), small objects (`put_bytes`), and conditional writes (`if_match`, `if_none_match`, raising `PreconditionFailed`). Every call takes an explicit `config` as well as reading the environment.

