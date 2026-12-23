import pathlib
import typing

import anyio
import httpx
from mcp import Client
from mcp.server import MCPServer

from openapi_mcp_gateway.auth.upstream.client_credentials import UpstreamClientCredentialsTokenSource
from openapi_mcp_gateway.auth.upstream.resolver import UpstreamTokenSourceAuthResolver
from openapi_mcp_gateway.exposure import ToolGenerator, UpstreamConnection
from openapi_mcp_gateway.gateway import Gateway
from openapi_mcp_gateway.settings import GatewayConfig, ServerConfig
from tests.constants import API_URL, TOKEN_URL
from tests.operation import operation
from tests.serving import serve
from tests.spec import operation_spec, write_spec
from tests.token_endpoint import TokenEndpoint
from tests.tool_result import text_of


class _SlowUpstream:
    """An upstream that answers each request after ``seconds``, recording which requests were cancelled midway."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.started = 0
        self.cancelled = 0
        self.finished = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.started += 1
        try:
            await anyio.sleep(self.seconds)
        except anyio.get_cancelled_exc_class():
            self.cancelled += 1
            raise
        self.finished += 1
        return httpx.Response(200, json={'ok': True})


class _ProgressLog:
    """The progress notifications a client received, in order."""

    def __init__(self) -> None:
        self.updates: list[tuple[float, float | None, str | None]] = []

    async def __call__(self, progress: float, total: float | None, message: str | None) -> None:
        self.updates.append((progress, total, message))

    @property
    def messages(self) -> list[str | None]:
        return [message for _, _, message in self.updates]


def _served(connection: UpstreamConnection) -> MCPServer:
    """A server whose one tool, ``do_thing``, calls ``GET /things`` through ``connection``."""
    mcp = MCPServer('slow')
    ToolGenerator(mcp=mcp, connection=connection).register([operation('do_thing', 'get', '/things')])
    return mcp


class TestHeartbeat:
    """A call still waiting on the upstream tells a client that asked for progress that it is alive."""

    async def test_a_slow_call_reports_while_it_waits(self, mock_upstream):
        mock_upstream(_SlowUpstream(0.35))
        log = _ProgressLog()

        async with Client(_served(UpstreamConnection(base_url=API_URL, progress_interval=0.1))) as client:
            result = await client.call_tool('do_thing', {}, progress_callback=log)

        assert result.is_error is False, text_of(result)
        waiting = [message for message in log.messages if message and message.startswith('Waiting for GET /things')]
        assert len(waiting) >= 2
        values = [progress for progress, _, _ in log.updates]
        assert values == sorted(set(values))
        assert log.updates[-1][1] == log.updates[-1][0]

    async def test_a_fast_call_sends_no_heartbeat(self, upstream_requests):
        log = _ProgressLog()

        async with Client(_served(UpstreamConnection(base_url=API_URL))) as client:
            await client.call_tool('do_thing', {}, progress_callback=log)

        assert log.messages == ['Sending request to GET /things ...', 'Request completed']

    async def test_the_interval_comes_from_the_server_config(self, tmp_path: pathlib.Path, mock_upstream):
        mock_upstream(_SlowUpstream(0.25))
        spec = write_spec(tmp_path, operation_spec(operation_id='doThing', method='get', path='/things'))
        config = GatewayConfig(servers=[ServerConfig(name='slow', spec=str(spec), progress_interval=0.1)])
        log = _ProgressLog()

        async with Client(Gateway.from_config(config).describe_servers()[0].mcp) as client:
            await client.call_tool('do_thing', {}, progress_callback=log)

        assert any(message and message.startswith('Waiting for GET /things') for message in log.messages)


class TestCancellation:
    """A client that gives up on a call stops the upstream request it is waiting on."""

    async def test_a_cancelled_call_aborts_its_upstream_request(self, tmp_path: pathlib.Path, mock_upstream):
        upstream = _SlowUpstream(30)
        mock_upstream(upstream)
        spec = write_spec(tmp_path, operation_spec(operation_id='doThing', method='get', path='/things'))
        gateway = Gateway.from_config(GatewayConfig(servers=[ServerConfig(name='slow', spec=str(spec))]))

        async with serve(gateway.build_app('streamable-http')) as base_url:
            async with Client(f'{base_url}/slow/mcp') as client:
                with anyio.move_on_after(0.3):
                    await client.call_tool('do_thing', {})
            with anyio.fail_after(5):
                while not upstream.cancelled:
                    await anyio.sleep(0.02)

        assert (upstream.started, upstream.cancelled, upstream.finished) == (1, 1, 0)

    async def test_a_cancelled_call_leaves_a_shared_token_fetch_to_the_others(self, mock_upstream):
        """A call that gives up mid-fetch does not fail another call waiting on the same token.

        ``client_credentials`` shares one token across every call, so both wait on one fetch.
        """
        mock_upstream(lambda request: httpx.Response(200, json={'authorization': request.headers['authorization']}))

        async def slow_token(_request: httpx.Request) -> httpx.Response:
            await anyio.sleep(0.2)
            return httpx.Response(200, json={'access_token': 'shared', 'expires_in': 3600})

        endpoint = TokenEndpoint(slow_token)
        source = UpstreamClientCredentialsTokenSource(TOKEN_URL, 'cid', 'secret', transport=endpoint)
        connection = UpstreamConnection(base_url=API_URL, auth_resolver=UpstreamTokenSourceAuthResolver(source))
        results: dict[str, typing.Any] = {}

        async with Client(_served(connection)) as client:

            async def call(name: str) -> None:
                results[name] = await client.call_tool('do_thing', {})

            async def give_up() -> None:
                with anyio.move_on_after(0.1):
                    await call('given up')

            # The call that gives up starts the fetch, and the other one waits on it.
            async with anyio.create_task_group() as group:
                group.start_soon(give_up)
                await anyio.sleep(0.03)
                group.start_soon(call, 'kept')

        assert 'given up' not in results
        assert results['kept'].is_error is False, text_of(results['kept'])
        assert results['kept'].structured_content == {'authorization': 'Bearer shared'}
