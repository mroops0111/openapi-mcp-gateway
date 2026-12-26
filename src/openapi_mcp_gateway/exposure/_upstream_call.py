import dataclasses
import typing
import urllib.parse

import httpx
from mcp.server.mcpserver import Context
from mcp.types import CallToolResult, InputRequiredResult

from ..auth.upstream.credentials import UpstreamCredentialPlan
from ..auth.upstream.reauthorization import UpstreamNoReauthorizer, UpstreamReauthorizer
from ..auth.upstream.resolver import (
    UPSTREAM_CREDENTIAL_UNAVAILABLE,
    UpstreamAuthResolver,
    UpstreamNoCredentialAuthResolver,
)
from ..openapi import OperationInfo
from ._progress import CallProgress
from ._shaping import RequestShaper, ResponseShaper
from ._tool_result import build_http_error_result, build_network_error_result
from ._upstream_http import UpstreamSharedHttpClient
from ._upstream_request import UpstreamRequest, UpstreamRequestBuilder
from .reauthorization import NO_SIGN_IN_POLICY, UpstreamSignInPolicy, send_with_renewal


# W3C trace-context keys the 2026-07-28 spec carries in a request's ``_meta`` (spec minor #2).
# The gateway sits on the hop between the MCP client and the upstream API,
# so forwarding these verbatim stitches that hop into one distributed trace.
_TRACE_CONTEXT_META_KEYS = ('traceparent', 'tracestate', 'baggage')

# How long an upstream call runs before its first heartbeat, in seconds, so a fast call stays quiet.
# A shorter ``progress_interval`` brings the first one forward.
_FIRST_HEARTBEAT_DELAY = 2.0


@dataclasses.dataclass(frozen=True)
class UpstreamConnection:
    """How one server reaches its upstream API, shared by every exposure strategy.

    It holds where the API is, how each call authenticates, the static headers every call sends,
    and the one HTTP client every call goes through.
    ``auth_resolver`` supplies the flow's credential on every call to an operation that needs it,
    and ``credential_plan`` the static credentials each operation settled on at startup, which win a collision.
    ``reauthorizer`` cures an upstream refusal of the caller's own upstream token, where the flow holds one.
    ``progress_interval`` is how often, in seconds, a call still waiting on the upstream tells the client so.
    The static headers and the plan may hold secrets, so the ``repr`` leaves them out.
    """

    base_url: str
    auth_resolver: UpstreamAuthResolver = dataclasses.field(default_factory=UpstreamNoCredentialAuthResolver)
    credential_plan: UpstreamCredentialPlan = dataclasses.field(default_factory=UpstreamCredentialPlan, repr=False)
    reauthorizer: UpstreamReauthorizer = dataclasses.field(default_factory=UpstreamNoReauthorizer)
    timeout: float = 90
    progress_interval: float = 10
    transport: httpx.AsyncBaseTransport | None = None
    # Static per-server headers, sent on every call beneath the auth and per-call headers.
    headers: dict[str, str] = dataclasses.field(default_factory=dict, repr=False)
    # The one HTTP client every call to this server goes through, built from the fields above.
    client: UpstreamSharedHttpClient = dataclasses.field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'client', UpstreamSharedHttpClient(self.base_url, self.timeout, self.transport))


class UpstreamOperationCall:
    """The upstream call behind one operation, shared by every exposure mode.

    Everything that depends only on the operation is prepared once, here,
    so a syntax error in a ``request`` or ``response`` JSONata expression surfaces at startup.
    Each call then runs its steps in order.

    1. **Shape the Request**: :class:`RequestShaper` checks the arguments against ``input_schema``,
       the schema a tool advertises, and turns them into upstream arguments.
    2. **Build the Request**: :class:`UpstreamRequestBuilder` lays them out as the spec declares.
    3. **Send**: an upstream that says the user's token expired gets the token renewed and the request sent once more.
       A call that waits on the upstream reports a heartbeat every ``progress_interval`` seconds.
       ``sign_in_policy`` decides whether a refusal a renewal cannot cure asks the client
       to send the user to sign in again, and it never does by default.
    4. **Shape the Response**: :class:`ResponseShaper` turns a successful body into the tool result.

    A call takes the sanitized parameter names as keyword arguments,
    plus ``ctx`` for the MCPServer-injected :class:`Context`.
    Shaping follows ``operation``, and the request follows ``spec_operation``, the operation before shaping,
    which defaults to ``operation``.
    """

    def __init__(
        self,
        operation: OperationInfo,
        connection: UpstreamConnection,
        *,
        input_schema: dict[str, typing.Any] | None = None,
        sign_in_policy: UpstreamSignInPolicy = NO_SIGN_IN_POLICY,
        spec_operation: OperationInfo | None = None,
    ) -> None:
        self._connection = connection
        plan = connection.credential_plan
        self._credentials = plan.credentials_for(operation.operation_id)
        # An operation its static credentials serve alone carries no token, so none is fetched, renewed or asked for.
        if plan.carries_flow_credential(operation.operation_id):
            self._auth_resolver, self._reauthorizer = connection.auth_resolver, connection.reauthorizer
            self._sign_in_policy = sign_in_policy
        else:
            self._auth_resolver, self._reauthorizer = UpstreamNoCredentialAuthResolver(), UpstreamNoReauthorizer()
            self._sign_in_policy = NO_SIGN_IN_POLICY
        self._method = operation.method
        self._path = operation.path
        self._request_shaper = RequestShaper(operation, input_schema)
        self._request_builder = UpstreamRequestBuilder(spec_operation or operation)
        self._response_shaper = ResponseShaper(operation)

    async def __call__(self, **kwargs: typing.Any) -> CallToolResult | InputRequiredResult:
        context: Context = kwargs.pop('ctx')
        upstream_arguments = self._request_shaper.shape_request(kwargs)
        if isinstance(upstream_arguments, CallToolResult):
            return upstream_arguments
        request = self._request_builder.build_request(upstream_arguments)
        if isinstance(request, CallToolResult):
            return request

        progress = CallProgress(context)
        unsent = await self._sign_in_policy.await_answer(context, self._reauthorizer, progress)
        if unsent is not None:
            return unsent
        operation = f'{self._method.upper()} {self._path}'
        await progress.report(f'Sending request to {operation} ...')
        interval = self._connection.progress_interval
        heartbeat = progress.heartbeat(
            lambda elapsed: f'Waiting for {operation} ... ({elapsed:.0f} s)',
            interval=interval,
            delay=min(_FIRST_HEARTBEAT_DELAY, interval),
        )

        try:
            async with heartbeat:
                body = await send_with_renewal(lambda: self._send(context, request), self._reauthorizer)
        except httpx.HTTPStatusError as exception:
            await progress.finish('Request completed (upstream error)')
            offered = await self._sign_in_policy.ask(context, self._reauthorizer, exception.response)
            if offered is not None:
                return offered
            return build_http_error_result(exception, self._credentials.query)
        except httpx.RequestError as exception:
            await progress.finish('Request failed (network error)')
            return build_network_error_result(exception, self._credentials.query)

        await progress.finish('Request completed')
        return self._response_shaper.shape_response(body, f'{self._connection.base_url.rstrip("/")}{request.path}')

    async def _send(self, context: Context, request: UpstreamRequest) -> typing.Any:
        connection = self._connection
        # Resolved on each attempt, so a retry carries the token a renewal put in place.
        try:
            auth_headers = await self._auth_resolver.resolve(context)
        except httpx.HTTPError as exception:
            # Failing to obtain a credential is the gateway's failure, so it is not reported as the API's.
            raise RuntimeError(UPSTREAM_CREDENTIAL_UNAVAILABLE) from exception
        credentials = self._credentials
        # Header names ignore case, so a later source replaces an earlier one's header however either spells it.
        # A credential comes last, so an argument the model fills in never replaces it.
        # The body's media type goes after the header arguments, so an argument cannot send it as another type.
        # A ``Content-Type`` the server's config sets wins over the spec's, since it corrects a spec that declares it wrongly.
        body_headers = {}
        if request.body is not None:
            configured = next(
                (value for name, value in connection.headers.items() if name.lower() == 'content-type'), None
            )
            body_headers = {'Content-Type': configured or request.body.media_type}
        headers = _merge_headers(
            connection.headers,
            _trace_context_headers(context),
            request.headers,
            body_headers,
            auth_headers,
            credentials.headers,
        )
        cookie_header_name = next((name for name in headers if name.lower() == 'cookie'), 'Cookie')
        cookie = credentials.merged_cookie_header(headers.pop(cookie_header_name, None))
        if cookie:
            headers[cookie_header_name] = cookie
        # The client is shared by every call to this server, so every header, auth included, rides on the request.
        return await connection.client.get().request(
            self._method,
            request.path,
            query_string=_with_query_credentials(request.query_string, credentials.query),
            body=request.body,
            headers=headers,
            redacted_query=credentials.query.keys(),
        )


def _trace_context_headers(context: Context) -> dict[str, str]:
    """Return the W3C trace-context headers to forward upstream, read from the request ``_meta``.

    Returns an empty dict when there is no request context or no trace keys are present,
    so a call that arrives without trace context forwards nothing.
    """
    try:
        meta = context.request_context.meta
    except (AttributeError, ValueError):
        return {}
    if not meta:
        return {}
    return {key: str(value) for key in _TRACE_CONTEXT_META_KEYS if (value := meta.get(key)) is not None}


def _merge_headers(*sources: typing.Mapping[str, str]) -> dict[str, str]:
    """The headers of ``sources``, where a later source's header replaces an earlier one of the same name in any case."""
    merged: dict[str, str] = {}
    for source in sources:
        for name, value in source.items():
            for existing in [existing for existing in merged if existing.lower() == name.lower()]:
                del merged[existing]
            merged[name] = value
    return merged


def _with_query_credentials(query_string: str, credentials: typing.Mapping[str, str]) -> str:
    """``query_string`` with each credential appended, dropping any parameter of the same name it already sends."""
    if not credentials:
        return query_string
    kept = [
        pair
        for pair in query_string.split('&')
        if pair and urllib.parse.unquote_plus(pair.partition('=')[0]) not in credentials
    ]
    return '&'.join([*kept, urllib.parse.urlencode(credentials)])
