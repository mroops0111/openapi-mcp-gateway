import json
import typing

import pytest
import yaml

from openapi_mcp_gateway.openapi import (
    RequestBodyInfo,
    UnsendableRequestBodyInfo,
    UnsupportedSpecVersionError,
    expand_inline,
    expand_schema,
    load_spec,
    merge_schemas,
    parse_spec,
    resolve_ref,
)
from tests.constants import API_URL, SHOP_URL
from tests.spec import combined_spec, component_ref, defs_ref, operation_spec


class TestResolveRef:
    """JSON-pointer ``$ref`` resolution against a parsed spec document."""

    def test_simple_ref(self, shop_spec_raw):
        """A direct schema ref resolves to the target node."""
        result = resolve_ref(shop_spec_raw, '#/components/schemas/Product')
        assert result['type'] == 'object'
        assert 'name' in result['properties']

    def test_nested_ref(self, shop_spec_raw):
        """A nested ref through ``components/parameters`` resolves correctly."""
        result = resolve_ref(shop_spec_raw, '#/components/parameters/LimitParam')
        assert result['name'] == 'limit'

    def test_bad_ref_returns_empty(self, shop_spec_raw):
        """A ref to a non-existent schema returns an empty dict instead of raising."""
        result = resolve_ref(shop_spec_raw, '#/components/schemas/DoesNotExist')
        assert result == {}

    def test_bad_path_returns_empty(self, shop_spec_raw):
        """A ref through a non-existent intermediate node returns an empty dict."""
        result = resolve_ref(shop_spec_raw, '#/foo/bar/baz')
        assert result == {}


class TestMergeSchemas:
    """Recursive dict merge used to combine ``allOf`` branches."""

    def test_basic_merge(self):
        """Two flat dicts merge into the union of their keys."""
        result = merge_schemas({'a': 1}, {'b': 2})
        assert result == {'a': 1, 'b': 2}

    def test_nested_merge(self):
        """Nested dicts merge recursively, and later values override earlier."""
        result = merge_schemas(
            {'props': {'a': 1, 'b': 2}},
            {'props': {'b': 3, 'c': 4}},
        )
        assert result == {'props': {'a': 1, 'b': 3, 'c': 4}}

    def test_required_concatenation(self):
        """``required`` lists are concatenated and deduplicated, preserving order."""
        result = merge_schemas(
            {'required': ['id', 'name']},
            {'required': ['name', 'owner']},
        )
        assert result['required'] == ['id', 'name', 'owner']

    def test_override_scalar(self):
        """Scalar values on the right-hand side override the left-hand side."""
        result = merge_schemas({'type': 'string'}, {'type': 'integer'})
        assert result['type'] == 'integer'


class TestExpandSchema:
    """``$ref`` / ``allOf`` / ``oneOf`` / ``anyOf`` expansion on schema nodes."""

    def test_component_ref_becomes_a_defs_reference(self, shop_spec_raw):
        """A component ``$ref`` stays a reference, now into ``$defs``, with the component expanded under its name."""
        defs: dict = {}
        result = expand_schema(shop_spec_raw, component_ref('Product'), defs)
        assert result == defs_ref('Product')
        assert defs['Product']['type'] == 'object'
        assert 'name' in defs['Product']['properties']

    def test_component_expanded_once_however_often_reached(self, shop_spec_raw):
        """``NestedOwner`` reaches ``Product`` twice, both as references to the one entry."""
        defs: dict = {}
        expand_schema(shop_spec_raw, component_ref('NestedOwner'), defs)
        assert defs['NestedOwner']['properties']['product'] == defs_ref('Product')
        assert defs['NestedOwner']['properties']['products']['items'] == defs_ref('Product')
        assert set(defs) == {'NestedOwner', 'Product'}

    def test_pointer_into_a_component_is_inlined(self, shop_spec_raw):
        """Only a whole component becomes an entry, a pointer to part of one resolves in place."""
        defs: dict = {}
        result = expand_schema(shop_spec_raw, {'$ref': '#/components/schemas/Product/properties/name'}, defs)
        assert result == {'type': 'string'}
        assert defs == {}

    def test_inline_resolves_the_root_reference(self, shop_spec_raw):
        """``expand_inline`` resolves a root reference in place, so a request body can be split into properties."""
        defs: dict = {}
        result = expand_inline(shop_spec_raw, component_ref('NestedOwner'), defs)
        assert result['properties']['product'] == defs_ref('Product')
        assert set(defs) == {'Product'}

    def test_allof_merge(self, shop_spec_raw):
        """``allOf`` branches are merged into a single schema with combined required, references resolved in place."""
        defs: dict = {}
        expand_schema(shop_spec_raw, component_ref('ProductWithOwner'), defs)
        result = defs['ProductWithOwner']
        assert 'id' in result['properties']
        assert 'name' in result['properties']
        assert 'owner' in result['properties']
        assert set(result['required']) == {'name', 'owner'}

    def test_oneof(self, shop_spec_raw):
        """``oneOf`` branches are kept as a list with each branch independently expanded."""
        defs: dict = {}
        expand_schema(shop_spec_raw, component_ref('ProductOrError'), defs)
        assert defs['ProductOrError']['oneOf'] == [defs_ref('Product'), defs_ref('Error')]
        assert defs['Product']['properties']['name']['type'] == 'string'
        assert defs['Error']['properties']['code']['type'] == 'integer'

    def test_anyof(self, shop_spec_raw):
        """``anyOf`` branches expand independently, including non-object branches like ``null``."""
        defs: dict = {}
        expand_schema(shop_spec_raw, component_ref('MaybeProduct'), defs)
        assert defs['MaybeProduct']['anyOf'] == [defs_ref('Product'), {'type': 'null'}]

    def test_plain_schema_unchanged(self, shop_spec_raw):
        """A schema without refs or composite keywords is returned unchanged."""
        schema = {'type': 'string', 'description': 'A name'}
        result = expand_schema(shop_spec_raw, schema, {})
        assert result == schema

    def test_inline_allof(self, shop_spec_raw):
        """Inline ``allOf`` (mixing refs and literal schemas) merges correctly."""
        schema = {
            'allOf': [
                component_ref('Product'),
                {'type': 'object', 'properties': {'color': {'type': 'string'}}},
            ],
        }
        result = expand_schema(shop_spec_raw, schema, {})
        assert 'name' in result['properties']
        assert 'color' in result['properties']


class TestRecursiveSchemas:
    """A component that refers to itself is expressed through its ``$defs`` entry rather than truncated."""

    def _spec(self, schemas: dict) -> dict:
        return {'components': {'schemas': schemas}}

    def test_self_reference_points_back_at_its_own_entry(self):
        """A node referring to itself expands once, and the inner reference stops at its own entry.

        Without the reserved entry the resolver would follow the reference back into itself until the stack ran out.
        """
        raw = self._spec(
            {
                'Node': {
                    'type': 'object',
                    'title': 'Node',
                    'properties': {'name': {'type': 'string'}, 'child': component_ref('Node')},
                }
            }
        )
        defs: dict = {}

        result = expand_schema(raw, component_ref('Node'), defs)

        assert result == defs_ref('Node')
        assert defs['Node']['properties']['name'] == {'type': 'string'}
        assert defs['Node']['properties']['child'] == defs_ref('Node')

    def test_mutual_recursion_terminates(self):
        """A cycle spanning two schemas resolves to two entries referring to each other."""
        raw = self._spec(
            {
                'A': {'type': 'object', 'properties': {'b': component_ref('B')}},
                'B': {'type': 'object', 'properties': {'a': component_ref('A')}},
            }
        )
        defs: dict = {}

        expand_schema(raw, component_ref('A'), defs)

        assert defs['A']['properties']['b'] == defs_ref('B')
        assert defs['B']['properties']['a'] == defs_ref('A')

    def test_recursion_through_array_items_terminates(self):
        """The cycle is expressed wherever it runs, including through ``items``."""
        raw = self._spec(
            {
                'Tree': {
                    'type': 'object',
                    'properties': {'kids': {'type': 'array', 'items': component_ref('Tree')}},
                }
            }
        )
        defs: dict = {}

        expand_schema(raw, component_ref('Tree'), defs)

        assert defs['Tree']['properties']['kids']['items'] == defs_ref('Tree')

    def test_allof_cycle_is_still_truncated(self):
        """An ``allOf`` has to be merged in place, so one that comes back round to itself is cut at the cycle.

        The cut keeps what the fragment says about itself, dropping only what nests further.
        """
        raw = self._spec(
            {
                'Loop': {
                    'type': 'object',
                    'description': 'Extends itself.',
                    'allOf': [component_ref('Loop')],
                }
            }
        )
        defs: dict = {}

        expand_schema(raw, component_ref('Loop'), defs)

        assert defs['Loop'] == {'type': 'object', 'description': 'Extends itself.'}

    def test_recursive_body_still_produces_a_tool_parameter(self):
        """A recursive request body is split into parameters, its self-reference pointing at its own entry."""
        raw = operation_spec(
            body=component_ref('Node'),
            schemas={
                'Node': {'type': 'object', 'properties': {'label': {'type': 'string'}, 'child': component_ref('Node')}}
            },
        )

        operation = parse_spec(raw).operations[0]

        body = {p.name: p for p in operation.parameters if p.location == 'body'}
        assert body['label'].schema_ == {'type': 'string'}
        assert body['child'].schema_ == defs_ref('Node')
        assert operation.schema_defs['Node']['properties']['child'] == defs_ref('Node')


class TestSchemaDefs:
    """Each operation carries exactly the component entries its parameters reach."""

    def test_operation_carries_only_what_it_reaches(self):
        """Entries reached through other entries are included, unrelated components are not."""
        raw = operation_spec(
            body=component_ref('Order'),
            schemas={
                'Order': {'type': 'object', 'properties': {'total': component_ref('Money')}},
                'Money': {'type': 'object', 'properties': {'currency': component_ref('Code')}},
                'Code': {'type': 'string'},
                'Unrelated': {'type': 'string'},
            },
        )

        operation = parse_spec(raw).operations[0]

        assert set(operation.schema_defs) == {'Money', 'Code'}

    def test_a_body_property_typed_by_a_component_keeps_its_description(self):
        """A body property that only refers to a component takes the component's description as its own.

        Splitting the body into parameters leaves each property as a bare reference,
        so a description read off the property alone comes back empty.
        """
        raw = operation_spec(
            body={'type': 'object', 'properties': {'owner': component_ref('Person')}},
            schemas={'Person': {'type': 'object', 'description': 'Who owns the thing.', 'properties': {}}},
        )

        (owner,) = parse_spec(raw).operations[0].parameters

        assert owner.description == 'Who owns the thing.'

    def test_keywords_beside_a_reference_are_kept(self):
        """OpenAPI 3.1 lets a reference carry its own keywords, which describe this use and win over the component's."""
        raw = operation_spec(
            parameters=[{'name': 'status', 'in': 'query', 'schema': {**component_ref('Status'), 'default': 'open'}}],
            body={
                'type': 'object',
                'properties': {'approver': {**component_ref('Person'), 'description': 'Who signs the thing off.'}},
            },
            schemas={
                'Person': {'type': 'object', 'description': 'Who owns the thing.', 'properties': {}},
                'Status': {'type': 'string', 'enum': ['open', 'closed']},
            },
        )

        status, approver = parse_spec(raw).operations[0].parameters

        assert status.schema_ == {**defs_ref('Status'), 'default': 'open'}
        assert approver.schema_ == {**defs_ref('Person'), 'description': 'Who signs the thing off.'}
        assert approver.description == 'Who signs the thing off.'


class TestNullable:
    """OpenAPI 3.0 ``nullable`` and 3.1 array ``type`` both normalize to the 2020-12 union form."""

    def test_v30_nullable_becomes_union(self):
        """A 3.0 ``{type, nullable: true}`` becomes ``type: [..., "null"]`` and drops ``nullable``."""
        assert expand_schema({}, {'type': 'string', 'nullable': True}, {}) == {'type': ['string', 'null']}

    def test_v30_nullable_false_is_dropped(self):
        """``nullable: false`` is not a 2020-12 keyword, so it is dropped without touching ``type``."""
        assert expand_schema({}, {'type': 'string', 'nullable': False}, {}) == {'type': 'string'}

    def test_v31_array_type_is_left_as_is(self):
        """A 3.1 array ``type`` is already canonical and passes through unchanged."""
        assert expand_schema({}, {'type': ['integer', 'null']}, {}) == {'type': ['integer', 'null']}

    def test_nullable_object_recurses_into_properties(self):
        """A nullable object still expands its properties, then normalizes its own type."""
        result = expand_schema(
            {},
            {'type': 'object', 'nullable': True, 'properties': {'inner': {'type': 'string', 'nullable': True}}},
            {},
        )
        assert result['type'] == ['object', 'null']
        assert result['properties']['inner'] == {'type': ['string', 'null']}

    def test_parse_spec_handles_both_dialects(self):
        """A spec mixing both nullable dialects parses into the 2020-12 union form."""
        raw = {
            'openapi': '3.1.0',
            'info': {'title': 't', 'version': '1'},
            'paths': {
                '/items': {
                    'get': {
                        'operationId': 'listItems',
                        'parameters': [
                            {'name': 'status', 'in': 'query', 'schema': {'type': 'string', 'nullable': True}},
                            {'name': 'count', 'in': 'query', 'schema': {'type': ['integer', 'null']}},
                        ],
                    }
                }
            },
        }
        by_name = {p.name: p for p in parse_spec(raw).operations[0].parameters}
        assert by_name['status'].schema_ == {'type': ['string', 'null']}
        assert by_name['count'].schema_ == {'type': ['integer', 'null']}


class TestRequestBodyDetection:
    """A request body becomes body parameters whenever it declares ``properties``, whatever its ``type`` says.

    Keying the check off ``type == 'object'`` used to drop the entire body of an optional request,
    since ``{type: 'object', nullable: true}`` normalizes to the union form ``{type: ['object', 'null']}``.
    On GitHub's own spec that silently cost 16 operations every one of their body fields,
    including ``merge_method`` on ``pulls/merge``.
    """

    @staticmethod
    def _body_param_names(body_schema: dict) -> set[str]:
        raw = operation_spec(body=body_schema, method='put', version='3.0.3')
        operation = parse_spec(raw).operations[0]
        return {param.name for param in operation.parameters if param.location == 'body'}

    def test_plain_object_body(self):
        """The already-working baseline, an object body with a declared type."""
        schema = {'type': 'object', 'properties': {'name': {'type': 'string'}}}
        assert self._body_param_names(schema) == {'name'}

    def test_v30_nullable_object_body(self):
        """A 3.0 optional body written as ``nullable: true`` keeps every field."""
        schema = {
            'type': 'object',
            'nullable': True,
            'properties': {'merge_method': {'type': 'string'}, 'sha': {'type': 'string'}},
        }
        assert self._body_param_names(schema) == {'merge_method', 'sha'}

    def test_v31_union_type_object_body(self):
        """The same body written natively in 3.1 as a union type keeps every field."""
        schema = {'type': ['object', 'null'], 'properties': {'merge_method': {'type': 'string'}}}
        assert self._body_param_names(schema) == {'merge_method'}

    def test_typeless_body(self):
        """``type`` is optional in JSON Schema, so ``properties`` alone is enough."""
        assert self._body_param_names({'properties': {'query_suite': {'type': 'string'}}}) == {'query_suite'}

    def test_non_object_type_wins_over_properties(self):
        """A declared non-object type is respected, so the body goes whole rather than leaking its properties."""
        assert self._body_param_names({'type': 'string', 'properties': {'name': {'type': 'string'}}}) == {'body'}

    def test_body_without_properties(self):
        """A free-form body declares no fields to split, so one parameter carries it whole."""
        assert self._body_param_names({'type': 'object'}) == {'body'}

    def test_required_flag_survives_the_union_type(self):
        """``required`` is read off the same schema, so it still marks fields on a nullable body."""
        raw = {
            'openapi': '3.0.3',
            'info': {'title': 't', 'version': '1'},
            'paths': {
                '/things': {
                    'post': {
                        'operationId': 'createThing',
                        'requestBody': {
                            'content': {
                                'application/json': {
                                    'schema': {
                                        'type': 'object',
                                        'nullable': True,
                                        'required': ['name'],
                                        'properties': {'name': {'type': 'string'}, 'tag': {'type': 'string'}},
                                    }
                                }
                            }
                        },
                    }
                }
            },
        }
        by_name = {param.name: param for param in parse_spec(raw).operations[0].parameters}
        assert by_name['name'].required is True
        assert by_name['tag'].required is False


class TestExclusiveBounds:
    """OpenAPI 3.0 boolean exclusive bounds are rewritten to their 2020-12 numeric form."""

    def test_boolean_exclusive_minimum_becomes_number(self):
        """``{minimum, exclusiveMinimum: true}`` folds the bound into a numeric ``exclusiveMinimum``."""
        result = expand_schema({}, {'type': 'integer', 'minimum': 0, 'exclusiveMinimum': True}, {})
        assert result == {'type': 'integer', 'exclusiveMinimum': 0}

    def test_boolean_exclusive_minimum_false_is_dropped(self):
        """``exclusiveMinimum: false`` marks an inclusive bound, so only the flag is dropped."""
        result = expand_schema({}, {'type': 'integer', 'minimum': 0, 'exclusiveMinimum': False}, {})
        assert result == {'type': 'integer', 'minimum': 0}

    def test_numeric_exclusive_maximum_is_left_as_is(self):
        """A 2020-12 numeric ``exclusiveMaximum`` passes through unchanged."""
        result = expand_schema({}, {'type': 'integer', 'exclusiveMaximum': 10}, {})
        assert result == {'type': 'integer', 'exclusiveMaximum': 10}


class TestDeepNormalization:
    """A 3.0 construct inside any nested-schema keyword is still normalized, so it never reaches a client as 400."""

    def test_properties_without_type_still_recurses(self):
        """A fragment with ``properties`` but no ``type`` is a common shape and must still normalize its fields."""
        result = expand_schema({}, {'properties': {'inner': {'type': 'string', 'nullable': True}}}, {})
        assert result['properties']['inner'] == {'type': ['string', 'null']}

    def test_items_without_array_type_still_recurses(self):
        """An ``items`` fragment normalizes even when the parent omits ``type: array``."""
        result = expand_schema({}, {'items': {'type': 'integer', 'nullable': True}}, {})
        assert result['items'] == {'type': ['integer', 'null']}

    def test_additional_properties_value_recurses(self):
        """A map's value schema, declared through ``additionalProperties``, is normalized too."""
        result = expand_schema(
            {}, {'type': 'object', 'additionalProperties': {'type': 'integer', 'nullable': True}}, {}
        )
        assert result['additionalProperties'] == {'type': ['integer', 'null']}

    def test_pattern_properties_value_recurses(self):
        """A ``patternProperties`` value schema is normalized like any other nested schema."""
        result = expand_schema({}, {'patternProperties': {'^x-': {'type': 'string', 'nullable': True}}}, {})
        assert result['patternProperties']['^x-'] == {'type': ['string', 'null']}

    def test_prefix_items_recurse(self):
        """Each ``prefixItems`` entry, the 2020-12 tuple form, is normalized in place."""
        result = expand_schema({}, {'prefixItems': [{'type': 'string', 'nullable': True}]}, {})
        assert result['prefixItems'] == [{'type': ['string', 'null']}]

    def test_not_recurses(self):
        """A schema nested under ``not`` is normalized so it stays valid 2020-12."""
        result = expand_schema({}, {'not': {'type': 'string', 'nullable': True}}, {})
        assert result['not'] == {'type': ['string', 'null']}


class TestParseSpec:
    """End-to-end ``parse_spec`` against the shop fixture."""

    @pytest.fixture(autouse=True)
    def _setup(self, shop_spec_raw):
        """Parse the shop fixture once per test method."""
        self.spec = parse_spec(shop_spec_raw)

    def test_metadata(self):
        """Title, version, and default base URL are surfaced from the spec."""
        assert self.spec.title == 'Shop'
        assert self.spec.version == '1.0.0'
        assert self.spec.default_base_url == SHOP_URL

    def test_every_operation_is_parsed(self):
        """All declared operations show up by id."""
        ids = [op.operation_id for op in self.spec.operations]
        assert 'listProducts' in ids
        assert 'createProduct' in ids
        assert 'getProductById' in ids
        assert 'deleteProduct' in ids
        assert 'createProductWithOwner' in ids
        assert 'adminListProducts' in ids

    def test_param_dedup(self):
        """``listProducts`` has ``limit`` at both path-level and operation-level, should dedup."""
        list_products = next(op for op in self.spec.operations if op.operation_id == 'listProducts')
        limit_params = [param for param in list_products.parameters if param.name == 'limit']
        assert len(limit_params) == 1

    def test_ref_parameter_resolved(self):
        """Path-level ``$ref`` parameters (``LimitParam``) are resolved into ``ParameterInfo``."""
        list_products = next(op for op in self.spec.operations if op.operation_id == 'listProducts')
        limit = next(param for param in list_products.parameters if param.name == 'limit')
        assert limit.location == 'query'
        assert limit.schema_.get('type') == 'integer'

    def test_request_body_expanded(self):
        """``createProduct`` body schema becomes individual body params with required flags."""
        create_product = next(op for op in self.spec.operations if op.operation_id == 'createProduct')
        body_params = [param for param in create_product.parameters if param.location == 'body']
        names = {param.name for param in body_params}
        assert names == {'id', 'name', 'tag'}
        name_param = next(param for param in body_params if param.name == 'name')
        assert name_param.required is True

    def test_allof_request_body_expanded(self):
        """``createProductWithOwner`` body uses ``allOf``, should merge ``Product`` and owner."""
        operation = next(op for op in self.spec.operations if op.operation_id == 'createProductWithOwner')
        body_params = [param for param in operation.parameters if param.location == 'body']
        names = {param.name for param in body_params}
        assert 'id' in names
        assert 'name' in names
        assert 'owner' in names

    def test_x_mcp_integration(self):
        """``x-mcp`` extension on an operation flips ``tool_exposed`` accordingly."""
        admin_op = next(op for op in self.spec.operations if op.operation_id == 'adminListProducts')
        assert admin_op.tool_exposed is True

        list_op = next(op for op in self.spec.operations if op.operation_id == 'listProducts')
        assert list_op.tool_exposed is False

    def test_x_mcp_integration_tool_override_parsed(self):
        """``tool.name`` and ``description`` reach the typed model."""
        admin_op = next(op for op in self.spec.operations if op.operation_id == 'adminListProducts')
        override = admin_op.x_mcp_integration.tool
        assert override is not None
        assert override.name == 'listAdminProducts'
        assert override.description == 'List products visible only to admin users.'

    def test_generated_operation_id(self):
        """Operations without ``operationId`` get one synthesised from method+path."""
        raw = {
            'openapi': '3.0.0',
            'info': {'title': 'Test', 'version': '1.0'},
            'paths': {
                '/users/{id}': {
                    'get': {
                        'responses': {'200': {'description': 'OK'}},
                    },
                },
            },
        }
        spec = parse_spec(raw)
        assert spec.operations[0].operation_id == 'get__users_id'

    def test_security_schemes_parsed(self):
        """Top-level ``components.securitySchemes`` is exposed on the parsed spec."""
        assert 'oauth2' in self.spec.security_schemes


def _object(**properties: typing.Any) -> dict[str, typing.Any]:
    return {'type': 'object', 'properties': {name: {'type': kind} for name, kind in properties.items()}}


class TestRequestBodyMediaTypes:
    """The body is sent in one media type the gateway chooses among those the operation declares."""

    @staticmethod
    def _parsed(raw: dict[str, typing.Any]):
        return parse_spec(raw).operations[0]

    def test_a_form_body_becomes_body_parameters(self):
        operation = self._parsed(
            operation_spec(body_content={'application/x-www-form-urlencoded': {'schema': _object(email='string')}})
        )
        assert [parameter.name for parameter in operation.parameters] == ['email']
        assert operation.request_body == RequestBodyInfo(
            media_type='application/x-www-form-urlencoded', encoding='form', layout='per_property'
        )

    def test_json_wins_over_a_form_declared_first(self):
        """An operation that declared both keeps sending the JSON body it always sent."""
        operation = self._parsed(
            operation_spec(
                body_content={
                    'application/x-www-form-urlencoded': {'schema': _object(form_field='string')},
                    'application/json': {'schema': _object(json_field='string')},
                }
            )
        )
        assert isinstance(operation.request_body, RequestBodyInfo)
        assert operation.request_body.encoding == 'json'
        assert [parameter.name for parameter in operation.parameters] == ['json_field']

    def test_plain_json_wins_over_a_json_suffix(self):
        operation = self._parsed(
            operation_spec(
                body_content={
                    'application/vnd.api+json': {'schema': _object(a='string')},
                    'application/json': {'schema': _object(b='string')},
                }
            )
        )
        assert isinstance(operation.request_body, RequestBodyInfo)
        assert operation.request_body.media_type == 'application/json'

    def test_a_json_suffix_is_sent_as_json_under_its_own_name(self):
        operation = self._parsed(
            operation_spec(body_content={'application/merge-patch+json': {'schema': _object(name='string')}})
        )
        assert operation.request_body == RequestBodyInfo(
            media_type='application/merge-patch+json', encoding='json', layout='per_property'
        )

    def test_media_type_parameters_and_case_are_ignored_when_choosing(self):
        operation = self._parsed(
            operation_spec(body_content={'Application/JSON; charset=utf-8': {'schema': _object(name='string')}})
        )
        assert isinstance(operation.request_body, RequestBodyInfo)
        assert operation.request_body.media_type == 'Application/JSON; charset=utf-8'
        assert operation.request_body.encoding == 'json'

    def test_a_splittable_body_wins_within_one_family(self):
        """A JSON Patch array declared first loses to a merge patch object, whose fields each become a parameter."""
        patch = {'type': 'array', 'items': {'type': 'object'}}
        operation = self._parsed(
            operation_spec(
                body_content={
                    'application/json-patch+json': {'schema': patch},
                    'application/merge-patch+json': {'schema': _object(name='string')},
                },
                method='patch',
            )
        )
        assert isinstance(operation.request_body, RequestBodyInfo)
        assert operation.request_body.media_type == 'application/merge-patch+json'

    def test_an_array_body_is_one_parameter(self):
        schema = {'type': 'array', 'items': {'type': 'string'}}
        operation = self._parsed(
            operation_spec(body_content={'application/json': {'schema': schema}}, body_required=True)
        )
        assert operation.request_body == RequestBodyInfo(
            media_type='application/json', encoding='json', layout='single_parameter', required=True, parameter='body'
        )
        [parameter] = operation.parameters
        assert (parameter.name, parameter.location, parameter.required, parameter.schema_) == (
            'body',
            'body',
            True,
            schema,
        )

    def test_the_body_parameter_takes_the_request_body_description(self):
        raw = operation_spec(body_content={'application/json': {'schema': {'type': 'array'}}})
        raw['paths']['/things']['post']['requestBody']['description'] = 'The patch operations.'
        assert self._parsed(raw).parameters[0].description == 'The patch operations.'

    def test_the_body_parameter_avoids_a_taken_name(self):
        parameters = [{'name': 'body', 'in': 'query', 'schema': {'type': 'string'}}]
        operation = self._parsed(
            operation_spec(body_content={'application/json': {'schema': {'type': 'array'}}}, parameters=parameters)
        )
        assert isinstance(operation.request_body, RequestBodyInfo)
        assert operation.request_body.parameter == 'request_body'

    def test_a_body_parameter_with_no_free_name_is_left_out(self, caplog):
        parameters = [
            {'name': 'body', 'in': 'query', 'schema': {'type': 'string'}},
            {'name': 'request-body', 'in': 'header', 'schema': {'type': 'string'}},
        ]
        with caplog.at_level('WARNING'):
            operation = self._parsed(
                operation_spec(body_content={'application/json': {'schema': {'type': 'array'}}}, parameters=parameters)
            )
        assert isinstance(operation.request_body, UnsendableRequestBodyInfo)
        assert 'parameter names body and request_body are taken' in caplog.text

    def test_a_media_type_a_required_property_rules_out_gives_way_to_the_next(self):
        unsendable = {
            'schema': {'type': 'object', 'properties': {'tags': {'type': 'array'}}, 'required': ['tags']},
            'encoding': {'tags': {'style': 'pipeDelimited'}},
        }
        sendable = {'schema': _object(tags='string')}
        operation = self._parsed(
            operation_spec(
                body_content={
                    'application/x-www-form-urlencoded': unsendable,
                    'application/x-www-form-urlencoded; charset=utf-8': sendable,
                },
                body_required=True,
            )
        )
        assert isinstance(operation.request_body, RequestBodyInfo)
        assert operation.request_body.media_type == 'application/x-www-form-urlencoded; charset=utf-8'

    def test_a_body_with_properties_is_never_one_parameter(self, caplog):
        """A form object ruled out by a property it cannot send is not held by one parameter in its place."""
        schema = {'type': 'object', 'properties': {'tags': {'type': 'array'}}, 'required': ['tags']}
        content = {
            'application/x-www-form-urlencoded': {'schema': schema, 'encoding': {'tags': {'style': 'pipeDelimited'}}}
        }
        operation = self._parsed(operation_spec(body_content=content))
        assert isinstance(operation.request_body, UnsendableRequestBodyInfo)
        assert 'property tags in style pipeDelimited' in caplog.text

    def test_a_form_body_is_one_parameter_only_as_an_object(self, caplog):
        free_form = self._parsed(
            operation_spec(
                body_content={
                    'application/x-www-form-urlencoded': {'schema': {'type': 'object', 'additionalProperties': True}}
                }
            )
        )
        assert isinstance(free_form.request_body, RequestBodyInfo)
        assert free_form.request_body.layout == 'single_parameter'
        with caplog.at_level('WARNING'):
            array = self._parsed(
                operation_spec(body_content={'application/x-www-form-urlencoded': {'schema': {'type': 'array'}}})
            )
        assert isinstance(array.request_body, UnsendableRequestBodyInfo)

    @pytest.mark.parametrize(
        ('schema', 'is_object'),
        [
            ({'additionalProperties': {'type': 'string'}}, True),
            ({'type': ['object', 'null']}, True),
            ({'type': ['array', 'null']}, False),
            ({'oneOf': [{'type': 'object'}, {'type': 'array'}]}, False),
        ],
    )
    def test_a_form_body_is_an_object_by_type_or_by_object_keywords(self, schema, is_object):
        operation = self._parsed(operation_spec(body_content={'application/x-www-form-urlencoded': {'schema': schema}}))
        assert isinstance(operation.request_body, RequestBodyInfo) is is_object

    def test_a_required_body_it_cannot_send_is_mounted_with_a_warning(self, caplog):
        """Kept as before, so search still finds it, and warned about, since its calls fail upstream."""
        with caplog.at_level('WARNING'):
            spec = parse_spec(
                operation_spec(
                    body_content={'multipart/form-data': {'schema': _object(file='string')}}, body_required=True
                )
            )
        [operation] = spec.operations
        assert operation.request_body == UnsendableRequestBodyInfo(reason='multipart/form-data', required=True)
        assert operation.parameters == []
        assert 'Mounting POST /things without its required request body (multipart/form-data)' in caplog.text

    def test_an_optional_body_it_cannot_send_is_left_out_and_counted(self, caplog):
        with caplog.at_level('WARNING'):
            operation = self._parsed(operation_spec(body_content={'text/plain': {'schema': {'type': 'string'}}}))
        assert operation.request_body == UnsendableRequestBodyInfo(reason='text/plain')
        assert operation.parameters == []
        assert 'Left out the optional request body of 1 operations of "Test API"' in caplog.text
        assert 'text/plain (1)' in caplog.text

    def test_a_body_on_a_get_is_ignored(self):
        operation = self._parsed(
            operation_spec(body_content={'application/json': {'schema': _object(name='string')}}, method='get')
        )
        assert operation.request_body is None
        assert operation.parameters == []


class TestFormFieldEncoding:
    """A form body's ``encoding`` gives each property the style it is sent in."""

    @staticmethod
    def _form_parameters(encoding: dict[str, typing.Any], *, required: list[str] | None = None):
        schema = {
            'type': 'object',
            'properties': {'metadata': {'type': 'object'}, 'expand': {'type': 'array'}, 'name': {'type': 'string'}},
            'required': required or [],
        }
        raw = operation_spec(
            body_content={'application/x-www-form-urlencoded': {'schema': schema, 'encoding': encoding}},
            body_required=bool(required),
        )
        return parse_spec(raw).operations

    def test_a_declared_style_and_explode_are_kept(self):
        [operation] = self._form_parameters({'metadata': {'style': 'deepObject', 'explode': True}})
        metadata = next(parameter for parameter in operation.parameters if parameter.name == 'metadata')
        assert (metadata.declared_style, metadata.declared_explode) == ('deepObject', True)

    def test_a_property_without_encoding_declares_no_style(self):
        [operation] = self._form_parameters({})
        assert all(parameter.declared_style is None for parameter in operation.parameters)

    def test_an_optional_property_in_a_style_it_cannot_send_is_left_out(self, caplog):
        with caplog.at_level('WARNING'):
            [operation] = self._form_parameters({'expand': {'style': 'pipeDelimited'}})
        assert [parameter.name for parameter in operation.parameters] == ['metadata', 'name']
        assert operation.unsendable_parameters == ['expand']
        assert 'pipeDelimited (1)' in caplog.text

    def test_a_required_property_in_a_style_it_cannot_send_leaves_the_body_out(self, caplog):
        with caplog.at_level('WARNING'):
            [operation] = self._form_parameters({'expand': {'style': 'pipeDelimited'}}, required=['expand'])
        assert isinstance(operation.request_body, UnsendableRequestBodyInfo)
        assert 'property expand in style pipeDelimited' in caplog.text

    def test_json_bodies_ignore_encoding(self):
        """``encoding`` applies to form and multipart bodies only (OpenAPI 3.1.1 §4.8.15)."""
        raw = operation_spec(
            body_content={
                'application/json': {'schema': _object(name='string'), 'encoding': {'name': {'style': 'pipeDelimited'}}}
            }
        )
        [parameter] = parse_spec(raw).operations[0].parameters
        assert parameter.declared_style is None


class TestSpecVersion:
    """Only OpenAPI 3 is read, and a document of another version is refused rather than half loaded."""

    def test_swagger_2_is_refused_with_a_way_out(self):
        with pytest.raises(UnsupportedSpecVersionError, match=r'Swagger 2\.0.*OpenAPI 3 only.*Convert it'):
            parse_spec({'swagger': '2.0', 'paths': {}})

    def test_a_version_other_than_3_is_refused(self):
        with pytest.raises(UnsupportedSpecVersionError, match=r'OpenAPI 4\.0\.0'):
            parse_spec({'openapi': '4.0.0', 'paths': {}})

    @pytest.mark.parametrize('version', ['3.0.3', '3.1.0', '3.2.0', 3, 3.1])
    def test_openapi_3_is_read(self, version):
        assert parse_spec({'openapi': version, 'paths': {}}).operations == []

    def test_a_document_without_a_version_is_read_as_openapi_3(self):
        assert parse_spec({'paths': {}}).operations == []

    def test_swagger_security_definitions_are_not_read(self):
        """Without ``swagger``, a stray ``securityDefinitions`` is not OpenAPI 3, so it declares no scheme."""
        spec = parse_spec({'openapi': '3.1.0', 'securityDefinitions': {'key': {'type': 'apiKey'}}, 'paths': {}})
        assert spec.security_schemes == {}


class TestUnnamedParameters:
    """A parameter a spec leaves without a name, as Notion's published spec does."""

    def test_is_skipped_and_the_rest_are_kept(self, caplog):
        raw = {
            'openapi': '3.0.3',
            'info': {'title': 'Unnamed', 'version': '1'},
            'paths': {
                '/pages/{id}': {
                    'get': {
                        'operationId': 'getPage',
                        'parameters': [
                            {'name': 'id', 'in': 'path', 'required': True, 'schema': {'type': 'string'}},
                            {'name': '', 'in': 'header', 'schema': {'type': 'string'}},
                        ],
                        'responses': {'200': {'description': 'ok'}},
                    }
                }
            },
        }
        operation = parse_spec(raw).operations[0]
        assert [parameter.name for parameter in operation.parameters] == ['id']
        assert 'no name' in caplog.text


class TestParameterStyle:
    """Which parameters the gateway can send, and how, per OpenAPI 3.1.1 §4.8.12.2.2."""

    @staticmethod
    def _operation_spec(*parameters: dict, operation_id: str = 'listThings', path: str = '/things') -> dict:
        """A GET operation with an ``id`` query parameter followed by ``parameters``."""
        return operation_spec(
            method='get',
            path=path,
            operation_id=operation_id,
            parameters=[{'name': 'id', 'in': 'query', 'schema': {'type': 'string'}}, *parameters],
        )

    @staticmethod
    def _unsendable_parameter(name: str, style: str = 'spaceDelimited', **fields: typing.Any) -> dict:
        return {'name': name, 'in': 'query', 'style': style, 'schema': {'type': 'object'}, **fields}

    @pytest.mark.parametrize(
        ('declared', 'explode'), [({}, True), ({'style': 'form'}, True), ({'explode': False}, False)]
    )
    def test_query_defaults_to_form_which_explodes(self, declared, explode):
        """A query parameter with no ``style`` is ``form``, which explodes unless the spec says otherwise."""
        parameter = {'name': 'fields', 'in': 'query', 'schema': {'type': 'array'}, **declared}
        kept_parameter = parse_spec(self._operation_spec(parameter)).operations[0].parameters[1]
        assert (kept_parameter.name, kept_parameter.style, kept_parameter.explode) == ('fields', 'form', explode)

    def test_a_deep_object_query_parameter_is_kept(self):
        """``deepObject`` is sent in brackets, as Stripe's ``expand`` and ``created`` are."""
        parameter = {
            'name': 'created',
            'in': 'query',
            'style': 'deepObject',
            'explode': True,
            'schema': {'type': 'object'},
        }
        operation = parse_spec(self._operation_spec(parameter)).operations[0]
        assert [(kept.name, kept.style) for kept in operation.parameters] == [('id', 'form'), ('created', 'deepObject')]
        assert operation.unsendable_parameters == []

    @pytest.mark.parametrize('location', ['path', 'header'])
    def test_path_and_header_default_to_simple_which_does_not_explode(self, location):
        """``simple``, the path and header default, has ``explode`` false."""
        parameter = {'name': 'ids', 'in': location, 'required': True, 'schema': {'type': 'array'}}
        kept_parameter = parse_spec(self._operation_spec(parameter)).operations[0].parameters[1]
        assert (kept_parameter.style, kept_parameter.explode) == ('simple', False)

    @pytest.mark.parametrize(
        'parameter',
        [
            _unsendable_parameter('filter', 'spaceDelimited'),
            _unsendable_parameter('filter', 'pipeDelimited'),
            {'name': 'filter', 'in': 'query', 'content': {'application/json': {'schema': {'type': 'object'}}}},
            {'name': 'filter', 'in': 'header', 'content': {'application/json': {'schema': {'type': 'object'}}}},
            {'name': 'filter', 'in': 'cookie', 'schema': {'type': 'string'}},
        ],
    )
    def test_optional_unsendable_parameter_is_left_out(self, parameter):
        """An optional parameter in a style the gateway cannot send is left out, and the operation keeps the rest."""
        operation = parse_spec(self._operation_spec(parameter)).operations[0]
        assert [kept_parameter.name for kept_parameter in operation.parameters] == ['id']
        assert operation.unsendable_parameters == ['filter']

    def test_required_unsendable_parameter_skips_the_operation(self, caplog):
        """A required parameter the gateway cannot send would fail every call, so its operation is skipped by name."""
        raw = combined_spec(
            self._operation_spec(self._unsendable_parameter('created', required=True)),
            self._operation_spec(operation_id='listRefunds', path='/refunds'),
        )
        assert [operation.operation_id for operation in parse_spec(raw).operations] == ['listRefunds']
        assert caplog.messages == [
            'Skipping GET /things: the gateway cannot send its required query parameter created (spaceDelimited)'
        ]

    @pytest.mark.parametrize(
        ('field', 'reason'),
        [({'style': 'label'}, 'label'), ({'style': 'matrix'}, 'matrix'), ({'content': {'text/plain': {}}}, 'content')],
    )
    def test_path_parameter_in_another_style_skips_the_operation(self, caplog, field, reason):
        """A path parameter is always required, so one the gateway can only send as ``simple`` skips the operation."""
        raw = operation_spec(
            method='get',
            path='/things/{id}',
            operation_id='getThing',
            parameters=[{'name': 'id', 'in': 'path', 'required': True, 'schema': {'type': 'string'}, **field}],
        )
        assert parse_spec(raw).operations == []
        assert caplog.messages == [
            f'Skipping GET /things/{{id}}: the gateway cannot send its required path parameter id ({reason})'
        ]

    def test_left_out_parameters_are_reported_once_per_spec(self, caplog):
        """Every optional parameter left out of a spec is counted in one warning, by what stops it."""
        parameters = (
            self._unsendable_parameter('expand'),
            self._unsendable_parameter('created'),
            self._unsendable_parameter('tags', 'pipeDelimited'),
        )
        raw = combined_spec(
            self._operation_spec(*parameters),
            self._operation_spec(*parameters, operation_id='listRefunds', path='/refunds'),
        )
        parse_spec(raw)
        assert caplog.messages == [
            'Left out 6 optional parameters in 2 operations of "Test API", which the gateway cannot send: '
            'spaceDelimited (4), pipeDelimited (2)'
        ]


class TestResponseMedia:
    """Fields the success response declares as ``contentEncoding: base64`` are found in each response at call time."""

    @staticmethod
    def _found(raw: dict, payload: typing.Any, operation_id: str = 'createThing') -> dict[str, str]:
        """Return the media ``operation_id`` finds in ``payload``, as each concrete path's media type."""
        operation = next(
            operation for operation in parse_spec(raw).operations if operation.operation_id == operation_id
        )
        assert operation.response_media is not None
        return {match.path: field.media_type for match, field in operation.response_media.find(payload)}

    def test_nested_and_array_fields_are_found_through_references(self):
        """A field inside each item of an array of a referenced component is found, with its ``contentMediaType``."""
        schemas = {
            'Attachment': {
                'type': 'object',
                'properties': {
                    'content': {'type': 'string', 'contentEncoding': 'base64', 'contentMediaType': 'application/pdf'},
                },
            },
        }
        response = {
            'type': 'object',
            'properties': {
                'signature': {'type': 'string', 'contentEncoding': 'base64', 'contentMediaType': 'image/png'},
                'attachments': {'type': 'array', 'items': component_ref('Attachment')},
            },
        }
        payload = {'signature': 's', 'attachments': [{'content': 'a'}, {'content': 'b'}]}

        assert self._found(operation_spec(response=response, schemas=schemas), payload) == {
            'signature': 'image/png',
            'attachments[0].content': 'application/pdf',
            'attachments[1].content': 'application/pdf',
        }

    def test_missing_media_type_falls_back_to_octet_stream(self):
        """Without ``contentMediaType`` nothing says what the bytes are, so they are an octet stream."""
        response = {'type': 'object', 'properties': {'blob': {'type': 'string', 'contentEncoding': 'base64'}}}

        assert self._found(operation_spec(response=response), {'blob': 'b'}) == {'blob': 'application/octet-stream'}

    def test_combinators_are_searched_at_the_same_value(self):
        """A field declared in an ``allOf`` branch is found in the object it belongs to."""
        response = {
            'allOf': [
                {'type': 'object', 'properties': {'id': {'type': 'integer'}}},
                {'type': 'object', 'properties': {'photo': {'type': 'string', 'contentEncoding': 'base64'}}},
            ],
        }

        assert set(self._found(operation_spec(response=response), {'id': 1, 'photo': 'p'})) == {'photo'}

    def test_recursive_schema_is_followed_as_deep_as_the_response(self):
        """A component that refers back to itself is followed once per level the response actually nests."""
        schemas = {
            'Node': {
                'type': 'object',
                'properties': {
                    'icon': {'type': 'string', 'contentEncoding': 'base64', 'contentMediaType': 'image/svg+xml'},
                    'children': {'type': 'array', 'items': component_ref('Node')},
                },
            },
        }
        payload = {'icon': 'a', 'children': [{'icon': 'b', 'children': [{'icon': 'c'}]}]}

        assert set(self._found(operation_spec(response=component_ref('Node'), schemas=schemas), payload)) == {
            'icon',
            'children[0].icon',
            'children[0].children[0].icon',
        }

    def test_components_that_all_refer_to_each_other_cost_only_the_response(self):
        """A dense recursive group, which nests more paths than could ever be listed, is walked by the response."""
        names = [f'Node{index}' for index in range(30)]
        schemas = {
            name: {
                'type': 'object',
                'properties': {
                    'icon': {'type': 'string', 'contentEncoding': 'base64'},
                    **{other.lower(): component_ref(other) for other in names if other != name},
                },
            }
            for name in names
        }
        payload = {'icon': 'a', 'node1': {'icon': 'b', 'node0': {'icon': 'c'}}}

        assert set(self._found(operation_spec(response=component_ref('Node0'), schemas=schemas), payload)) == {
            'icon',
            'node1.icon',
            'node1.node0.icon',
        }

    def test_keywords_beside_a_reference_replace_the_targets(self):
        """``properties`` beside a reference replace the target's, while what the target alone declares still counts."""
        image = {
            'type': 'object',
            'contentMediaType': 'image/png',
            'properties': {'data': {'type': 'string', 'contentEncoding': 'base64'}},
        }
        album = {'type': 'object', 'properties': {'cover': component_ref('Image')}}
        beside_image = {**component_ref('Image'), 'properties': {'album': component_ref('Album')}}
        raw = operation_spec(response=beside_image, schemas={'Image': image, 'Album': album})
        payload = {'data': 'replaced', 'album': {'cover': {'data': 'd'}}}

        assert set(self._found(raw, payload)) == {'album.cover.data'}

    def test_media_beside_a_reference_merges_with_the_targets(self):
        """A ``contentMediaType`` beside a reference names the type of the base64 its target declares."""
        schemas = {'Blob': {'type': 'string', 'contentEncoding': 'base64'}}
        response = {
            'type': 'object',
            'properties': {'logo': {**component_ref('Blob'), 'contentMediaType': 'image/png'}},
        }

        assert self._found(operation_spec(response=response, schemas=schemas), {'logo': 'l'}) == {'logo': 'image/png'}

    def test_a_reference_to_a_reference_is_followed(self):
        """A component that only refers to another is an alias, so the media of the other is found through it."""
        schemas = {
            'Alias': component_ref('Blob'),
            'Blob': {'type': 'string', 'contentEncoding': 'base64'},
            'Loop': component_ref('Loop'),
        }
        response = {'type': 'object', 'properties': {'file': component_ref('Alias'), 'loop': component_ref('Loop')}}

        assert set(self._found(operation_spec(response=response, schemas=schemas), {'file': 'f', 'loop': 1})) == {
            'file'
        }

    def test_base64_beside_a_reference_takes_the_type_its_aliases_declare(self):
        """The ``contentMediaType`` of a component reached through an alias names the base64 declared beside both."""
        schemas = {'Typed': component_ref('Png'), 'Png': {'type': 'string', 'contentMediaType': 'image/png'}}
        response = {'type': 'object', 'properties': {'logo': {**component_ref('Typed'), 'contentEncoding': 'base64'}}}

        assert self._found(operation_spec(response=response, schemas=schemas), {'logo': 'l'}) == {'logo': 'image/png'}

    def test_a_reference_only_to_an_alias_keeps_nothing(self):
        """A component kept only for the type it names leads nowhere, so a response of it alone has no media."""
        schemas = {
            'Logo': {'type': 'object', 'properties': {'logo': {**component_ref('Typed'), 'contentEncoding': 'base64'}}},
            'Typed': component_ref('Png'),
            'Png': {'type': 'string', 'contentMediaType': 'image/png'},
        }

        assert (
            parse_spec(operation_spec(response=component_ref('Png'), schemas=schemas)).operations[0].response_media
            is None
        )

    def test_an_alias_to_a_value_that_is_not_a_schema_is_ignored(self):
        """A reference that resolves to a list rather than a schema leads nowhere, rather than failing the spec."""
        schemas = {'Alias': component_ref('Broken'), 'Broken': ['not', 'a', 'schema']}
        response = {'type': 'object', 'properties': {'logo': {**component_ref('Alias'), 'contentEncoding': 'base64'}}}

        assert self._found(operation_spec(response=response, schemas=schemas), {'logo': 'l'}) == {
            'logo': 'application/octet-stream'
        }

    def test_a_branch_referring_back_to_a_replaced_component_reads_it_in_full(self):
        """A branch may refer to a component whose branches a reference to it replaced, which is no loop."""
        schemas = {
            'Base': {
                'anyOf': [{'type': 'object', 'properties': {'data': {'type': 'string', 'contentEncoding': 'base64'}}}]
            },
            'Thing': {**component_ref('Base'), 'anyOf': [component_ref('Base')]},
        }

        assert set(self._found(operation_spec(response=component_ref('Thing'), schemas=schemas), {'data': 'd'})) == {
            'data'
        }

    def test_branches_that_meet_again_are_read_once(self):
        """Composed branches that keep reaching the same component by two routes cost one walk, not one per route."""
        levels = 40
        schemas: dict[str, typing.Any] = {
            f'Level{index}': {'allOf': [component_ref(f'Level{index + 1}'), component_ref(f'Level{index + 1}')]}
            for index in range(levels)
        }
        schemas[f'Level{levels}'] = {
            'type': 'object',
            'properties': {'data': {'type': 'string', 'contentEncoding': 'base64'}},
        }

        assert set(self._found(operation_spec(response=component_ref('Level0'), schemas=schemas), {'data': 'd'})) == {
            'data'
        }

    def test_values_come_in_payload_order_once_each(self):
        """Fields come once each in the order the response holds them, whatever order the schema declares."""
        base64 = {'type': 'string', 'contentEncoding': 'base64'}
        response = {
            'type': 'object',
            'properties': {'thumbnail': base64, 'original': base64},
            'allOf': [{'type': 'object', 'properties': {'banner': base64, 'thumbnail': base64}}],
        }
        operation = parse_spec(operation_spec(response=response)).operations[0]
        assert operation.response_media is not None
        payload = {'banner': 'b', 'original': 'o', 'thumbnail': 't'}

        assert [match.path for match, _field in operation.response_media.find(payload)] == [
            'banner',
            'original',
            'thumbnail',
        ]

    def test_values_of_another_shape_are_skipped(self):
        """A value whose shape is not the schema's, such as an object where an array is declared, yields nothing."""
        response = {
            'type': 'object',
            'properties': {'pages': {'type': 'array', 'items': {'type': 'string', 'contentEncoding': 'base64'}}},
        }

        assert self._found(operation_spec(response=response), {'pages': {'0': 'p'}}) == {}
        assert self._found(operation_spec(response=response), ['p']) == {}

    def test_operations_without_media_keep_nothing(self):
        """An operation whose response cannot reach base64 keeps no schema, nor does any in a spec with none at all."""
        schemas = {'Blob': {'type': 'string', 'contentEncoding': 'base64'}, 'Plain': {'type': 'object'}}
        raw = operation_spec(response=component_ref('Plain'), schemas=schemas)
        plain_spec = operation_spec(response={'type': 'object', 'properties': {'data': {'type': 'string'}}})

        assert parse_spec(raw).operations[0].response_media is None
        assert parse_spec(plain_spec).operations[0].response_media is None

    def test_undeclared_base64_is_left_alone(self):
        """Nothing is guessed, so a plain string field is not media, whatever it holds."""
        response = {'type': 'object', 'properties': {'data': {'type': 'string', 'format': 'byte'}}}

        assert parse_spec(operation_spec(response=response)).operations[0].response_media is None

    def test_a_deep_copy_of_the_operation_shares_it(self):
        """Shaping deep-copies each operation, which must not copy the components a whole spec shares."""
        response = {'type': 'object', 'properties': {'blob': {'type': 'string', 'contentEncoding': 'base64'}}}
        operation = parse_spec(operation_spec(response=response)).operations[0]

        assert operation.model_copy(deep=True).response_media is operation.response_media

    def test_status_range_and_integer_keys_are_read(self):
        """A ``2XX`` range, or a status a YAML spec keyed as an integer, still names the success response."""
        schema = {'type': 'object', 'properties': {'blob': {'type': 'string', 'contentEncoding': 'base64'}}}
        for status in ('2XX', 201):
            raw = operation_spec()
            raw['paths']['/things']['post']['responses'] = {
                status: {'description': 'ok', 'content': {'application/json': {'schema': schema}}},
            }
            assert set(self._found(raw, {'blob': 'b'})) == {'blob'}


class TestRelativeServerResolution:
    """Resolution of relative ``servers[].url`` against the spec source URL."""

    @pytest.fixture
    def relative_spec_raw(self):
        """Minimal spec whose server URL is a path-only ``/api/v3``."""
        return {
            'openapi': '3.0.0',
            'info': {'title': 'T', 'version': '1'},
            'servers': [{'url': '/api/v3'}],
            'paths': {},
        }

    def test_resolves_path_against_url_source(self, relative_spec_raw):
        """A relative server URL is resolved against the HTTP source URL."""
        spec = parse_spec(relative_spec_raw, source='https://api.example.com/api/v3/openapi.json')
        assert spec.default_base_url == 'https://api.example.com/api/v3'

    def test_leaves_absolute_url_alone(self):
        """An absolute server URL is preserved regardless of source."""
        raw = {
            'openapi': '3.0.0',
            'info': {'title': 'T', 'version': '1'},
            'servers': [{'url': f'{API_URL}/v1'}],
            'paths': {},
        }
        spec = parse_spec(raw, source='https://other.com/spec.json')
        assert spec.default_base_url == f'{API_URL}/v1'

    def test_no_source_passes_through(self, relative_spec_raw):
        """Without a source URL, a relative server URL is left as-is."""
        spec = parse_spec(relative_spec_raw)
        assert spec.default_base_url == '/api/v3'

    def test_local_file_source_passes_through(self, relative_spec_raw, tmp_path):
        """A local file source does not act as a base for relative server URLs."""
        spec = parse_spec(relative_spec_raw, source=str(tmp_path / 'spec.json'))
        assert spec.default_base_url == '/api/v3'


class TestLoadSpec:
    """File loading for both JSON and YAML spec formats."""

    def test_json_and_yaml_equivalent(self, shop_json_path, shop_yml_path):
        """A ``.json`` and a ``.yml`` file of the same spec load into identical dicts."""
        json_raw = load_spec(shop_json_path)
        yaml_raw = load_spec(shop_yml_path)
        assert json_raw['info']['title'] == 'Shop'
        assert json_raw == yaml_raw

    def test_file_not_found(self, tmp_path):
        """A missing local file surfaces as ``FileNotFoundError``."""
        with pytest.raises(FileNotFoundError):
            load_spec(tmp_path / 'nonexistent.json')

    def test_malformed_json_raises(self, tmp_path):
        """A ``.json`` file with invalid JSON surfaces as ``json.JSONDecodeError``."""
        bad_json = tmp_path / 'bad.json'
        bad_json.write_text('{not valid json')
        with pytest.raises(json.JSONDecodeError):
            load_spec(bad_json)

    def test_yaml_refuses_python_tags(self, tmp_path):
        """A YAML spec is read by a safe loader, so a tag that would build a Python object is refused."""
        hostile = tmp_path / 'hostile.yaml'
        hostile.write_text('openapi: !!python/object/apply:os.getcwd []\n')
        with pytest.raises(yaml.constructor.ConstructorError):
            load_spec(hostile)
