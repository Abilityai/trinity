"""Image optimization utilities for avatar generation."""

import io

from PIL import Image, UnidentifiedImageError

#: AVATAR-004: the caps an owner-uploaded avatar must fit — the same numbers the
#: bundled-template path uses (`services.agent_service.crud`).
AVATAR_UPLOAD_MAX_BYTES = 2 * 1024 * 1024
AVATAR_UPLOAD_MAX_PIXELS = 4096 * 4096
#: Formats a person may upload. Animated and vector formats are out: the store
#: holds one still frame.
AVATAR_UPLOAD_FORMATS = frozenset({"PNG", "JPEG", "WEBP"})


class AvatarImageRejected(ValueError):
    """An uploaded avatar the platform refuses. `too_large` separates the size
    refusals (file or canvas) from "not an image we accept"; the router maps
    the two to HTTP statuses."""

    def __init__(self, message: str, *, too_large: bool = False):
        super().__init__(message)
        self.too_large = too_large


def optimize_avatar(image_bytes: bytes, max_size: int = 512) -> bytes:
    """Resize and convert avatar image to WebP.

    Takes raw image bytes (typically PNG from Gemini at ~1024x1024),
    resizes to fit within max_size x max_size preserving aspect ratio,
    and returns WebP-encoded bytes at quality=85.

    Args:
        image_bytes: Raw image data (PNG, JPEG, etc.)
        max_size: Maximum width/height in pixels (default 512)

    Returns:
        WebP-encoded image bytes
    """
    img = Image.open(io.BytesIO(image_bytes))
    img.thumbnail((max_size, max_size), Image.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=85)
    return buf.getvalue()


def validate_uploaded_avatar(data: bytes) -> None:
    """Refuse an uploaded avatar the platform will not decode (AVATAR-004).

    Checks the file size and the format and canvas the header declares, without
    decoding any pixels, so a small file declaring a gigapixel image is refused
    rather than inflated. The caller then re-encodes through `optimize_avatar`:
    the avatar route is unauthenticated, so uploaded bytes are never stored as
    sent. Raises `AvatarImageRejected`.
    """
    if len(data) > AVATAR_UPLOAD_MAX_BYTES:
        raise AvatarImageRejected(
            f"Image is larger than {AVATAR_UPLOAD_MAX_BYTES // (1024 * 1024)} MB", too_large=True
        )
    try:
        # Lazy open: reads the header only.
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format
            width, height = img.size
    except Image.DecompressionBombError:
        raise AvatarImageRejected("Image dimensions are too large (max 4096x4096)", too_large=True)
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        raise AvatarImageRejected("File is not a PNG, JPEG or WebP image")
    if fmt not in AVATAR_UPLOAD_FORMATS:
        raise AvatarImageRejected("File is not a PNG, JPEG or WebP image")
    if width * height > AVATAR_UPLOAD_MAX_PIXELS:
        raise AvatarImageRejected("Image dimensions are too large (max 4096x4096)", too_large=True)
