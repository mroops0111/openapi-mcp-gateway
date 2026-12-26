import json
import pathlib
import typing

import pytest
from mcp import Client

from openapi_mcp_gateway.gateway import Gateway
from openapi_mcp_gateway.openapi import UnsupportedSpecVersionError
from openapi_mcp_gateway.settings import ExposureConfig, GatewayConfig, ServerConfig
from tests.gateway import server_mcp, tool_names
from tests.spec import combined_spec, operation_spec, write_spec
from tests.tool_result import text_of


# A form body as Stripe declares one: plain fields, and objects and arrays in ``deepObject``.
_CUSTOMER_FORM = {
    'schema': {
        'type': 'object',
        'properties': {
            'email': {'type': 'string'},
            'metadata': {'type': 'object', 'additionalProperties': {'type': 'string'}},
            'expand': {'type': 'array', 'items': {'type': 'string'}},
        },
    },
    'encoding': {
        'metadata': {'style': 'deepObject', 'explode': True},
        'expand': {'style': 'deepObject', 'explode': True},
    },
}


def _spec(tmp_path: pathlib.Path) -> pathlib.Path:
    """A spec with a form body, a JSON Patch body in one parameter, and a multipart upload the gateway cannot send."""
    return write_spec(
        tmp_path,
        combined_spec(
            operation_spec(
                operation_id='createCustomer',
                path='/v1/customers',
                body_content={'application/x-www-form-urlencoded': _CUSTOMER_FORM},
            ),
            operation_spec(
                operation_id='patchCustomer',
                method='patch',
                path='/v1/customers/{id}',
                parameters=[{'name': 'id', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}],
                body_content={
                    'application/json-patch+json': {'schema': {'type': 'array', 'items': {'type': 'object'}}}
                },
                body_required=True,
            ),
            operation_spec(
                operation_id='uploadFile',
                path='/v1/files',
                body_content={'multipart/form-data': {'schema': {'type': 'object'}}},
                body_required=True,
            ),
        ),
    )


def _gateway(spec: pathlib.Path, **server: typing.Any) -> Gateway:
    return Gateway.from_config(GatewayConfig(servers=[ServerConfig(name='bodies', spec=str(spec), **server)]))


class TestRequestBodiesEndToEnd:
    """A body declared in the spec reaches the upstream in its media type, through every exposure."""

    async def test_a_form_body_reaches_the_upstream_encoded(self, tmp_path, upstream_requests):
        async with Client(server_mcp(_gateway(_spec(tmp_path)))) as client:
            result = await client.call_tool(
                'create_customer', {'email': 'a@b.c', 'metadata': {'order': '7'}, 'expand': ['sources']}
            )

        assert result.is_error is False
        request = upstream_requests[-1]
        assert request.headers['content-type'] == 'application/x-www-form-urlencoded'
        assert request.content == b'email=a%40b.c&metadata%5Border%5D=7&expand%5B0%5D=sources'

    async def test_a_body_with_nothing_to_split_is_one_parameter(self, tmp_path, upstream_requests):
        async with Client(server_mcp(_gateway(_spec(tmp_path)))) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            patch = [{'op': 'remove', 'path': '/email'}]
            result = await client.call_tool('patch_customer', {'id': 'c1', 'body': patch})

        assert tools['patch_customer'].input_schema['required'] == ['id', 'body']
        assert result.is_error is False
        assert upstream_requests[-1].headers['content-type'] == 'application/json-patch+json'
        assert json.loads(upstream_requests[-1].content) == patch

    async def test_an_operation_whose_required_body_cannot_be_sent_stays_findable(self, tmp_path):
        assert 'upload_file' in await tool_names(_gateway(_spec(tmp_path)))

    async def test_body_keys_for_a_body_it_cannot_send_are_refused(self, tmp_path, upstream_requests):
        """A ``request`` expression's keys are not sent as JSON in place of the multipart body the spec declares."""
        operations = {'uploadFile': {'tool': {'params_strategy': 'replace', 'request': '{"purpose": "avatar"}'}}}
        async with Client(server_mcp(_gateway(_spec(tmp_path), operations=operations))) as client:
            result = await client.call_tool('upload_file', {})

        assert result.is_error is True
        assert 'multipart/form-data' in text_of(result)
        assert 'purpose' in text_of(result)
        assert upstream_requests == []

    async def test_an_operation_whose_body_cannot_be_sent_is_called_without_one(self, tmp_path, upstream_requests):
        async with Client(server_mcp(_gateway(_spec(tmp_path)))) as client:
            result = await client.call_tool('upload_file', {})

        assert result.is_error is False
        assert upstream_requests[-1].content == b''

    async def test_call_operation_sends_a_form_body(self, tmp_path, upstream_requests):
        gateway = _gateway(_spec(tmp_path), exposure=ExposureConfig(style='dynamic'))
        async with Client(server_mcp(gateway)) as client:
            result = await client.call_tool(
                'call_operation', {'name': 'create_customer', 'arguments': {'email': 'a@b.c'}}
            )

        assert result.is_error is False, text_of(result)
        assert upstream_requests[-1].content == b'email=a%40b.c'

    async def test_a_body_parameter_takes_its_shaping_under_its_name(self, tmp_path, upstream_requests):
        operations = {
            'patchCustomer': {'tool': {'params_strategy': 'merge', 'params': {'body': {'description': 'Ops.'}}}}
        }
        async with Client(server_mcp(_gateway(_spec(tmp_path), operations=operations))) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}

        assert tools['patch_customer'].input_schema['properties']['body']['description'] == 'Ops.'


class TestSwaggerIsRefused:
    def test_a_swagger_spec_stops_startup(self, tmp_path):
        spec = write_spec(tmp_path, {'swagger': '2.0', 'info': {'title': 'Old', 'version': '1'}, 'paths': {}})
        with pytest.raises(UnsupportedSpecVersionError, match='OpenAPI 3 only'):
            _gateway(spec)
