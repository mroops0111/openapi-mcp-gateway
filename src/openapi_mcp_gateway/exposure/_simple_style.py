import json
import typing
import urllib.parse


def simple_style_text(value: typing.Any, *, explode: bool) -> str | None:
    """Render a path or header value in the ``simple`` style, the default of both locations (OpenAPI 3.1.1 §4.8.12.4).

    An array joins its items with commas whatever ``explode`` says.
    An object joins alternating names and values, or ``name=value`` pairs with ``explode``.
    Each item and name is percent-encoded before the join, so a comma, ``=`` or ``/`` in it is not a delimiter.
    A lone value is sent as it is, so a path value such as a file path keeps its slashes.
    A ``None`` item or property is left out, as RFC 6570 leaves it undefined,
    and an array or object with nothing left returns ``None``, since it has no text to send.
    """
    if isinstance(value, list):
        items = [_encoded_item(item) for item in value if item is not None]
        return ','.join(items) if items else None
    if isinstance(value, dict):
        fields = [(_percent_encode(str(name)), _encoded_item(item)) for name, item in value.items() if item is not None]
        if not fields:
            return None
        if explode:
            return ','.join(f'{name}={item}' for name, item in fields)
        return ','.join(text for field in fields for text in field)
    return item_text(value)


def item_text(value: typing.Any) -> str:
    """Render one parameter item as text, with JSON's ``true`` and ``false`` for booleans.

    The styles leave a value nested inside an array or object undefined, so it is sent as compact JSON.
    """
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(',', ':'))
    return str(value)


def _encoded_item(value: typing.Any) -> str:
    """Render one array item or object value as percent-encoded text."""
    return _percent_encode(item_text(value))


def _percent_encode(text: str) -> str:
    """Percent-encode every character RFC 3986 does not leave unreserved."""
    return urllib.parse.quote(text, safe='')
