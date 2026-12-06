import abc
import collections.abc
import dataclasses
import json
import typing

from ..openapi import OperationInfo, ParameterInfo, RequestBodyInfo
from ._parameter_serialization import (
    DeepObjectQuerySerializer,
    FormQuerySerializer,
    QueryPair,
    QuerySerializer,
    UndeclaredQuerySerializer,
    encode_query_string,
)
from ._shared import sanitize_name


# The body a ``request`` expression's leftover keys fill on an operation that declares none the gateway can send,
# a JSON object, as before any other media type could be sent.
_UNDECLARED_BODY = RequestBodyInfo(media_type='application/json', encoding='json', layout='properties')


@dataclasses.dataclass(frozen=True)
class EncodedBody:
    """A request body as the bytes sent upstream, and the ``Content-Type`` that names their media type."""

    content: bytes
    media_type: str


class BodyEncodingError(ValueError):
    """A body that cannot be built or sent, such as an array for a form, or a field that would override another."""


class BodyEncoder(abc.ABC):
    """Strategy for how one operation's body value becomes bytes, one subclass per family of media types.

    ``media_type`` is the type the spec declares, sent as the ``Content-Type`` whatever its family,
    so a ``+json`` type keeps its own name.
    ``fields`` are the operation's ``body`` parameters by spec name, which an encoder may read a property's style from.
    """

    def __init__(self, media_type: str, fields: collections.abc.Mapping[str, ParameterInfo]) -> None:
        self._media_type = media_type
        self._fields = fields

    @abc.abstractmethod
    def encode(self, value: typing.Any) -> EncodedBody:
        """Return ``value`` as the body, or raise ``BodyEncodingError`` when the media type cannot carry it."""


class JsonBodyEncoder(BodyEncoder):
    """JSON, for ``application/json`` and every ``+json`` type, encoded byte for byte as httpx encodes ``json=``."""

    def encode(self, value: typing.Any) -> EncodedBody:
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        except ValueError as error:
            raise BodyEncodingError(f'The body cannot be sent as JSON: {error}') from error
        return EncodedBody(text.encode('utf-8'), self._media_type)


class FormBodyEncoder(BodyEncoder):
    """``application/x-www-form-urlencoded``, the ``name=value`` pairs of a query string (OpenAPI 3.1.1 §4.8.15).

    A property whose ``encoding`` declares ``style`` or ``explode`` is sent in its style, ``form`` or ``deepObject``,
    since declaring ``explode`` alone makes the style ``form`` (§4.8.15.1).
    One that declares neither takes the media type's defaults,
    which repeat an array's name for each item and send an object as JSON, as an undeclared query key does.
    An exploded ``form`` object spreads into its own property names,
    so one that names another field is refused rather than allowed to override it.
    """

    # The serializer behind each style a property may declare.
    # A new style is a new ``QuerySerializer`` here and a new entry in the form family's ``field_styles`` in ``openapi``.
    _SERIALIZERS_BY_STYLE: typing.ClassVar[dict[str, QuerySerializer]] = {
        'form': FormQuerySerializer(),
        'deepObject': DeepObjectQuerySerializer(),
    }
    _UNDECLARED_SERIALIZER: typing.ClassVar[QuerySerializer] = UndeclaredQuerySerializer()

    def encode(self, value: typing.Any) -> EncodedBody:
        if not isinstance(value, dict):
            raise BodyEncodingError(f'A {self._media_type} body is an object of fields, not {type(value).__name__}.')
        field_names = {*self._fields, *value}
        pairs: list[QueryPair] = []
        overriding_properties: list[str] = []
        for name, item in value.items():
            if item is None:
                continue
            for pair in self._pairs(name, item):
                if pair.name != name and pair.name in field_names:
                    overriding_properties.append(f'{name}.{pair.name}')
                pairs.append(pair)
        if overriding_properties:
            raise BodyEncodingError(
                'These object properties are sent as form fields of their own, '
                f'and would override the fields they name: {", ".join(overriding_properties)}'
            )
        return EncodedBody(encode_query_string(pairs).encode('ascii'), self._media_type)

    def _pairs(self, name: str, value: typing.Any) -> list[QueryPair]:
        field = self._fields.get(name)
        if field is None or (field.declared_style is None and field.declared_explode is None):
            return self._UNDECLARED_SERIALIZER.pairs(name, value, explode=True)
        return self._SERIALIZERS_BY_STYLE[field.style].pairs(name, value, explode=field.explode)


# The encoder of each ``RequestBodyInfo.encoding`` the parser chooses.
# A new media type is a new ``BodyEncoder`` here and a new family in ``openapi``'s ``_BODY_MEDIA_FAMILIES``.
BODY_ENCODERS: dict[str, type[BodyEncoder]] = {
    'json': JsonBodyEncoder,
    'form': FormBodyEncoder,
}


class BodyLayout(abc.ABC):
    """Strategy for how a tool's ``body`` parameters carry the body, one subclass per ``RequestBodyInfo.layout``."""

    @abc.abstractmethod
    def locate(self, key: str) -> str:
        """Return the ``body`` argument a ``request`` expression's ``key`` fills, by spec name."""

    @abc.abstractmethod
    def value(self, body_arguments: dict[str, typing.Any]) -> typing.Any:
        """Return the body's value from the ``body`` arguments by spec name, or ``None`` to send no body.

        Raise ``BodyEncodingError`` when the arguments cannot form one body.
        """


class PropertiesBodyLayout(BodyLayout):
    """Each property of an object body is a parameter of its own, and every key a ``request`` expression adds is one."""

    def locate(self, key: str) -> str:
        return key

    def value(self, body_arguments: dict[str, typing.Any]) -> typing.Any:
        return body_arguments or None


class WholeBodyLayout(BodyLayout):
    """One parameter holds the whole body, for a body with no properties to split, such as an array.

    A ``request`` expression fills it under the parameter's name, spec or sanitised.
    One that gives other keys instead makes an object of them, as every body was before a body could go whole,
    so an expression written for a ``oneOf`` or free-form object body keeps working.
    Giving both is refused, since either alone would drop the other.
    """

    def __init__(self, parameter: str) -> None:
        self._parameter = parameter
        self._names = frozenset({parameter, sanitize_name(parameter)})

    def locate(self, key: str) -> str:
        return self._parameter if key in self._names else key

    def value(self, body_arguments: dict[str, typing.Any]) -> typing.Any:
        if self._parameter not in body_arguments:
            return body_arguments or None
        others = [key for key in body_arguments if key != self._parameter]
        if others:
            raise BodyEncodingError(
                f'The whole body goes under "{self._parameter}", so these keys beside it '
                f'would be dropped: {", ".join(others)}'
            )
        return body_arguments[self._parameter]


@dataclasses.dataclass(frozen=True)
class RequestBodyPlan:
    """How one operation sends its body, the layout its parameters carry it in and the encoder of its media type."""

    layout: BodyLayout
    encoder: BodyEncoder

    @classmethod
    def for_operation(cls, operation: OperationInfo) -> typing.Self:
        """The plan of ``operation``'s body, or a JSON object of a ``request`` expression's keys where it declares none."""
        request_body = operation.request_body or _UNDECLARED_BODY
        fields = {parameter.name: parameter for parameter in operation.parameters if parameter.location == 'body'}
        layout = (
            WholeBodyLayout(request_body.parameter)
            if request_body.layout == 'whole' and request_body.parameter is not None
            else PropertiesBodyLayout()
        )
        return cls(layout, BODY_ENCODERS[request_body.encoding](request_body.media_type, fields))

    def encode(self, body_arguments: dict[str, typing.Any]) -> EncodedBody | None:
        """The body to send from the ``body`` arguments, or ``None`` when there is none.

        Raise ``BodyEncodingError`` when the arguments cannot form a body its media type carries.
        """
        value = self.layout.value(body_arguments)
        return None if value is None else self.encoder.encode(value)
