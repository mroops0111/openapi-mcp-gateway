import dataclasses


@dataclasses.dataclass(frozen=True)
class EncodedBody:
    """A request body as the bytes sent upstream, and the ``Content-Type`` that names their media type."""

    content: bytes
    media_type: str
