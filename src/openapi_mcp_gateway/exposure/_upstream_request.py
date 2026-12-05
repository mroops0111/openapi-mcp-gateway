import dataclasses
import re
import typing
import urllib.parse

from mcp.types import CallToolResult

from ..openapi import OperationInfo
from ._parameter_serialization import (
    DeepObjectQuerySerializer,
    FormQuerySerializer,
    QueryPair,
    QuerySerializer,
    UndeclaredQuerySerializer,
    encode_query_string,
    item_text,
    simple_style_text,
)
from ._request_body import BodyEncodingError, EncodedBody, RequestBodyPlan
from ._shared import sanitize_name, split_by_location
from ._tool_result import (
    build_body_encoding_error_result,
    build_path_value_error_result,
    build_query_override_error_result,
    build_unplaced_arguments_error_result,
)


# A placeholder of a path template, holding the parameter name between its braces.
_PATH_PLACEHOLDER = re.compile(r'\{([^{}]+)\}')
# What a lone path value keeps unencoded, the slash between segments and what RFC 3986 allows inside one (§3.3),
# so a value such as a file path keeps its slashes.
# Everything else is encoded, so a ``?`` or ``#`` in the value cannot end the path.
_PATH_VALUE_SAFE = "/!$&'()*+,;=:@"
# The segments a client resolves against the ones before them (RFC 3986 §5.2.4),
# so a value holding one would move the request to another endpoint.
_DOT_SEGMENTS = frozenset({'.', '..'})


@dataclasses.dataclass(frozen=True)
class UpstreamArguments:
    """The arguments an upstream request is built from, keyed by spec name, as request shaping hands them over.

    ``path``, ``query``, ``headers`` and ``body`` hold arguments passed through for the parameter each fills.
    ``unlocated`` holds the result of a ``request`` expression, which the builder places by the spec.
    """

    path: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    query: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    headers: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    body: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    unlocated: dict[str, typing.Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class UpstreamRequest:
    """One upstream request, laid out as the spec declares it and ready to send."""

    path: str
    # The encoded query string, without the leading ``?``.
    query_string: str
    headers: dict[str, str]
    # The body in the media type the spec declares, or ``None`` when the request sends none.
    body: EncodedBody | None = None


class UpstreamRequestBuilder:
    """Lay the upstream arguments of one operation out as the request its spec declares.

    It is built from the operation before shaping, since shaping changes what the LLM sees, not what the upstream takes.
    """

    # The serializer behind each query style the parser keeps.
    # A new style is a new ``QuerySerializer`` here and a new entry in ``openapi``'s sendable styles.
    _QUERY_SERIALIZERS_BY_STYLE: typing.ClassVar[dict[str, QuerySerializer]] = {
        'form': FormQuerySerializer(),
        'deepObject': DeepObjectQuerySerializer(),
    }
    # The serializer of every key a request expression adds that no query parameter of the spec declares.
    _UNDECLARED_QUERY_SERIALIZER: typing.ClassVar[QuerySerializer] = UndeclaredQuerySerializer()

    def __init__(self, spec_operation: OperationInfo) -> None:
        self._method = spec_operation.method
        self._path = spec_operation.path
        path_parameters, query_parameters, header_parameters, _ = split_by_location(spec_operation.parameters)
        # Whether each path and each header parameter explodes, by spec name, which shapes an object's ``simple`` text.
        # The two are kept apart, since a path and a header parameter may share a name.
        self._path_explode = {parameter.name: parameter.explode for parameter in path_parameters}
        self._header_explode = {parameter.name: parameter.explode for parameter in header_parameters}
        # The spec's query parameters by spec name, whose style and explode the query string follows.
        self._query_parameters = {parameter.name: parameter for parameter in query_parameters}
        # The names of the path template's placeholders.
        self._placeholder_names = _PATH_PLACEHOLDER.findall(self._path)
        # The spec name of each placeholder and each header and query parameter,
        # under its spec name and its sanitised name, since a ``request`` expression may name it by either.
        self._path_spec_names = _spec_names_by_either_name(self._placeholder_names)
        self._header_spec_names = _spec_names_by_either_name(parameter.name for parameter in header_parameters)
        self._query_spec_names = _spec_names_by_either_name(parameter.name for parameter in query_parameters)
        # Only a method with a body sends one, and the plan lays it out and encodes it as the spec declares.
        self._body_plan = (
            RequestBodyPlan.for_operation(spec_operation) if self._method.lower() in ('post', 'put', 'patch') else None
        )

    def build_request(self, upstream_arguments: UpstreamArguments) -> UpstreamRequest | CallToolResult:
        """Build the request, or the error result of arguments it cannot send.

        A path value is refused when it is missing, empty or holds a dot segment, see ``_build_path``.
        An object property that would override another query parameter is refused too.
        An empty array or object for a header leaves the header out, as one for a query parameter does.
        A ``request`` expression's key that fills no parameter is refused when the body goes whole,
        and so is a body its media type cannot carry.
        """
        located = self._locate(upstream_arguments.unlocated)
        if isinstance(located, CallToolResult):
            return located
        path = self._build_path({**upstream_arguments.path, **located.path})
        if isinstance(path, CallToolResult):
            return path
        query_string = self._encode_query_string({**upstream_arguments.query, **located.query})
        if isinstance(query_string, CallToolResult):
            return query_string
        headers: dict[str, str] = {}
        for name, value in {**upstream_arguments.headers, **located.headers}.items():
            text = simple_style_text(value, explode=self._header_explode.get(name, False))
            if text is not None:
                headers[name] = text
        body = None
        if self._body_plan is not None:
            try:
                body = self._body_plan.encode({**upstream_arguments.body, **located.body})
            except BodyEncodingError as error:
                return build_body_encoding_error_result(str(error))
        return UpstreamRequest(path=path, query_string=query_string, headers=headers, body=body)

    def _locate(self, unlocated: dict[str, typing.Any]) -> UpstreamArguments | CallToolResult:
        """Place a ``request`` expression's result by the spec, dropping ``None`` values.

        A key that names a path-template placeholder, or a header or query parameter,
        by spec or sanitised name, goes there under its spec name.
        Every other key becomes a query parameter for a body-less method (GET, DELETE, HEAD),
        and the body's layout places it otherwise:
        a field of an object body, or the whole body when it names the parameter that holds it.
        A key that a whole body leaves unplaced is refused, rather than dropped or sent somewhere unasked.
        """
        located = UpstreamArguments()
        unplaced: list[str] = []
        for key, value in unlocated.items():
            if value is None:
                continue
            if key in self._path_spec_names:
                located.path[self._path_spec_names[key]] = value
            elif key in self._header_spec_names:
                located.headers[self._header_spec_names[key]] = value
            elif key in self._query_spec_names:
                located.query[self._query_spec_names[key]] = value
            elif self._body_plan is None:
                located.query[key] = value
            elif (body_name := self._body_plan.layout.locate(key)) is not None:
                located.body[body_name] = value
            else:
                unplaced.append(key)
        if unplaced:
            return build_unplaced_arguments_error_result(unplaced)
        return located

    def _build_path(self, path_arguments: dict[str, typing.Any]) -> str | CallToolResult:
        """Fill each placeholder of the path template with its value in the ``simple`` style, all in one pass.

        One pass leaves a value that holds another placeholder's ``{name}`` as it is.
        The error result names each placeholder left without a value,
        each given an empty array or object, which would drop its segment,
        and each holding a ``.`` or ``..`` segment, which would move the request to another endpoint.
        """
        texts: dict[str, str] = {}
        missing_names: list[str] = []
        empty_names: list[str] = []
        dot_segment_names: list[str] = []
        for name in self._placeholder_names:
            if name not in path_arguments:
                missing_names.append(name)
                continue
            text = self._path_text(name, path_arguments[name])
            if text is None:
                empty_names.append(name)
            elif _DOT_SEGMENTS.intersection(text.split('/')):
                dot_segment_names.append(name)
            else:
                texts[name] = text
        if missing_names or empty_names or dot_segment_names:
            return build_path_value_error_result(missing_names, empty_names, dot_segment_names)
        return _PATH_PLACEHOLDER.sub(lambda match: texts[match[1]], self._path)

    def _path_text(self, name: str, value: typing.Any) -> str | None:
        """Render one path value, encoding a lone value but for the characters ``_PATH_VALUE_SAFE`` keeps."""
        if isinstance(value, (list, dict)):
            return simple_style_text(value, explode=self._path_explode.get(name, False))
        return urllib.parse.quote(item_text(value), safe=_PATH_VALUE_SAFE)

    def _encode_query_string(self, query_arguments: dict[str, typing.Any]) -> str | CallToolResult:
        """Encode query arguments keyed by spec name as the query string, without the leading ``?``.

        An exploded object spreads into its own property names,
        so one that names another query parameter is refused rather than allowed to override it.
        """
        query_pairs: list[QueryPair] = []
        overriding_properties: list[str] = []
        for name, value in query_arguments.items():
            for pair in self._query_pairs(name, value):
                if pair.name != name and pair.name in self._query_parameters:
                    overriding_properties.append(f'{name}.{pair.name}')
                query_pairs.append(pair)
        if overriding_properties:
            return build_query_override_error_result(overriding_properties)
        return encode_query_string(query_pairs)

    def _query_pairs(self, name: str, value: typing.Any) -> list[QueryPair]:
        """Return the pairs ``value`` is sent as, in the style and explode of the spec parameter ``name``."""
        parameter = self._query_parameters.get(name)
        if parameter is None:
            # No parameter declares the key, so it takes ``form``'s default, which explodes.
            return self._UNDECLARED_QUERY_SERIALIZER.pairs(name, value, explode=True)
        return self._QUERY_SERIALIZERS_BY_STYLE[parameter.style].pairs(name, value, explode=parameter.explode)


def _spec_names_by_either_name(names: typing.Iterable[str]) -> dict[str, str]:
    """Map each spec name and its sanitised name to the spec name."""
    return {key: name for name in names for key in (sanitize_name(name), name)}
