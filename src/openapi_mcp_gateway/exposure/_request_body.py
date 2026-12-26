import abc
import collections.abc
import dataclasses
import json
import typing

from ..openapi import OperationInfo, ParameterInfo, RequestBodyInfo, UnsendableRequestBodyInfo
from ._parameter_serialization import (
    SERIALIZERS_BY_STYLE,
    UNDECLARED_STYLE_SERIALIZER,
    EncodedPair,
    join_pairs,
    spread_pairs,
)
from ._shared import sanitize_name
from ._upstream_http import UpstreamRequestBody


# The body a ``request`` expression's leftover keys fill on an operation that declares none,
# a JSON object, as before any other media type could be sent.
_UNDECLARED_REQUEST_BODY = RequestBodyInfo(media_type='application/json', encoding='json', layout='per_property')


class RequestBodyError(ValueError):
    """A body that cannot be built or sent, such as an array for a form, or a field that would override another."""


class RequestBodyEncoder(abc.ABC):
    """Strategy for how one operation's body value becomes bytes, one subclass per family of media types.

    ``media_type`` is the type the spec declares, sent as the ``Content-Type`` whatever its family,
    so a ``+json`` type keeps its own name.
    ``fields`` are the operation's ``body`` parameters by spec name, which an encoder may read a property's style from.
    """

    def __init__(self, media_type: str, fields: collections.abc.Mapping[str, ParameterInfo]) -> None:
        self._media_type = media_type
        self._fields = fields

    @abc.abstractmethod
    def encode(self, value: typing.Any) -> UpstreamRequestBody:
        """Return ``value`` as the body, or raise ``RequestBodyError`` when the media type cannot carry it."""


class JsonRequestBodyEncoder(RequestBodyEncoder):
    """JSON, for ``application/json`` and every ``+json`` type, encoded byte for byte as httpx encodes ``json=``."""

    def encode(self, value: typing.Any) -> UpstreamRequestBody:
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        except ValueError as error:
            raise RequestBodyError(f'The body cannot be sent as JSON: {error}') from error
        return UpstreamRequestBody(text.encode('utf-8'), self._media_type)


class FormRequestBodyEncoder(RequestBodyEncoder):
    """``application/x-www-form-urlencoded``, the ``name=value`` pairs of a query string (OpenAPI 3.1.1 §4.8.15).

    A property whose ``encoding`` declares ``style`` or ``explode`` is sent in its style, ``form`` or ``deepObject``,
    since declaring ``explode`` alone makes the style ``form`` (§4.8.15.1).
    One that declares neither takes the media type's defaults,
    which repeat an array's name for each item and send an object as JSON, as an undeclared query key does.
    An exploded ``form`` object spreads into its own property names,
    so one that names another field is refused rather than allowed to override it.
    """

    def encode(self, value: typing.Any) -> UpstreamRequestBody:
        if not isinstance(value, dict):
            raise RequestBodyError(f'A {self._media_type} body is an object of fields, not {type(value).__name__}.')
        fields = {name: item for name, item in value.items() if item is not None}
        spread = spread_pairs(fields, self._pairs, {*self._fields, *value})
        if spread.overriding_properties:
            raise RequestBodyError(
                'These object properties are sent as form fields of their own, '
                f'and would override the fields they name: {", ".join(spread.overriding_properties)}'
            )
        return UpstreamRequestBody(join_pairs(spread.pairs).encode('ascii'), self._media_type)

    def _pairs(self, name: str, value: typing.Any) -> list[EncodedPair]:
        field = self._fields.get(name)
        if field is None or (field.declared_style is None and field.declared_explode is None):
            return UNDECLARED_STYLE_SERIALIZER.pairs(name, value, explode=True)
        return SERIALIZERS_BY_STYLE[field.style].pairs(name, value, explode=field.explode)


# The encoder of each ``RequestBodyInfo.encoding`` the parser chooses.
# A new media type is a new ``RequestBodyEncoder`` here and a new family in ``openapi``'s ``_REQUEST_BODY_MEDIA_FAMILIES``.
REQUEST_BODY_ENCODERS: dict[str, type[RequestBodyEncoder]] = {
    'json': JsonRequestBodyEncoder,
    'form': FormRequestBodyEncoder,
}


class RequestBodyLayout(abc.ABC):
    """Strategy for how a tool's ``body`` parameters carry the body, one subclass per ``RequestBodyInfo.layout``."""

    @classmethod
    @abc.abstractmethod
    def for_request_body(cls, request_body: RequestBodyInfo) -> typing.Self:
        """The layout of ``request_body``, whose ``layout`` names this class in ``REQUEST_BODY_LAYOUTS``."""

    @abc.abstractmethod
    def locate(self, key: str) -> str:
        """Return the ``body`` argument a ``request`` expression's ``key`` fills, by spec name."""

    @abc.abstractmethod
    def value(self, body_arguments: dict[str, typing.Any]) -> typing.Any:
        """Return the body's value from the ``body`` arguments by spec name, or ``None`` to send no body.

        Raise ``RequestBodyError`` when the arguments cannot form one body.
        """


class PerPropertyRequestBodyLayout(RequestBodyLayout):
    """Each property of an object body is a parameter of its own, and every key a ``request`` expression adds is one."""

    @classmethod
    def for_request_body(cls, request_body: RequestBodyInfo) -> typing.Self:
        return cls()

    def locate(self, key: str) -> str:
        return key

    def value(self, body_arguments: dict[str, typing.Any]) -> typing.Any:
        return body_arguments or None


class SingleParameterRequestBodyLayout(RequestBodyLayout):
    """One parameter holds the body, for a body with no properties to split, such as an array.

    A ``request`` expression fills it under the parameter's name, spec or sanitized.
    One that gives other keys instead makes an object of them, as every body was before one parameter could hold it,
    so an expression written for a ``oneOf`` or free-form object body keeps working.
    Giving both is refused, since either alone would drop the other.
    """

    def __init__(self, parameter: str) -> None:
        self._parameter = parameter
        self._names = frozenset({parameter, sanitize_name(parameter)})

    @classmethod
    def for_request_body(cls, request_body: RequestBodyInfo) -> typing.Self:
        if request_body.parameter is None:
            raise ValueError('A single-parameter body names the parameter that holds it.')
        return cls(request_body.parameter)

    def locate(self, key: str) -> str:
        return self._parameter if key in self._names else key

    def value(self, body_arguments: dict[str, typing.Any]) -> typing.Any:
        if self._parameter not in body_arguments:
            return body_arguments or None
        others = [key for key in body_arguments if key != self._parameter]
        if others:
            raise RequestBodyError(
                f'The body is the one parameter "{self._parameter}", so these keys beside it '
                f'would be dropped: {", ".join(others)}'
            )
        return body_arguments[self._parameter]


# The layout of each ``RequestBodyInfo.layout`` the parser chooses.
# A new way to carry a body is a new ``RequestBodyLayout`` here and a new ``layout`` value in ``openapi``.
REQUEST_BODY_LAYOUTS: dict[str, type[RequestBodyLayout]] = {
    'per_property': PerPropertyRequestBodyLayout,
    'single_parameter': SingleParameterRequestBodyLayout,
}


class RequestBodyPlan(abc.ABC):
    """How one operation sends its body, one subclass per kind of body ``OperationInfo.request_body`` holds."""

    @staticmethod
    def for_operation(operation: OperationInfo) -> 'RequestBodyPlan':
        """The plan of ``operation``'s body, or a JSON object of a ``request`` expression's keys where it declares none."""
        request_body = operation.request_body
        match request_body:
            case RequestBodyInfo() | None:
                fields = {
                    parameter.name: parameter for parameter in operation.parameters if parameter.location == 'body'
                }
                return SendableRequestBodyPlan.for_request_body(request_body or _UNDECLARED_REQUEST_BODY, fields)
            case UnsendableRequestBodyInfo():
                return UnsendableRequestBodyPlan(request_body)
            case _:
                typing.assert_never(request_body)

    @abc.abstractmethod
    def locate(self, key: str) -> str:
        """Return the ``body`` argument a ``request`` expression's ``key`` fills, by spec name."""

    @abc.abstractmethod
    def encode(self, body_arguments: dict[str, typing.Any]) -> UpstreamRequestBody | None:
        """The body to send from the ``body`` arguments, or ``None`` when there is none.

        Raise ``RequestBodyError`` when the arguments cannot form a body the operation can send.
        """


@dataclasses.dataclass(frozen=True)
class SendableRequestBodyPlan(RequestBodyPlan):
    """A body the gateway sends, the layout its parameters carry it in and the encoder of its media type."""

    layout: RequestBodyLayout
    encoder: RequestBodyEncoder

    @classmethod
    def for_request_body(
        cls, request_body: RequestBodyInfo, fields: collections.abc.Mapping[str, ParameterInfo]
    ) -> typing.Self:
        """The plan of ``request_body``, whose ``fields`` are the operation's ``body`` parameters by spec name."""
        layout = REQUEST_BODY_LAYOUTS[request_body.layout].for_request_body(request_body)
        return cls(layout, REQUEST_BODY_ENCODERS[request_body.encoding](request_body.media_type, fields))

    def locate(self, key: str) -> str:
        return self.layout.locate(key)

    def encode(self, body_arguments: dict[str, typing.Any]) -> UpstreamRequestBody | None:
        value = self.layout.value(body_arguments)
        return None if value is None else self.encoder.encode(value)


@dataclasses.dataclass(frozen=True)
class UnsendableRequestBodyPlan(RequestBodyPlan):
    """A body the operation declares that the gateway cannot send, so a call goes out with none.

    Any ``body`` argument is refused rather than sent in a media type the upstream never declared.
    """

    request_body: UnsendableRequestBodyInfo

    def locate(self, key: str) -> str:
        return key

    def encode(self, body_arguments: dict[str, typing.Any]) -> UpstreamRequestBody | None:
        if not body_arguments:
            return None
        raise RequestBodyError(
            f'The operation declares a request body the gateway cannot send ({self.request_body.reason}), '
            f'so these body keys cannot be sent: {", ".join(body_arguments)}'
        )
