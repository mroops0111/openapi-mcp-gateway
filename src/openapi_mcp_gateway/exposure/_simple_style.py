import json
import typing


def simple_style_text(value: typing.Any, *, explode: bool) -> str:
    """Render a path or header value in the ``simple`` style, the default of both locations (OpenAPI 3.1.1 §4.8.12.4).

    An array joins its items with commas whatever ``explode`` says.
    An object joins alternating names and values, or ``name=value`` pairs with ``explode``.
    A ``None`` item or property is left out, as RFC 6570 leaves it undefined.
    The text is not percent-encoded, so a path value such as a file path keeps its slashes.
    """
    if isinstance(value, list):
        return ','.join(item_text(item) for item in value if item is not None)
    if isinstance(value, dict):
        fields = [(name, item) for name, item in value.items() if item is not None]
        if explode:
            return ','.join(f'{name}={item_text(item)}' for name, item in fields)
        return ','.join(text for name, item in fields for text in (name, item_text(item)))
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
