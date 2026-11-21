"""Resolve a fixed Estúdio Exemplo gallery request from local JPEG assets only."""
import base64
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import unicodedata

from PIL import Image

from .result import LOCAL_CAROUSEL_CATALOG_ID, validate_actions, validate_https_url

SITE_HOST = "portfolio.example.invalid"
SITE_GALLERY_URL = "https://portfolio.example.invalid/#trabalhos"
MAX_CATALOG_BYTES = 64 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 16 * 1024 * 1024
MAX_IMAGE_SIDE = 4096
MAX_IMAGE_PIXELS = 16_000_000

_VISUAL_PHRASE = r"(?:carrossel|carousel|imagens?|fotos?|referencias?\s+visuais?|exemplos?\s+(?:visuais?|de\s+trabalhos?))"
_EXPLICIT_VISUAL_REQUEST = re.compile(
    r"\b(?:quero|queria|gostaria|mostra|mostre|mostrar|manda|mande|mandar|envia|envie|enviar|pode|poderia|consegue)\b"
    r"(?:\s+\w+){0,5}\s+\b"
    + _VISUAL_PHRASE
    + r"\b"
)
_NEGATED_VISUAL_REQUEST = re.compile(
    r"\b(?:nao|nunca|sem)\b.{0,48}\b" + _VISUAL_PHRASE + r"\b"
)


def demo_visual_catalog_request(text, *, config):
    """Return the fixed catalog action only for explicit, enabled demo visual requests."""
    if (
        not isinstance(config, dict)
        or config.get("demo_visual_catalog_fallback_enabled") is not True
        or config.get("agent_id") != "studio-demo"
        or not isinstance(config.get("local_carousel_manifest_file"), str)
        or not config.get("local_carousel_manifest_file")
        or not isinstance(text, str)
        or not text
        or len(text) > 2048
    ):
        return None
    normalized = unicodedata.normalize("NFKD", text.casefold())
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized).strip()
    if (
        not normalized
        or _NEGATED_VISUAL_REQUEST.search(normalized)
        or not _EXPLICIT_VISUAL_REQUEST.search(normalized)
    ):
        return None
    return {
        "actions": [
            {
                "operation": "local_carousel",
                "body": {"CatalogId": LOCAL_CAROUSEL_CATALOG_ID},
            }
        ]
    }


# Captions describe the website's fictional studies, not delivered client work.
_ASSETS = {
    "Exemplo A": (
        "exemplo-a",
        "Exemplo A — identidade visual fictícia. Estudo conceitual; não é trabalho de cliente.",
    ),
    "Exemplo B": (
        "exemplo-b",
        "Exemplo B — campanha visual fictícia. Estudo conceitual; não é trabalho de cliente.",
    ),
    "Exemplo C": (
        "exemplo-c",
        "Exemplo C — design de site fictício. Estudo conceitual; não é trabalho de cliente.",
    ),
    "Exemplo D": (
        "exemplo-d",
        "Exemplo D — interface de app fictícia. Estudo conceitual; não é trabalho de cliente.",
    ),
    "Exemplo E": (
        "exemplo-e",
        "Exemplo E — embalagem fictícia. Estudo conceitual; não é trabalho de cliente.",
    ),
}


def build_demo_studio_carousel(manifest_file, *, allowed_url_hosts):
    """Build and validate the fixed conceptual gallery from a local manifest."""
    normalized_hosts = [
        host.strip().lower().rstrip(".")
        for host in allowed_url_hosts
        if isinstance(host, str) and host.strip()
    ] if isinstance(allowed_url_hosts, (list, tuple)) else []
    if normalized_hosts != [SITE_HOST]:
        raise ValueError("demo carousel requires the exact portfolio.example.invalid host allowlist")

    manifest_path = Path(manifest_file)
    if not manifest_path.is_absolute() or manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("local carousel manifest unavailable")
    if manifest_path.stat().st_size <= 0 or manifest_path.stat().st_size > MAX_CATALOG_BYTES:
        raise ValueError("local carousel manifest too large")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid local carousel manifest") from exc
    if not isinstance(manifest, dict) or manifest.get("source") != "https://portfolio.example.invalid/":
        raise ValueError("invalid demo carousel source")

    entries = manifest.get("assets")
    if not isinstance(entries, list) or len(entries) != len(_ASSETS):
        raise ValueError("invalid demo carousel asset list")
    by_name = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("name") not in _ASSETS or entry["name"] in by_name:
            raise ValueError("invalid demo carousel asset entry")
        by_name[entry["name"]] = entry
    if set(by_name) != set(_ASSETS):
        raise ValueError("incomplete demo carousel asset list")

    profile_dir = manifest_path.parent
    asset_dir = profile_dir / "assets"
    if asset_dir.is_symlink() or not asset_dir.is_dir():
        raise ValueError("local carousel assets unavailable")
    asset_dir_real = asset_dir.resolve()

    cards = []
    total_bytes = 0
    for name, (slug, caption) in _ASSETS.items():
        entry = by_name[name]
        expected_source = f"https://{SITE_HOST}/assets/{slug}.webp"
        if (
            entry.get("local_file") != f"attendance/profiles/studio-demo/assets/{slug}.jpg"
            or entry.get("source_url") != expected_source
            or entry.get("source_format") != "image/webp"
            or entry.get("output_format") != "image/jpeg"
            or entry.get("site_status") != "estudo conceitual fictício; não é trabalho de cliente"
        ):
            raise ValueError("unexpected demo carousel asset metadata")
        validate_https_url(expected_source, allowed_hosts=normalized_hosts)

        image_path = asset_dir / f"{slug}.jpg"
        if image_path.is_symlink() or not image_path.is_file() or image_path.resolve().parent != asset_dir_real:
            raise ValueError("local carousel image unavailable")
        if image_path.stat().st_size <= 0 or image_path.stat().st_size > MAX_IMAGE_BYTES:
            raise ValueError("local carousel image too large")
        data = image_path.read_bytes()
        if not data or len(data) > MAX_IMAGE_BYTES or not data.startswith(b"\xff\xd8\xff"):
            raise ValueError("invalid local JPEG")
        if type(entry.get("bytes")) is not int or entry["bytes"] != len(data):
            raise ValueError("local carousel image size mismatch")
        expected_hash = entry.get("sha256")
        actual_hash = sha256(data).hexdigest()
        if not isinstance(expected_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_hash) or actual_hash != expected_hash:
            raise ValueError("local carousel image digest mismatch")

        try:
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
                if image.format != "JPEG":
                    raise ValueError("local carousel image is not JPEG")
                image.verify()
        except (OSError, Image.DecompressionBombError) as exc:
            raise ValueError("invalid local JPEG image") from exc
        if (
            type(entry.get("width")) is not int
            or type(entry.get("height")) is not int
            or (width, height) != (entry["width"], entry["height"])
            or width > MAX_IMAGE_SIDE
            or height > MAX_IMAGE_SIDE
            or width * height > MAX_IMAGE_PIXELS
        ):
            raise ValueError("invalid local carousel image dimensions")

        total_bytes += len(data)
        if total_bytes > MAX_TOTAL_IMAGE_BYTES:
            raise ValueError("local carousel images exceed total size limit")
        cards.append(
            {
                "Body": caption,
                "Image": "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii"),
                "Buttons": [
                    {"type": "cta_url", "title": "Ver no site", "url": SITE_GALLERY_URL}
                ],
            }
        )

    result = {
        "actions": [
            {
                "operation": "carousel",
                "body": {
                    "Body": "Estudos visuais conceituais do Estúdio Exemplo — ilustrações, não trabalhos de clientes nem serviços entregues.",
                    "Cards": cards,
                },
            }
        ]
    }
    validate_actions(result, allowed_url_hosts=normalized_hosts)
    return result


def resolve_local_carousel_actions(value, *, config):
    """Expand the one fixed catalog ID, only for the configured demo profile."""
    actions = value["actions"]
    local_requests = [action for action in actions if action["operation"] == "local_carousel"]
    if config.get("agent_id") == "studio-demo" and any(
        action["operation"] == "carousel" for action in actions
    ):
        raise ValueError("demo carousels must use the validated local catalog")
    if not local_requests:
        return value
    if len(local_requests) != 1:
        raise ValueError("only one local carousel request is allowed")
    if config.get("agent_id") != "studio-demo":
        raise ValueError("local carousel is restricted to the Estúdio Exemplo profile")
    manifest_file = config.get("local_carousel_manifest_file")
    if not isinstance(manifest_file, str) or not manifest_file:
        raise ValueError("local demo carousel is not configured")

    expanded = []
    for action in actions:
        if action["operation"] == "local_carousel":
            if action["body"] != {"CatalogId": LOCAL_CAROUSEL_CATALOG_ID}:
                raise ValueError("invalid local carousel request")
            expanded.extend(
                build_demo_studio_carousel(
                    manifest_file,
                    allowed_url_hosts=config.get("allowed_url_hosts", []),
                )["actions"]
            )
        else:
            expanded.append(action)
    if len(expanded) > 10:
        raise ValueError("too many actions after local carousel expansion")
    return {"actions": expanded}
