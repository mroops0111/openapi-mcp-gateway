import json
import typing

import pytest

from openapi_mcp_gateway.exposure import (
    REQUEST_BODY_ENCODERS,
    REQUEST_BODY_LAYOUTS,
    SERIALIZERS_BY_STYLE,
    FormRequestBodyEncoder,
    JsonRequestBodyEncoder,
    PerPropertyRequestBodyLayout,
    RequestBodyError,
    RequestBodyPlan,
    SingleParameterRequestBodyLayout,
    UpstreamRequestBody,
)
from openapi_mcp_gateway.openapi import (
    _REQUEST_BODY_MEDIA_FAMILIES,
    OperationInfo,
    ParameterInfo,
    RequestBodyInfo,
    UnsendableRequestBodyInfo,
)


def _field(name: str, style: str | None = None, explode: bool | None = None) -> ParameterInfo:
    return ParameterInfo(name=name, location='body', declared_style=style, declared_explode=explode)


class TestJsonBodyEncoder:
    """JSON, sent under the media type the spec declares."""

    def test_bytes_match_what_httpx_sent_for_json(self):
        """The bytes are the ones ``httpx``'s ``json=`` sent before, so no upstream sees a change."""
        value = {'name': '貓', 'tags': ['a', 'b'], 'nested': {'n': 1.5, 'ok': True, 'none': None}}
        body = JsonRequestBodyEncoder('application/json', {}).encode(value)
        assert body.content == json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()

    def test_a_json_suffix_keeps_its_name(self):
        body = JsonRequestBodyEncoder('application/vnd.api+json', {}).encode({'data': {}})
        assert body.media_type == 'application/vnd.api+json'

    def test_any_value_is_a_body(self):
        assert JsonRequestBodyEncoder('application/json', {}).encode([{'op': 'remove'}]).content == b'[{"op":"remove"}]'

    def test_a_value_json_cannot_hold_is_refused(self):
        with pytest.raises(RequestBodyError, match='cannot be sent as JSON'):
            JsonRequestBodyEncoder('application/json', {}).encode({'n': float('nan')})


class TestFormBodyEncoder:
    """``application/x-www-form-urlencoded``, each field in its declared style or the media type's defaults."""

    @staticmethod
    def _encoded(value, *fields: ParameterInfo) -> str:
        encoder = FormRequestBodyEncoder('application/x-www-form-urlencoded', {field.name: field for field in fields})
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

    def test_explode_alone_makes_the_style_form(self):
        """Declaring ``explode`` without ``style`` means ``form`` (OpenAPI 3.1.1 §4.8.15.1), not the defaults."""
        fields = (_field('ids', explode=False), _field('filter', explode=False))
        assert self._encoded({'ids': [1, 2], 'filter': {'k': 'v'}}, *fields) == 'ids=1,2&filter=k,v'

    @pytest.mark.parametrize('declared', [('extra', 'email'), ('extra',)])
    def test_an_exploded_object_cannot_override_another_field(self, declared):
        """``extra={"email": ...}`` would send a second ``email``, which many parsers read as the last one."""
        fields = [_field('extra', 'form', True) if name == 'extra' else _field(name) for name in declared]
        encoder = FormRequestBodyEncoder('application/x-www-form-urlencoded', {field.name: field for field in fields})
        with pytest.raises(RequestBodyError, match=r'override the fields they name: extra\.email'):
            encoder.encode({'email': 'real@x', 'extra': {'email': 'attacker@x'}})

    def test_an_exploded_object_may_add_fields_nothing_declares(self):
        assert self._encoded({'extra': {'note': 'hi'}}, _field('extra', 'form', True)) == 'note=hi'

    def test_the_media_type_is_the_declared_one(self):
        encoder = FormRequestBodyEncoder('application/x-www-form-urlencoded; charset=utf-8', {})
        assert encoder.encode({}).media_type == 'application/x-www-form-urlencoded; charset=utf-8'

    @pytest.mark.parametrize('value', [['a'], 'text', 3])
    def test_a_value_that_is_not_an_object_is_refused(self, value):
        with pytest.raises(RequestBodyError, match='object of fields'):
            FormRequestBodyEncoder('application/x-www-form-urlencoded', {}).encode(value)


class TestLayouts:
    """How the tool's ``body`` parameters carry the body."""

    def test_per_property_makes_an_object_and_claims_every_key(self):
        layout = PerPropertyRequestBodyLayout()
        assert layout.value({'a': 1}) == {'a': 1}
        assert layout.value({}) is None
        assert layout.locate('anything') == 'anything'

    def test_single_parameter_takes_its_parameter_by_either_name(self):
        layout = SingleParameterRequestBodyLayout('request-body')
        assert layout.value({'request-body': [1]}) == [1]
        assert layout.value({}) is None
        assert layout.locate('request_body') == 'request-body'
        assert layout.locate('request-body') == 'request-body'

    def test_single_parameter_makes_an_object_of_other_keys(self):
        """An expression written for an object body without properties keeps sending its keys as one."""
        layout = SingleParameterRequestBodyLayout('body')
        assert layout.locate('name') == 'name'
        assert layout.value({'name': 'n', 'email': 'e'}) == {'name': 'n', 'email': 'e'}

    def test_single_parameter_refuses_its_parameter_beside_other_keys(self):
        with pytest.raises(RequestBodyError, match='would be dropped: name'):
            SingleParameterRequestBodyLayout('body').value({'body': [1], 'name': 'n'})


class TestRequestBodyPlan:
    """The plan an operation's ``request_body`` chooses."""

    def test_an_operation_without_a_body_sends_a_json_object_of_expression_keys(self):
        plan = RequestBodyPlan.for_operation(OperationInfo(operation_id='x', method='post', path='/x'))
        assert plan.encode({'a': 1}) == UpstreamRequestBody(b'{"a":1}', 'application/json')
        assert plan.encode({}) is None

    def test_a_single_parameter_body_sends_its_parameter_alone(self):
        operation = OperationInfo(
            operation_id='x',
            method='patch',
            path='/x',
            parameters=[ParameterInfo(name='body', location='body')],
            request_body=RequestBodyInfo(
                media_type='application/json-patch+json', encoding='json', layout='single_parameter', parameter='body'
            ),
        )
        plan = RequestBodyPlan.for_operation(operation)
        assert plan.encode({'body': []}) == UpstreamRequestBody(b'[]', 'application/json-patch+json')

    def test_a_form_body_reads_its_fields_styles(self):
        operation = OperationInfo(
            operation_id='x',
            method='post',
            path='/x',
            parameters=[_field('metadata', 'deepObject', True)],
            request_body=RequestBodyInfo(
                media_type='application/x-www-form-urlencoded', encoding='form', layout='per_property'
            ),
        )
        body = RequestBodyPlan.for_operation(operation).encode({'metadata': {'k': 'v'}})
        assert body == UpstreamRequestBody(b'metadata%5Bk%5D=v', 'application/x-www-form-urlencoded')

    def test_a_body_it_cannot_send_goes_out_without_one(self):
        operation = OperationInfo(
            operation_id='x',
            method='post',
            path='/x',
            request_body=UnsendableRequestBodyInfo(reason='multipart/form-data'),
        )
        assert RequestBodyPlan.for_operation(operation).encode({}) is None

    def test_a_body_it_cannot_send_refuses_body_keys(self):
        """The keys are not sent as JSON in place of the body the spec declares."""
        operation = OperationInfo(
            operation_id='x',
            method='post',
            path='/x',
            request_body=UnsendableRequestBodyInfo(reason='multipart/form-data'),
        )
        with pytest.raises(
            RequestBodyError, match=r'\(multipart/form-data\), so these body keys cannot be sent: purpose'
        ):
            RequestBodyPlan.for_operation(operation).encode({'purpose': 'avatar'})

    def test_every_family_the_parser_chooses_has_an_encoder(self):
        """A media type added to the parser without its encoder would fail every call, so it fails here first."""
        assert {family.encoding for family in _REQUEST_BODY_MEDIA_FAMILIES} <= set(REQUEST_BODY_ENCODERS)

    def test_every_layout_the_parser_chooses_has_a_class(self):
        assert set(typing.get_args(RequestBodyInfo.model_fields['layout'].annotation)) == set(REQUEST_BODY_LAYOUTS)

    def test_every_field_style_the_parser_keeps_has_a_serializer(self):
        """A property style the parser kept without its serializer would fail every call, so it fails here first."""
        field_styles = {style for family in _REQUEST_BODY_MEDIA_FAMILIES for style in family.field_styles}
        assert field_styles <= set(SERIALIZERS_BY_STYLE)
