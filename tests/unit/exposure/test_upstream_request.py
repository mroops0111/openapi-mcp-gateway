import json
import re
import typing

import httpx
import pytest

from openapi_mcp_gateway.exposure import UpstreamConnection
from openapi_mcp_gateway.openapi import OperationInfo, ParameterInfo, RequestBodyInfo
from tests.constants import API_URL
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
        """A request expression forwarding ``$`` sends a sanitized argument name as the spec names it."""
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

    async def test_deep_object_goes_in_brackets(self, upstream_requests):
        """Stripe's ``created`` range and ``expand`` list, in the bracket convention Stripe reads."""
        created = query_parameter('created', schema={'type': 'object'}, style='deepObject', explode=True)
        expand = query_parameter('expand', style='deepObject', explode=True)
        query = await self._sent_query(
            upstream_requests,
            shaped_operation([created, expand]),
            {'created': {'gt': 5, 'lte': 9}, 'expand': ['data.customer']},
        )
        assert query == 'created%5Bgt%5D=5&created%5Blte%5D=9&expand%5B0%5D=data.customer'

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

    async def test_request_expression_may_name_a_placeholder_by_its_sanitized_name(self, upstream_requests):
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


# A form body whose ``metadata`` declares ``deepObject``, as Stripe's do.
_FORM_BODY = RequestBodyInfo(media_type='application/x-www-form-urlencoded', encoding='form', layout='per_property')
_SINGLE_PARAMETER_JSON_PATCH = RequestBodyInfo(
    media_type='application/json-patch+json',
    encoding='json',
    layout='single_parameter',
    required=True,
    parameter='body',
)


def _form_operation(**fields) -> OperationInfo:
    return shaped_operation(
        [
            ParameterInfo(name='email', location='body', schema={'type': 'string'}),
            ParameterInfo(
                name='metadata',
                location='body',
                schema={'type': 'object'},
                declared_style='deepObject',
                declared_explode=True,
            ),
        ],
        method='post',
        request_body=_FORM_BODY,
        **fields,
    )


def _patch_operation(**fields) -> OperationInfo:
    return shaped_operation(
        [
            ParameterInfo(name='id', location='path', required=True, schema={'type': 'string'}),
            ParameterInfo(name='body', location='body', required=True, schema={'type': 'array', 'items': {}}),
        ],
        method='patch',
        path='/things/{id}',
        request_body=_SINGLE_PARAMETER_JSON_PATCH,
        **fields,
    )


class TestRequestBodies:
    """The body goes out in the media type its operation chose, laid out by its parameters."""

    async def test_form_fields_are_sent_url_encoded(self, upstream_requests):
        result = await register_tool(_form_operation()).call({'email': 'a@b.c', 'metadata': {'order': 7}})
        assert result.is_error is False
        request = upstream_requests[-1]
        assert request.headers['content-type'] == 'application/x-www-form-urlencoded'
        assert request.content == b'email=a%40b.c&metadata%5Border%5D=7'

    async def test_a_request_expression_fills_form_fields(self, upstream_requests):
        operation = _form_operation(
            params={'who': {'type': 'string'}}, params_strategy='replace', request='{"email": who, "note": "hi"}'
        )
        await register_tool(operation).call({'who': 'a@b.c'})
        assert upstream_requests[-1].content == b'email=a%40b.c&note=hi'

    async def test_a_single_parameter_body_is_sent_as_its_value(self, upstream_requests):
        patch = [{'op': 'replace', 'path': '/name', 'value': 'x'}]
        result = await register_tool(_patch_operation()).call({'id': '7', 'body': patch})
        assert result.is_error is False
        request = upstream_requests[-1]
        assert request.url.path == '/things/7'
        assert request.headers['content-type'] == 'application/json-patch+json'
        assert json.loads(request.content) == patch

    async def test_a_request_expression_fills_the_body_parameter_by_its_name(self, upstream_requests):
        operation = _patch_operation(
            params={'id': {'type': 'string'}, 'name': {'type': 'string'}},
            params_strategy='replace',
            request='{"id": id, "body": [{"op": "replace", "path": "/name", "value": name}]}',
        )
        await register_tool(operation).call({'id': '7', 'name': 'x'})
        assert json.loads(upstream_requests[-1].content) == [{'op': 'replace', 'path': '/name', 'value': 'x'}]

    async def test_other_keys_beside_a_body_parameter_make_an_object(self, upstream_requests):
        """An expression written before one parameter could hold a body, for a ``oneOf`` body, still sends its keys."""
        operation = shaped_operation(
            [ParameterInfo(name='body', location='body', schema={'oneOf': [{'type': 'object'}, {'type': 'array'}]})],
            method='post',
            params={'name': {'type': 'string'}},
            params_strategy='replace',
            request='{"name": name, "email": "e@x"}',
            request_body=RequestBodyInfo(
                media_type='application/json', encoding='json', layout='single_parameter', parameter='body'
            ),
        )
        result = await register_tool(operation).call({'name': 'n'})
        assert result.is_error is False
        assert json.loads(upstream_requests[-1].content) == {'name': 'n', 'email': 'e@x'}

    async def test_the_body_parameter_beside_other_keys_is_refused(self, upstream_requests):
        operation = _patch_operation(request='{"id": id, "body": body, "stray": 1}')
        result = await register_tool(operation).call({'id': '7', 'body': []})
        assert result.is_error is True
        assert 'stray' in text_of(result)
        assert upstream_requests == []

    async def test_a_value_the_media_type_cannot_carry_is_refused(self, upstream_requests):
        operation = shaped_operation(
            [ParameterInfo(name='body', location='body', schema={'type': 'object'})],
            method='post',
            request='{"body": ["not", "an", "object"]}',
            request_body=RequestBodyInfo(
                media_type='application/x-www-form-urlencoded',
                encoding='form',
                layout='single_parameter',
                parameter='body',
            ),
        )
        result = await register_tool(operation).call({})
        assert result.is_error is True
        assert 'object of fields' in text_of(result)
        assert upstream_requests == []

    async def test_a_header_argument_cannot_change_the_body_media_type(self, upstream_requests):
        operation = shaped_operation(
            [
                ParameterInfo(name='Content-Type', location='header', schema={'type': 'string'}),
                ParameterInfo(name='email', location='body', schema={'type': 'string'}),
            ],
            method='post',
            request_body=_FORM_BODY,
        )
        await register_tool(operation).call({'Content_Type': 'application/json', 'email': 'a'})
        assert upstream_requests[-1].headers.get_list('content-type') == ['application/x-www-form-urlencoded']

    async def test_a_content_type_the_config_sets_wins_over_the_spec(self, mock_upstream):
        """A server's ``headers`` can correct a spec that declares the wrong media type, as before."""
        sent: list = []
        mock_upstream(lambda request: sent.append(request) or httpx.Response(200, json={}))
        operation = _form_operation()
        connection = UpstreamConnection(base_url=API_URL, headers={'content-type': 'application/vnd.api+json'})
        await register_tool(operation, connection=connection).call({'email': 'a'})
        assert sent[-1].headers.get_list('content-type') == ['application/vnd.api+json']

    async def test_no_body_is_sent_without_body_arguments(self, upstream_requests):
        await register_tool(_form_operation()).call({})
        request = upstream_requests[-1]
        assert request.content == b''
        assert 'content-type' not in request.headers

    async def test_a_get_sends_leftover_expression_keys_in_the_query(self, upstream_requests):
        operation = shaped_operation([], request='{"page": 2}')
        await register_tool(operation).call({})
        assert upstream_requests[-1].url.query == b'page=2'
