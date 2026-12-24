'''
Optional OpenTelemetry spans around the public calls. They are made when `opentelemetry-api` is installed
(an application that exports telemetry has it already) and not at all when it is not: nothing here is a
dependency of the library, so a consumer that does not use OpenTelemetry installs and imports nothing
extra, and with the API but no SDK configured the spans are no-ops.

Each call is one CLIENT span named `s3_client.<call>` (`s3_client.get_file`, `s3_client.upload_file_async`,
...) with the `bucket`, and the `bytes` moved or the `objects` listed where the call knows them. Object keys
and prefixes are never recorded: a key can carry names the operator would rather not export. A failed
call ends its span with an error status and the exception recorded, a call that was cancelled with an error
status and the description `cancelled` (it did not finish), and every other call with an OK status, so no span
is left UNSET.
'''
import asyncio
import functools
import inspect
from contextvars import ContextVar

try:
    from opentelemetry import trace
    from opentelemetry.trace import StatusCode
except ImportError:  # no OpenTelemetry in this environment: the calls are left as they are
    trace = None

TRACER = trace.get_tracer('s3_client') if trace else None

# The span of the call in progress, so note() reaches it even when something else (an HTTP client's own
# instrumentation) has started a span below it
_SPAN: ContextVar = ContextVar('s3_client_span', default=None)


def note(**attributes) -> None:
    '''
    Record what the call in progress learned on its span, such as the bytes it moved. Does nothing when
    there is no span.
    '''
    span = _SPAN.get()
    if span is not None:
        span.set_attributes(attributes)


def _bucket(args: tuple, kwargs: dict) -> str:
    return str(args[0] if args else kwargs.get('bucket_name', ''))


def traced(call):
    '''
    Wrap a public call, synchronous or `async def`, in its span. Returns the call itself when
    OpenTelemetry is not installed.
    '''
    if TRACER is None:
        return call
    name = f's3_client.{call.__name__}'

    def start(args, kwargs):
        return TRACER.start_as_current_span(name, kind=trace.SpanKind.CLIENT, attributes={'bucket': _bucket(args, kwargs)})

    if inspect.iscoroutinefunction(call):
        @functools.wraps(call)
        async def wrapper_async(*args, **kwargs):
            with start(args, kwargs) as span:
                token = _SPAN.set(span)
                try:
                    result = await call(*args, **kwargs)
                    span.set_status(StatusCode.OK)
                    return result
                except asyncio.CancelledError:
                    # Not an Exception, so the span would end with no status; the call did not finish
                    span.set_status(StatusCode.ERROR, 'cancelled')
                    raise
                finally:
                    _SPAN.reset(token)
        return wrapper_async

    @functools.wraps(call)
    def wrapper(*args, **kwargs):
        with start(args, kwargs) as span:
            token = _SPAN.set(span)
            try:
                result = call(*args, **kwargs)
                span.set_status(StatusCode.OK)
                return result
            finally:
                _SPAN.reset(token)
    return wrapper
