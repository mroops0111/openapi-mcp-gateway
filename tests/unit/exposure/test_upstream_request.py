import json
import re
import typing

import pytest

from openapi_mcp_gateway.openapi import OperationInfo, ParameterInfo
from tests.operation import query_parameter, register_tool, shaped_operation
from tests.tool_result import text_of


class TestQuerySerialization:
    """The query string follows each spec query parameter's ``explode``, whichever way the request is built."""

    @staticmethod
    async def _sent_query(upstream_requests, operation: OperationInfo, arguments: dict) -> str:
        """Call ``operation`` as a registered tool with ``arguments`` and return the query string it sent."""
        result = await register_tool(operation).call(arguments)
        assert result.is_error is False
        return upstream_requests[-1].url.query.decode()

    @pytest.mark.parametrize(
        ('explode', 'expected'),
        [(False, 'opt_fields=name,due_on'), (True, 'opt_fields=name&opt_fields=due_on')],
    )
    async def test_arguments_follow_explode(self, upstream_requests, explode, expected):
        """An argument passed through is sent in the shape its parameter's ``explode`` declares."""
        operation = shaped_operation([query_parameter(explode=explode)])
        assert await self._sent_query(upstream_requests, operation, {'opt_fields': ['name', 'due_on']}) == expected

    async def test_replaced_surface_still_follows_the_spec_parameter(self, upstream_requests):
        """Under ``replace``, a request key naming a spec query parameter is sent as that parameter declares."""
        operation = shaped_operation(
            [query_parameter(explode=False)],
            params={'fields': {'type': 'array', 'items': {'type': 'string'}}},
            params_strategy='replace',
            request='{"opt_fields": fields}',
        )
        assert await self._sent_query(upstream_requests, operation, {'fields': ['name', 'gid']}) == (
            'opt_fields=name,gid'
        )

    async def test_forwarded_arguments_go_out_under_their_spec_name(self, upstream_requests):
        """A request expression forwarding ``$`` sends a sanitised argument name as the spec names it."""
        operation = shaped_operation([query_parameter('fields[account]', explode=False)], request='$')
        query = await self._sent_query(upstream_requests, operation, {'fields_account_': ['a', 'b']})
        assert query == 'fields%5Baccount%5D=a,b'

    async def test_query_parameter_of_a_body_method_stays_in_the_query(self, upstream_requests):
        """On a POST, a request key naming a query parameter goes to the query string, and the rest to the body."""
        operation = shaped_operation(
            [query_parameter(explode=False), ParameterInfo(name='name', location='body', schema={'type': 'string'})],
            method='post',
            request='$',
        )
        query = await self._sent_query(upstream_requests, operation, {'opt_fields': ['a', 'b'], 'name': 'n'})
        assert query == 'opt_fields=a,b'
        assert json.loads(upstream_requests[-1].content) == {'name': 'n'}

    async def test_undeclared_object_keeps_its_key(self, upstream_requests):
        """An object under a request key no parameter declares is sent whole as JSON under that key."""
        operation = shaped_operation(
            [query_parameter('q', schema={'type': 'string'})], request='{"q": q, "created": {"gt": 5}}'
        )
        assert await self._sent_query(upstream_requests, operation, {'q': 'x'}) == 'q=x&created=%7B%22gt%22%3A5%7D'

    async def test_object_property_cannot_override_another_parameter(self, upstream_requests):
        """An exploded object property naming another query parameter, hidden or not, is refused before any call."""
        filter_parameter = query_parameter('filter', schema={'type': 'object'})
        format_parameter = query_parameter('format', schema={'type': 'string', 'default': 'json'})
        operation = shaped_operation(
            [filter_parameter, format_parameter], params={'format': {'hidden': True, 'default': 'json'}}
        )
        result = await register_tool(operation).call({'filter': {'format': 'xml', 'color': 'red'}})
        assert result.is_error is True
        assert 'filter.format' in text_of(result)
        assert upstream_requests == []


class TestPathAndHeaderSerialization:
    """Path and header values follow the ``simple`` style, the default of both locations (OpenAPI 3.1.1 §4.8.12.4)."""

    @staticmethod
    def _parameter(
        location: typing.Literal['path', 'header'], schema: dict, explode: bool | None = None
    ) -> ParameterInfo:
        return ParameterInfo(name='ids', location=location, required=True, schema=schema, declared_explode=explode)

    @staticmethod
    async def _sent(upstream_requests, operation: OperationInfo, arguments: dict):
        """Call ``operation`` as a registered tool with ``arguments`` and return the request it sent."""
        result = await register_tool(operation).call(arguments)
        assert result.is_error is False
        return upstream_requests[-1]

    @pytest.mark.parametrize(
        ('schema', 'value', 'explode', 'expected'),
        [
            ({'type': 'array', 'items': {'type': 'string'}}, ['1', '2'], None, '1,2'),
            ({'type': 'boolean'}, True, None, 'true'),
            ({'type': 'object'}, {'role': 'admin', 'level': 5}, None, 'role,admin,level,5'),
            ({'type': 'object'}, {'role': 'admin', 'level': 5}, True, 'role=admin,level=5'),
        ],
    )
    async def test_path_value(self, upstream_requests, schema, value, explode, expected):
        """An array joins its items with commas, an object its names and values, and a boolean is lowercase."""
        operation = shaped_operation([self._parameter('path', schema, explode)], path='/things/{ids}')
        request = await self._sent(upstream_requests, operation, {'ids': value})
        assert request.url.path == f'/things/{expected}'

    @pytest.mark.parametrize(
        ('schema', 'value', 'explode', 'expected'),
        [
            ({'type': 'array', 'items': {'type': 'string'}}, ['1', '2'], None, '1,2'),
            ({'type': 'boolean'}, False, None, 'false'),
            ({'type': 'object'}, {'role': 'admin', 'level': 5}, True, 'role=admin,level=5'),
        ],
    )
    async def test_header_value(self, upstream_requests, schema, value, explode, expected):
        """A header value takes the same ``simple`` text as a path value."""
        operation = shaped_operation([self._parameter('header', schema, explode)])
        request = await self._sent(upstream_requests, operation, {'ids': value})
        assert request.headers['ids'] == expected

    async def test_path_value_keeps_its_slashes(self, upstream_requests):
        """A lone path value keeps its slashes, so one such as GitHub's file ``path`` reaches the file."""
        operation = shaped_operation([self._parameter('path', {'type': 'string'})], path='/repos/o/r/contents/{ids}')
        request = await self._sent(upstream_requests, operation, {'ids': 'docs/index.md'})
        assert request.url.path == '/repos/o/r/contents/docs/index.md'

    async def test_request_expression_result_follows_the_style(self, upstream_requests):
        """A ``request`` expression's array for a path placeholder is sent in the ``simple`` style too."""
        operation = shaped_operation(
            [self._parameter('path', {'type': 'array', 'items': {'type': 'string'}})],
            path='/things/{ids}',
            params={'first': {'type': 'string'}, 'second': {'type': 'string'}},
            params_strategy='replace',
            request='{"ids": [first, second]}',
        )
        request = await self._sent(upstream_requests, operation, {'first': '1', 'second': '2'})
        assert request.url.path == '/things/1,2'

    @pytest.mark.parametrize(
        ('value', 'expected'),
        [
            (['a,b', 'c'], '/things/a%2Cb,c'),
            (['x/y', 'z'], '/things/x%2Fy,z'),
            ({'q': 'a=b'}, '/things/q,a%3Db'),
        ],
    )
    async def test_delimiter_inside_an_item_stays_apart(self, upstream_requests, value, expected):
        """Each item and name is percent-encoded, so a comma, slash or ``=`` in it is not a delimiter."""
        operation = shaped_operation([self._parameter('path', {'type': ['array', 'object']})], path='/things/{ids}')
        request = await self._sent(upstream_requests, operation, {'ids': value})
        assert request.url.raw_path.decode() == expected

    async def test_empty_path_value_is_refused(self, upstream_requests):
        """An empty array for a path parameter is refused before any call, since it would drop the path segment."""
        operation = shaped_operation(
            [self._parameter('path', {'type': 'array', 'items': {'type': 'string'}})],
            method='delete',
            path='/things/{ids}',
        )
        result = await register_tool(operation).call({'ids': []})
        assert result.is_error is True
        assert 'ids' in text_of(result)
        assert upstream_requests == []

    async def test_empty_header_value_leaves_the_header_out(self, upstream_requests):
        """An empty array for a header sends no header, as one for a query parameter sends no pair."""
        operation = shaped_operation([self._parameter('header', {'type': 'array', 'items': {'type': 'string'}})])
        request = await self._sent(upstream_requests, operation, {'ids': []})
        assert 'ids' not in request.headers

    async def test_path_and_header_of_one_name_keep_their_own_explode(self, upstream_requests):
        """A path and a header parameter sharing a name each follow their own ``explode``."""
        path_parameter = ParameterInfo(name='filter', location='path', required=True, schema={'type': 'object'})
        header_parameter = ParameterInfo(
            name='filter', location='header', schema={'type': 'object'}, declared_explode=True
        )
        operation = shaped_operation(
            [path_parameter, header_parameter],
            path='/users/{filter}',
            params={'role': {'type': 'string'}},
            params_strategy='replace',
            request='{"filter": {"role": role}}',
        )
        request = await self._sent(upstream_requests, operation, {'role': 'admin'})
        assert request.url.path == '/users/role,admin'


class TestArgumentsTheRequestCannotCarry:
    """Arguments that would change which request goes out are encoded or refused, never sent as they are."""

    @staticmethod
    async def _sent(upstream_requests, operation: OperationInfo, arguments: dict):
        """Call ``operation`` as a registered tool with ``arguments`` and return the request it sent."""
        result = await register_tool(operation).call(arguments)
        assert result.is_error is False, text_of(result)
        return upstream_requests[-1]

    @staticmethod
    async def _refused(upstream_requests, operation: OperationInfo, arguments: dict) -> str:
        """Call ``operation`` with ``arguments``, check nothing was sent, and return the error text."""
        result = await register_tool(operation).call(arguments)
        assert result.is_error is True
        assert upstream_requests == []
        return text_of(result)

    @staticmethod
    def _path_operation(path: str = '/repos/o/r/contents/{path}', **fields) -> OperationInfo:
        parameters = [
            ParameterInfo(name=name, location='path', required=True, schema={'type': ['string', 'array']})
            for name in dict.fromkeys(re.findall(r'\{([^{}]+)\}', path))
        ]
        return shaped_operation(parameters, path=path, **fields)

    @pytest.mark.parametrize('value', ['../../../user/emails', '..', 'docs/./index.md', '.', ['..']])
    async def test_path_value_with_a_dot_segment_is_refused(self, upstream_requests, value):
        """A ``.`` or ``..`` segment would move the request to another endpoint, so the call is refused."""
        text = await self._refused(upstream_requests, self._path_operation(), {'path': value})
        assert '. or .. segment' in text

    async def test_path_value_cannot_end_the_path(self, upstream_requests):
        """A ``?``, ``#`` or ``%`` in a path value is encoded, so it cannot start a query or a fragment."""
        request = await self._sent(upstream_requests, self._path_operation(), {'path': 'a?b=1#c%d'})
        assert request.url.raw_path.decode() == '/repos/o/r/contents/a%3Fb=1%23c%25d'

    async def test_value_holding_another_placeholder_stays_as_it_is(self, upstream_requests):
        """Placeholders are filled in one pass, so a value spelling another placeholder is not filled in turn."""
        operation = self._path_operation('/things/{first}/parts/{second}')
        request = await self._sent(upstream_requests, operation, {'first': '{second}', 'second': '7'})
        assert request.url.raw_path.decode() == '/things/%7Bsecond%7D/parts/7'

    async def test_placeholder_a_request_expression_leaves_out_is_refused(self, upstream_requests):
        """A placeholder the ``request`` expression gives no value would be sent as a literal ``{name}``."""
        operation = self._path_operation(
            '/things/{id}', params={'q': {'type': 'string'}}, params_strategy='replace', request='{"q": q}'
        )
        text = await self._refused(upstream_requests, operation, {'q': 'x'})
        assert text == 'These path parameters have no value: id'

    async def test_request_expression_may_name_a_placeholder_by_its_sanitised_name(self, upstream_requests):
        """A ``request`` expression may name ``{thing-id}`` as ``thing_id``, as it may a header or query parameter."""
        operation = self._path_operation(
            '/things/{thing-id}',
            params={'id': {'type': 'string'}},
            params_strategy='replace',
            request='{"thing_id": id}',
        )
        request = await self._sent(upstream_requests, operation, {'id': '7'})
        assert request.url.path == '/things/7'

    async def test_null_default_sends_nothing(self, upstream_requests):
        """A ``null`` default leaves its query parameter and header out, rather than sending the text ``None``."""
        parameters = [
            query_parameter('limit', schema={'type': ['integer', 'null']}),
            ParameterInfo(name='X-Trace', location='header', schema={'type': ['string', 'null']}),
        ]
        operation = shaped_operation(parameters, params={'limit': {'default': None}, 'X-Trace': {'default': None}})
        request = await self._sent(upstream_requests, operation, {})
        assert request.url.query == b''
        assert 'X-Trace' not in request.headers
