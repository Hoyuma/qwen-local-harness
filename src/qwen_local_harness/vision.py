"""Inline images only. No server-side URL fetching, file references or animated inputs."""
import base64
import io

from PIL import Image

from .workspace import Files

LIMIT = 4 * 1024 * 1024
TYPES = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP", "image/gif": "GIF"}


class ImageFiles(Files):
    suffixes = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def inline_url(raw, mime):
    if not 0 < len(raw) <= LIMIT or mime not in TYPES:
        raise ValueError("invalid_image")
    try:
        with Image.open(io.BytesIO(raw), formats=[TYPES[mime]]) as im:
            if im.width * im.height > 16_000_000 or getattr(im, "is_animated", False):
                raise ValueError("invalid_image")
            im.load()
            # Some llama.cpp builds only decode PNG and JPEG reliably.
            if mime in ("image/webp", "image/gif"):
                buf = io.BytesIO()
                im.convert("RGBA").save(buf, format="PNG", compress_level=1)
                raw, mime = buf.getvalue(), "image/png"
                if len(raw) > LIMIT:
                    raise ValueError("invalid_image")
    except Exception:
        raise ValueError("invalid_image") from None
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def workspace_url(root, name):
    path = ImageFiles(root).path(name)
    if not path.is_file():
        raise ValueError("invalid_image")
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    mime = "image/" + path.suffix[1:].lower().replace("jpg", "jpeg")
    return inline_url(raw, mime)


def for_count(messages):
    """Validate and normalize inline URLs in place. Return text for token counting and image count."""
    out = []
    count = 0
    for message in messages:
        parts = message.get("content")
        if not isinstance(parts, list):
            out.append(message)
            continue
        if message["role"] != "user" or not 1 <= len(parts) <= 12:
            raise ValueError("invalid_image")
        texts = []
        for part in parts:
            if not isinstance(part, dict):
                raise ValueError("invalid_image")
            if part.get("type") == "text" and set(part) == {"type","text"} and isinstance(part["text"], str):
                texts.append(part["text"])
                continue
            image = part.get("image_url")
            if (part.get("type") != "image_url" or set(part) != {"type","image_url"} or
                    not isinstance(image,dict) or set(image) != {"url"} or not isinstance(image["url"],str)):
                raise ValueError("invalid_image")
            count += 1
            header, _, encoded = image["url"].partition(",")
            if count > 4 or len(encoded) > 4 * ((LIMIT + 2) // 3) or not header.startswith("data:") or not header.endswith(";base64"):
                raise ValueError("invalid_image")
            image["url"] = inline_url(base64.b64decode(encoded, validate=True), header[5:-7])
        out.append({"role":"user","content":"\n".join(texts)})
    return out, count
