import json

import pytest

from openapi_mcp_gateway.exposure import (
    BODY_ENCODERS,
    BodyEncodingError,
    EncodedBody,
    FormBodyEncoder,
    JsonBodyEncoder,
    PropertiesBodyLayout,
    RequestBodyPlan,
    WholeBodyLayout,
)
from openapi_mcp_gateway.openapi import _BODY_MEDIA_FAMILIES, OperationInfo, ParameterInfo, RequestBodyInfo


def _field(name: str, style: str | None = None, explode: bool | None = None) -> ParameterInfo:
    return ParameterInfo(name=name, location='body', declared_style=style, declared_explode=explode)


class TestJsonBodyEncoder:
    """JSON, sent under the media type the spec declares."""

    def test_bytes_match_what_httpx_sent_for_json(self):
        """The bytes are the ones ``httpx``'s ``json=`` sent before, so no upstream sees a change."""
        value = {'name': '貓', 'tags': ['a', 'b'], 'nested': {'n': 1.5, 'ok': True, 'none': None}}
        body = JsonBodyEncoder('application/json', {}).encode(value)
        assert body.content == json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()

    def test_a_json_suffix_keeps_its_name(self):
        body = JsonBodyEncoder('application/vnd.api+json', {}).encode({'data': {}})
        assert body.media_type == 'application/vnd.api+json'

    def test_any_value_is_a_body(self):
        assert JsonBodyEncoder('application/json', {}).encode([{'op': 'remove'}]).content == b'[{"op":"remove"}]'

    def test_a_value_json_cannot_hold_is_refused(self):
        with pytest.raises(BodyEncodingError, match='cannot be sent as JSON'):
            JsonBodyEncoder('application/json', {}).encode({'n': float('nan')})


class TestFormBodyEncoder:
    """``application/x-www-form-urlencoded``, each field in its declared style or the media type's defaults."""

    @staticmethod
    def _encoded(value, *fields: ParameterInfo) -> str:
        encoder = FormBodyEncoder('application/x-www-form-urlencoded', {field.name: field for field in fields})
        return encoder.encode(value).content.decode()

    def test_undeclared_fields_take_the_defaults(self):
        """An array repeats its name, an object goes as JSON, a boolean as JSON's, and ``None`` sends nothing."""
        value = {'email': 'a b@c.d', 'tags': ['x', 'y'], 'meta': {'k': 1}, 'active': True, 'gone': None}
        assert self._encoded(value) == ('email=a%20b%40c.d&tags=x&tags=y&meta=%7B%22k%22%3A1%7D&active=true')

    def test_deep_object_fields_go_in_brackets(self):
        value = {'metadata': {'order': '7'}, 'expand': ['customer']}
        encoded = self._encoded(value, _field('metadata', 'deepObject', True), _field('expand', 'deepObject', True))
        assert encoded == 'metadata%5Border%5D=7&expand%5B0%5D=customer'

    def test_form_fields_follow_explode(self):
        assert self._encoded({'ids': [1, 2]}, _field('ids', 'form', False)) == 'ids=1,2'

    def test_the_media_type_is_the_declared_one(self):
        encoder = FormBodyEncoder('application/x-www-form-urlencoded; charset=utf-8', {})
        assert encoder.encode({}).media_type == 'application/x-www-form-urlencoded; charset=utf-8'

    @pytest.mark.parametrize('value', [['a'], 'text', 3])
    def test_a_value_that_is_not_an_object_is_refused(self, value):
        with pytest.raises(BodyEncodingError, match='object of fields'):
            FormBodyEncoder('application/x-www-form-urlencoded', {}).encode(value)


class TestLayouts:
    """How the tool's ``body`` parameters carry the body."""

    def test_properties_make_an_object_and_claim_every_key(self):
        layout = PropertiesBodyLayout()
        assert layout.value({'a': 1}) == {'a': 1}
        assert layout.value({}) is None
        assert layout.locate('anything') == 'anything'

    def test_whole_takes_its_parameter_by_either_name(self):
        layout = WholeBodyLayout('request-body')
        assert layout.value({'request-body': [1]}) == [1]
        assert layout.value({}) is None
        assert layout.locate('request_body') == 'request-body'
        assert layout.locate('request-body') == 'request-body'
        assert layout.locate('title') is None


class TestRequestBodyPlan:
    """The plan an operation's ``request_body`` chooses."""

    def test_an_operation_without_a_body_sends_a_json_object_of_expression_keys(self):
        plan = RequestBodyPlan.for_operation(OperationInfo(operation_id='x', method='post', path='/x'))
        assert plan.encode({'a': 1}) == EncodedBody(b'{"a":1}', 'application/json')
        assert plan.encode({}) is None

    def test_a_whole_body_sends_its_parameter_alone(self):
        operation = OperationInfo(
            operation_id='x',
            method='patch',
            path='/x',
            parameters=[ParameterInfo(name='body', location='body')],
            request_body=RequestBodyInfo(
                media_type='application/json-patch+json', encoding='json', layout='whole', parameter='body'
            ),
        )
        plan = RequestBodyPlan.for_operation(operation)
        assert plan.encode({'body': []}) == EncodedBody(b'[]', 'application/json-patch+json')

    def test_a_form_body_reads_its_fields_styles(self):
        operation = OperationInfo(
            operation_id='x',
            method='post',
            path='/x',
            parameters=[_field('metadata', 'deepObject', True)],
            request_body=RequestBodyInfo(
                media_type='application/x-www-form-urlencoded', encoding='form', layout='properties'
            ),
        )
        body = RequestBodyPlan.for_operation(operation).encode({'metadata': {'k': 'v'}})
        assert body == EncodedBody(b'metadata%5Bk%5D=v', 'application/x-www-form-urlencoded')

    def test_every_family_the_parser_chooses_has_an_encoder(self):
        """A media type added to the parser without its encoder would fail every call, so it fails here first."""
        assert {family.encoding for family in _BODY_MEDIA_FAMILIES} <= set(BODY_ENCODERS)
