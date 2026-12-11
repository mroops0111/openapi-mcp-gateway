import abc
import collections.abc
import dataclasses
import json
import typing
import urllib.parse


@dataclasses.dataclass(frozen=True)
class EncodedPair:
    """One ``name=value`` of a query string or form body, whose value a serializer has already percent-encoded.

    The serializer encodes the value, so a delimiter it adds stays apart from the same character inside the data.
    """

    name: str
    encoded_value: str

    def render(self) -> str:
        """Return the pair as it appears in a query string or form body."""
        return f'{_percent_encode(self.name)}={self.encoded_value}'


class StyleSerializer(abc.ABC):
    """Strategy for how one value becomes ``name=value`` pairs in the ``style`` it declares (OpenAPI 3.1.1 §4.8.12.4).

    A query parameter and a property of a form body take the same styles (§4.8.15.1).
    Each subclass is one ``style``, and ``explode`` picks between the two shapes every style has.
    An empty array or object sends nothing, and neither does a ``None`` item, as RFC 6570 leaves them undefined.
    """

    @abc.abstractmethod
    def pairs(self, name: str, value: typing.Any, *, explode: bool) -> list[EncodedPair]:
        """Return the pairs ``value`` is sent as under the parameter or field ``name``."""


class FormStyleSerializer(StyleSerializer):
    """The ``form`` style, the query default.

    With ``explode``, an array repeats ``name`` for each item, and an object spreads into its own property names.
    Without it, an array becomes one value of comma-separated items, and an object one of alternating names and values.
    Each item is encoded before the join, so a comma inside an item stays apart from the commas between them.
    """

    def pairs(self, name: str, value: typing.Any, *, explode: bool) -> list[EncodedPair]:
        if isinstance(value, list):
            items = [item for item in value if item is not None]
            fields = [(name, item) for item in items]
        elif isinstance(value, dict):
            fields = [(key, item) for key, item in value.items() if item is not None]
            items = [text for field in fields for text in field]
        else:
            return [EncodedPair(name, _encode_item(value))]
        if explode:
            return [EncodedPair(field_name, _encode_item(item)) for field_name, item in fields]
        return [EncodedPair(name, ','.join(_encode_item(item) for item in items))] if items else []


class UndeclaredStyleSerializer(FormStyleSerializer):
    """A key a ``request`` expression adds that no query parameter of the spec declares.

    An array repeats the key as ``form`` does with ``explode``.
    An object is sent whole as JSON under the key, since nothing declares how to spread it,
    and spreading it would lose the key.
    """

    def pairs(self, name: str, value: typing.Any, *, explode: bool) -> list[EncodedPair]:
        if isinstance(value, dict):
            return [EncodedPair(name, _encode_item(value))] if value else []
        return super().pairs(name, value, explode=explode)


class DeepObjectStyleSerializer(StyleSerializer):
    """The ``deepObject`` style, which names each property of an object in brackets after the parameter's name.

    OpenAPI defines it one level deep, for an object of primitive values, and always exploded.
    A nested object or array follows the bracket convention that APIs such as Stripe and Rails read,
    so ``{"a": {"b": 1}, "c": [2]}`` under ``name`` becomes ``name[a][b]=1&name[c][0]=2``.
    A lone value outside any object is sent as it is under ``name``.
    """

    def pairs(self, name: str, value: typing.Any, *, explode: bool) -> list[EncodedPair]:
        if isinstance(value, dict):
            entries = [(f'{name}[{key}]', item) for key, item in value.items()]
        elif isinstance(value, list):
            entries = [(f'{name}[{index}]', item) for index, item in enumerate(value)]
        else:
            return [EncodedPair(name, _encode_item(value))]
        return [
            pair
            for entry_name, item in entries
            if item is not None
            for pair in self.pairs(entry_name, item, explode=explode)
        ]


# The serializer behind each style a query parameter, or a property of a form body's ``encoding``, may declare.
# Both take the same styles (OpenAPI 3.1.1 §4.8.15.1), so both read this one table.
# A new style is a new ``StyleSerializer`` here, and a new entry in ``openapi``'s sendable query styles
# and in the form family's ``field_styles``.
SERIALIZERS_BY_STYLE: dict[str, StyleSerializer] = {
    'form': FormStyleSerializer(),
    'deepObject': DeepObjectStyleSerializer(),
}
# The serializer of a key that declares no style, whose array repeats the key and whose object goes as JSON.
UNDECLARED_STYLE_SERIALIZER: StyleSerializer = UndeclaredStyleSerializer()


@dataclasses.dataclass(frozen=True)
class SpreadPairs:
    """The pairs of several named values, and each object property that would override another name."""

    pairs: list[EncodedPair]
    # Each as ``name.property``, for the caller's error.
    overriding_properties: list[str]


def spread_pairs(
    values: collections.abc.Mapping[str, typing.Any],
    pairs_of: collections.abc.Callable[[str, typing.Any], list[EncodedPair]],
    names: collections.abc.Container[str],
) -> SpreadPairs:
    """Return the pairs ``pairs_of`` makes of each value, keeping track of the names an exploded object takes.

    An exploded ``form`` object spreads into its own property names,
    so a property that lands on one of ``names`` other than its own would override that parameter or field.
    """
    pairs: list[EncodedPair] = []
    overriding_properties: list[str] = []
    for name, value in values.items():
        for pair in pairs_of(name, value):
            if pair.name != name and pair.name in names:
                overriding_properties.append(f'{name}.{pair.name}')
            pairs.append(pair)
    return SpreadPairs(pairs, overriding_properties)


def join_pairs(pairs: typing.Iterable[EncodedPair]) -> str:
    """Join ``pairs`` into a query string, without the leading ``?``, or a form body."""
    return '&'.join(pair.render() for pair in pairs)


def render_simple_style(value: typing.Any, *, explode: bool) -> str | None:
    """Render a path or header value in the ``simple`` style, the default of both locations (OpenAPI 3.1.1 §4.8.12.4).

    An array joins its items with commas whatever ``explode`` says.
    An object joins alternating names and values, or ``name=value`` pairs with ``explode``.
    Each item and name is percent-encoded before the join, so a comma, ``=`` or ``/`` in it is not a delimiter.
    A lone value is returned as it is, for the caller to encode as its location needs.
    A ``None`` item or property is left out, as RFC 6570 leaves it undefined,
    and an array or object with nothing left returns ``None``, since it has no text to send.
    """
    if isinstance(value, list):
        items = [_encode_item(item) for item in value if item is not None]
        return ','.join(items) if items else None
    if isinstance(value, dict):
        fields = [(_percent_encode(str(name)), _encode_item(item)) for name, item in value.items() if item is not None]
        if not fields:
            return None
        if explode:
            return ','.join(f'{name}={item}' for name, item in fields)
        return ','.join(text for field in fields for text in field)
    return render_item(value)


def render_item(value: typing.Any) -> str:
    """Render one parameter item as text, with JSON's ``true`` and ``false`` for booleans.

    The styles leave a value nested inside an array or object undefined, so it is sent as compact JSON.
    """
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(',', ':'))
    return str(value)


def _encode_item(value: typing.Any) -> str:
    """Render one item as percent-encoded text."""
    return _percent_encode(render_item(value))


def _percent_encode(text: str) -> str:
    """Percent-encode every character RFC 3986 does not leave unreserved."""
    return urllib.parse.quote(text, safe='')
