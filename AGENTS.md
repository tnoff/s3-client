# AGENTS.md

Guidance for AI coding agents working in this repository. For usage see [README.md](README.md); for setup,
tests and linting see [DEVELOPMENT.md](DEVELOPMENT.md).

## Every change ships a changelog fragment, and a code change bumps `VERSION`

Add `changelog.d/<short-slug>.md` to the PR: one paragraph in the past tense about what changed for someone
using the library. On release the workflow folds the fragments into `CHANGELOG.md` and deletes them, so never
edit `CHANGELOG.md` by hand. Also bump `VERSION` in the same PR when the change touches `s3_client/` or
dependencies: a patch for a `fix:`, a minor for a `feat:`. Merging a bump to `main` is what cuts the release.
Docs, tests and CI-only changes get a fragment and no bump. Renovate branches named `renovate/dev-*` get both
from CI.

## Layout

The package is `s3_client/`. Public names are re-exported from `__init__.py`; the modules are:

| Module | Holds |
|---|---|
| `errors.py` | the exceptions, and `translating`, the context manager that turns a failed request into the right one |
| `config.py` | `S3Config`, `OciConfig` and `config_from_env` (`S3_BACKEND` picks which) |
| `protocol.py` | what differs between stores: building a request, reading an error answer and a listing, what an ETag means. `protocol_for(config)` picks it: `S3Protocol` for an `S3Config`, `OciProtocol` for an `OciConfig` |
| `oci.py` | Oracle's native API: the principal, the HTTP signature, the URL, JSON errors and listing |
| `signing.py` | SigV4, the canonical query, and `prepare_request` (the URL and signed headers of one request) |
| `digest.py` | digests embedded in keys |
| `info.py` | `ObjectInfo`, and the headers for ranges and conditional writes |
| `xmlparse.py` | reading the store's XML (errors, listings) |
| `telemetry.py` | the optional spans (`traced`) and `note`, which adds what a call learned to its span |
| `sync.py` | the calls, sent with urllib3 |
| `aio.py` | the same calls, sent with aiohttp |

## Rules that are easy to break

- **Every call exists in both forms, with the same behaviour.** A change to one goes to the other, and anything
  that is not about the transport (building headers, reading answers, wording errors) lives in a shared module
  so the two cannot drift. `tests/test_calls.py` runs each call both ways against the same server.
- **No pylint suppressions for `duplicate-code`.** If the two forms look alike, move what they share.
- **Signing covers every header you send.** `prepare_request` signs the headers it is given, so `Range`,
  `If-Match`, `Content-MD5` and the rest go through its `headers` argument, never added afterwards.
- **The URL is sent exactly as signed** (`encoded=True` for yarl, an already encoded string for urllib3, which leaves `%XX` alone but resolves `.` and `..` segments, which is why `prepare_request` refuses keys that have them).
  `tests/test_calls.py::test_keys_are_encoded_as_signed` covers spaces, `&`, `+`, `%`, `=` and unicode.
- **Retries re-sign.** Each attempt builds its request afresh so the timestamp is current. A 412 is not retried.
- **Conditional writes are only as atomic as the store.** Behind rclone's `serve s3` `If-None-Match: *` is not
  atomic. Say so wherever it is relied on; do not build a lock on it.
- **boto3 is not a dependency, and must not become one.** That is the point of the library.
- **One runtime dependency, `urllib3` (sync), and three extras, `async` = `aiohttp` (asyncio), `oci` = `cryptography` (RSA signing for Oracle's native API) and `otel` = `opentelemetry-api` (spans), all pinned exactly.** `yarl` comes with aiohttp and is not declared. Pinning them here is deliberate (what the library is tested against is what a consumer gets, and Renovate bumps them behind this repo's CI), and the cost is that a consumer which declares one itself must keep it equal to this pin or have a range that includes it; check that before bumping a pin. The test extras are pinned as usual and include `s3-client[async,oci,otel]`. Do not add `requests`: the sync transport is urllib3 on purpose, so a sync-only consumer is not made to carry it.
- **What differs between stores goes behind `Protocol`, never into the transports.** `sync.py` and `aio.py` ask `protocol_for(config)` to build a request and to read an error or a listing, and know nothing of SigV4 or OCI. A new store is a new `Protocol`, a config type and `protocol_for` branch, not an `if` in the calls. The OCI tests (`tests/test_oci.py`) run every call both ways against a stand-in that verifies the signature, as `tests/test_calls.py` does for S3.
- **`cryptography` is only imported by `oci.py`, and importing it must work without the extra.** `import s3_client` pulls in `oci.py` through `protocol.py`, so a sync-only S3 install has no cryptography; the error comes when an `OciConfig` is used, and says to install `s3-client[oci]`.
- **Nothing outside `aio.py` may import aiohttp (or yarl), and `__init__.py` must not import `aio`.** The asyncio calls are used as `from s3_client.aio import ...`, so a sync-only install works; `tests/test_async_extra.py` proves it in a subprocess with aiohttp blocked. Keep the async names out of `s3_client`'s namespace.
- **Both forms honour `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`.** The asyncio ones through aiohttp's `trust_env`, the synchronous ones through `_proxy_for` (stdlib `getproxies` / `proxy_bypass`, then `urllib3.ProxyManager`). Keep the two in agreement.
- **OpenTelemetry is optional and is not a dependency; the `otel` extra is just `opentelemetry-api`.** `telemetry.py` imports `opentelemetry` inside a `try`, and without it `traced` returns the call unchanged. Every public call in both forms carries `@traced`; what a call learns (`bytes`, `objects`, `found`) goes on its span with `note()`, from the shared helper where the two forms share the code (`found_object`, `listed`) so they cannot drift. Never record an object key or prefix. `tests/test_telemetry.py` covers both forms and the no-OpenTelemetry path; the spans are in `telemetry.yaml`, checked by the otel-contract pytest plugin, so a new call or attribute must be documented there (`pytest --telemetry-update` drafts it).
- `S3Response`, `ObjectInfo`, `S3Config` are the only types callers hold; the rest of `info.py` is internal.

## Observability

`telemetry.yaml` declares the spans the library emits. It has no `service:` because the library has none: its spans
carry the `service_name` of whichever service calls it (hathor-server, hathor-sync and four discord services at the
time of writing), and the span metrics the collector makes from them are `traces_span_metrics_*{span_name=~"s3_client[.].*"}`.

`observability/` is what Flux applies to Grafana (a folder, one **S3 Client** dashboard with a Service selector, and one
alert rule, `s3-client-call-errors`): the Grafana Operator turns it into resources in the `monitoring` namespace. They are
written by hand, since the generator in observability-lint wants one service, and edited like any file. CI runs
`observability-lint check .` against `telemetry.yaml` and a `kubectl kustomize` render when `observability/` or
`telemetry.yaml` changes. It also holds two **library panels** (`s3-client-p95`, `s3-client-errors`, in `library-panels/`): a
system dashboard in tnoff/docker-apps embeds one by uid and sets a `$services` variable to its own services, so each system
shows its slice of this library's data without pasting the query. Keep their uid and `name` stable (the operator takes the name from the model's `name`, not its `title`; a dashboard reference needs it), since dashboards refer to
them; the lint does not read library panels, so run their queries in Mimir after a change. Two choices are deliberate:

- There is no latency alert: call duration follows object size (about 100 ms for a HEAD, seconds for a whole file), so a
  threshold would measure the files. The dashboard shows duration by call to compare a call with its own history.
- There is no spans-absent alert: a library that is not called is not a fault. Each service's own alerts say it stopped.

A new span needs adding to `telemetry.yaml` (`pytest tests/ --telemetry-update`) as usual; the dashboard and the rule match
`s3_client.*` by name, so they pick it up.

## Tests

`tests/helpers.py` has the fakes, `tests/conftest.py` the fixtures. `server` is a real HTTP server on
localhost that re-computes each request's signature and records the ones that do not match
(`server.bad_signatures`), so a test of a new call should assert it is empty. The synchronous calls block, so
a test that runs them against `server` does it through `asyncio.to_thread` (`call()` in `test_calls.py`).
Coverage must stay at 100%.
