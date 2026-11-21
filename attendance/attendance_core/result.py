"""Stage and validate agent-generated action payloads without copying raw media through model output."""
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.parse import urlsplit
from jsonschema import Draft7Validator, ValidationError

SCHEMAS = json.loads(Path(__file__).with_name("schemas.json").read_text())
CAROUSEL = Draft7Validator({"$ref": "#/definitions/MessageCarousel", "definitions": SCHEMAS})

MAX_RESULT_BYTES = 4 * 1024 * 1024
MAX_META_BYTES = 4096
RESULT_TTL_SECONDS = 86400
LOCAL_CAROUSEL_CATALOG_ID = "studio-demo-concepts"

FORBIDDEN_BODY_KEYS = {
    "Phone",
    "Chat",
    "ChatPhone",
    "SenderPhone",
    "chat_jid",
    "recipient",
    "to",
    "instance_id",
    "Id",
    "action_id",
    "event_id",
    "source_chat",
    "Participant",
}

_LOCAL_HOST_NAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "0.0.0.0",
}
_LOCAL_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".lan",
    ".corp",
    ".localdomain",
)
_DNS_HOST_RE = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z"
)
_TEXT_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_TRAILING_URL_PUNCTUATION = ".,!?;:)]}"

OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "AttendanceActionsResult",
    "type": "object",
    "additionalProperties": False,
    "required": ["actions"],
    "properties": {
        "actions": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["operation", "body"],
                "properties": {
                    "operation": {
                        "type": "string",
                        "enum": ["text", "buttons", "carousel", "local_carousel", "react", "handoff"],
                    },
                    "body": {
                        "type": "object",
                    },
                },
            },
        },
    },
}


def _strict_object(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_carousel_button_output_schema = _strict_object(
    {
        "type": {"type": ["string", "null"], "enum": ["", "reply", "cta_url", "cta_call", None]},
        "title": {"type": "string"},
        "id": {"type": ["string", "null"]},
        "url": {"type": ["string", "null"]},
        "phone_number": {"type": ["string", "null"]},
    }
)
_button_output_schema = _strict_object(
    {
        "type": {"type": ["string", "null"], "enum": ["", "reply", "cta_url", "cta_call", "copy", None]},
        "title": {"type": "string"},
        "id": {"type": ["string", "null"]},
        "url": {"type": ["string", "null"]},
        "phone_number": {"type": ["string", "null"]},
        "copy_code": {"type": ["string", "null"]},
    }
)
_carousel_card_output_schema = _strict_object(
    {
        "Body": {"type": "string"},
        "Image": {"type": "string"},
        "Buttons": {
            "type": "array",
            "minItems": 1,
            "maxItems": 3,
            "items": _carousel_button_output_schema,
        },
    }
)
_action_body_output_schema = _strict_object(
    {
        "Body": {"type": ["string", "null"]},
        "LinkPreview": {"type": ["boolean", "null"]},
        "Buttons": {
            "type": ["array", "null"],
            "minItems": 1,
            "maxItems": 5,
            "items": _button_output_schema,
        },
        "Footer": {"type": ["string", "null"]},
        "Header": {"type": ["string", "null"]},
        "Title": {"type": ["string", "null"]},
        "Image": {"type": ["string", "null"]},
        "Cards": {
            "type": ["array", "null"],
            "minItems": 2,
            "maxItems": 10,
            "items": _carousel_card_output_schema,
        },
        "CatalogId": {
            "type": ["string", "null"],
            "enum": [LOCAL_CAROUSEL_CATALOG_ID, None],
        },
    }
)
_action_output_schema = _strict_object(
    {
        "operation": {"type": "string", "enum": ["text", "buttons", "carousel", "local_carousel", "react", "handoff"]},
        "body": _action_body_output_schema,
    }
)

# The provider's strict schema cannot express an open-ended `body` object.
# This transport superset requires every known field and uses null for fields
# irrelevant to an operation. The parser removes nulls, then validate_actions()
# applies the authoritative operation-specific allowlist and safety checks.
CLI_OUTPUT_SCHEMA = {
    **_strict_object(
        {
            "actions": {
                "type": ["array", "null"],
                "maxItems": 10,
                "items": _action_output_schema,
            },
            "actions_ref": {
                "type": ["string", "null"],
                "pattern": "^[a-f0-9]{32}$",
            },
        }
    ),
}


def write_output_schema(path):
    path = Path(path)
    path.write_text(json.dumps(OUTPUT_SCHEMA, ensure_ascii=False, indent=2), encoding="utf-8")
    path.chmod(0o600)
    return path


def write_cli_output_schema(path):
    path = Path(path)
    path.write_text(json.dumps(CLI_OUTPUT_SCHEMA, ensure_ascii=False, indent=2), encoding="utf-8")
    path.chmod(0o600)
    return path


def _is_disallowed_ip(ip_obj):
    if getattr(ip_obj, "version", None) == 6 and ip_obj.ipv4_mapped is not None:
        if _is_disallowed_ip(ip_obj.ipv4_mapped):
            return True
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def validate_https_url(url, *, allowed_hosts=None):
    if not isinstance(url, str) or not 1 <= len(url) <= 2048:
        raise ValueError("invalid url")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("invalid url characters")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("invalid url") from exc
    if parsed.scheme != "https":
        raise ValueError("https url required")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("url userinfo not allowed")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("invalid url host")
    host = hostname.rstrip(".").lower()
    if not host or host in _LOCAL_HOST_NAMES or host.endswith(_LOCAL_HOST_SUFFIXES):
        raise ValueError("local or loopback url host not allowed")

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_disallowed_ip(ip_obj):
            raise ValueError("private or non-global ip url host not allowed")
        raise ValueError("ip literal url host not allowed")

    last_label = host.rsplit(".", 1)[-1]
    if (
        ":" in host
        or host.isdigit()
        or host.startswith("0x")
        or last_label.isdigit()
        or last_label.startswith("0x")
        or not _DNS_HOST_RE.fullmatch(host)
    ):
        raise ValueError("invalid url host")

    if allowed_hosts is not None:
        if not isinstance(allowed_hosts, (list, tuple, set, frozenset)):
            raise ValueError("invalid allowed_url_hosts configuration")
        normalized_allow = {
            str(item).strip().lower().rstrip(".")
            for item in allowed_hosts
            if isinstance(item, str) and str(item).strip()
        }
        if host not in normalized_allow:
            raise ValueError("url host not in allowed_url_hosts")
    return url


def extract_text_urls(text):
    if not isinstance(text, str):
        return []
    urls = []
    for match in _TEXT_URL_RE.finditer(text):
        url = match.group(0).rstrip(_TRAILING_URL_PUNCTUATION)
        if url:
            urls.append(url)
    return urls


def validate_image_reference(image, *, from_model=False, allowed_hosts=None):
    if not isinstance(image, str) or not image or len(image) > MAX_RESULT_BYTES:
        raise ValueError("invalid image")
    if image.startswith("data:"):
        if from_model:
            raise ValueError("base64 image not allowed in model output")
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in image):
            raise ValueError("invalid data url image")
        if not re.fullmatch(r"data:image/(?:jpeg|png);base64,[A-Za-z0-9+/=]+", image):
            raise ValueError("invalid data url image")
        return image
    return validate_https_url(image, allowed_hosts=allowed_hosts)


def _validate_buttons_body(body, *, from_model=False, allowed_url_hosts=None):
    allowed = {"Body", "Buttons", "Footer", "Image", "Header", "Title"}
    if not set(body).issubset(allowed) or "Body" not in body or "Buttons" not in body:
        raise ValueError("invalid buttons body")
    text = body["Body"]
    if not isinstance(text, str) or not text.strip() or len(text) > 1024:
        raise ValueError("invalid buttons text")
    buttons = body["Buttons"]
    if not isinstance(buttons, list) or not 1 <= len(buttons) <= 5:
        raise ValueError("invalid buttons list")
    for btn in buttons:
        if not isinstance(btn, dict):
            raise ValueError("invalid button item")
        if not set(btn).issubset({"type", "title", "id", "url", "phone_number", "copy_code"}):
            raise ValueError("Additional properties are not allowed in button")
        title = btn.get("title")
        if (
            not isinstance(title, str)
            or not 1 <= len(title.strip()) <= 20
            or len(title) > 20
            or any(ord(c) < 32 or ord(c) == 127 for c in title)
        ):
            raise ValueError("invalid button title")
        btype = btn.get("type", "reply")
        if not isinstance(btype, str) or btype not in {"", "reply", "cta_url", "cta_call", "copy"}:
            raise ValueError("invalid button type")
        effective_type = btype or "reply"
        if effective_type == "cta_url":
            validate_https_url(btn.get("url"), allowed_hosts=allowed_url_hosts)
        elif effective_type == "copy":
            code = btn.get("copy_code")
            if not isinstance(code, str) or not 1 <= len(code) <= 256:
                raise ValueError("invalid button copy_code")
        elif effective_type == "cta_call":
            phone = btn.get("phone_number")
            if not isinstance(phone, str) or not re.fullmatch(r"\+?[0-9]{6,15}", phone):
                raise ValueError("invalid button phone_number")
    if "Footer" in body:
        if not isinstance(body["Footer"], str) or len(body["Footer"]) > 60:
            raise ValueError("invalid buttons footer")
    if "Header" in body:
        if not isinstance(body["Header"], str) or len(body["Header"]) > 60:
            raise ValueError("invalid buttons header")
    if "Title" in body:
        if not isinstance(body["Title"], str) or len(body["Title"]) > 60:
            raise ValueError("invalid buttons title")
    if "Image" in body:
        validate_image_reference(body["Image"], from_model=from_model, allowed_hosts=allowed_url_hosts)


def _validate_carousel_body(body, *, from_model=False, allowed_url_hosts=None):
    try:
        CAROUSEL.validate({**body, "Phone": "validated-by-backend"})
    except ValidationError as error:
        raise ValueError(error.message) from None
    seen_reply_ids = set()
    for card in body.get("Cards", []):
        validate_image_reference(card.get("Image"), from_model=from_model, allowed_hosts=allowed_url_hosts)
        for btn in card.get("Buttons", []):
            title = btn.get("title")
            if (
                not isinstance(title, str)
                or not 1 <= len(title.strip()) <= 20
                or len(title) > 20
                or any(ord(c) < 32 or ord(c) == 127 for c in title)
            ):
                raise ValueError("invalid carousel button title")
            btype = btn.get("type", "reply")
            effective_type = btype or "reply"
            if effective_type == "cta_url":
                if "id" in btn or "phone_number" in btn:
                    raise ValueError("invalid carousel cta_url button")
                validate_https_url(btn.get("url"), allowed_hosts=allowed_url_hosts)
            elif effective_type == "reply":
                if "url" in btn or "phone_number" in btn:
                    raise ValueError("invalid carousel reply button")
                btn_id = btn.get("id")
                if (
                    not isinstance(btn_id, str)
                    or not 1 <= len(btn_id.strip()) <= 200
                    or any(ord(c) < 32 or ord(c) == 127 for c in btn_id)
                ):
                    raise ValueError("invalid carousel reply button id")
                if btn_id in seen_reply_ids:
                    raise ValueError("duplicate carousel reply button id")
                seen_reply_ids.add(btn_id)
            elif effective_type == "cta_call":
                if "id" in btn or "url" in btn:
                    raise ValueError("invalid carousel cta_call button")
                phone = btn.get("phone_number")
                if not isinstance(phone, str) or not re.fullmatch(r"\+?[0-9]{6,15}", phone):
                    raise ValueError("invalid carousel button phone_number")


def validate_actions(value, *, from_model=False, allowed_url_hosts=None):
    if (
        not isinstance(value, dict)
        or set(value) != {"actions"}
        or not isinstance(value["actions"], list)
        or len(value["actions"]) > 10
    ):
        raise ValueError("actions required")
    for action in value["actions"]:
        if (
            not isinstance(action, dict)
            or set(action) != {"operation", "body"}
            or action["operation"] not in {"text", "buttons", "carousel", "local_carousel", "react", "handoff"}
            or not isinstance(action["body"], dict)
        ):
            raise ValueError("invalid action")
        op = action["operation"]
        body = action["body"]
        if set(body) & FORBIDDEN_BODY_KEYS:
            raise ValueError("forbidden destination or identifier in action body")
        if op == "text":
            if not set(body).issubset({"Body", "LinkPreview"}) or "Body" not in body:
                raise ValueError("Additional properties are not allowed in text action")
            if not isinstance(body["Body"], str) or not body["Body"].strip() or len(body["Body"]) > 4096:
                raise ValueError("invalid text body")
            if "LinkPreview" in body and type(body["LinkPreview"]) is not bool:
                raise ValueError("invalid LinkPreview")
            for url in extract_text_urls(body["Body"]):
                validate_https_url(url, allowed_hosts=allowed_url_hosts)
        elif op == "handoff":
            if set(body) != {"Body"} or not isinstance(body["Body"], str) or not body["Body"].strip() or len(body["Body"]) > 4096:
                raise ValueError("invalid handoff body")
        elif op == "react":
            if set(body) != {"Body"} or not isinstance(body["Body"], str) or not body["Body"].strip() or len(body["Body"]) > 32:
                raise ValueError("invalid react body")
        elif op == "buttons":
            _validate_buttons_body(body, from_model=from_model, allowed_url_hosts=allowed_url_hosts)
        elif op == "carousel":
            _validate_carousel_body(body, from_model=from_model, allowed_url_hosts=allowed_url_hosts)
        elif op == "local_carousel":
            if body != {"CatalogId": LOCAL_CAROUSEL_CATALOG_ID}:
                raise ValueError("invalid local carousel request")


def cleanup_results(directory, now=None):
    now = time.time() if now is None else now
    directory = Path(directory)
    if not directory.exists():
        return
    for old in directory.glob("*.json"):
        if not old.is_symlink() and now - old.stat().st_mtime > RESULT_TTL_SECONDS:
            old.unlink(missing_ok=True)


def stage_actions(value, directory, *, job_id=None, now=None, allowed_url_hosts=None):
    now = time.time() if now is None else now
    if not isinstance(job_id, str) or not job_id.strip() or len(job_id.strip()) > 256:
        raise ValueError("job_id required for staged actions")
    job_id = job_id.strip()
    validate_actions(value, from_model=False, allowed_url_hosts=allowed_url_hosts)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    cleanup_results(directory, now=now)
    ident = secrets.token_hex(16)
    path = directory / (ident + ".json")
    meta_path = directory / (ident + ".meta.json")
    raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_RESULT_BYTES:
        raise ValueError("result too large")
    try:
        with path.open("xb") as out:
            path.chmod(0o600)
            out.write(raw)
        meta_raw = json.dumps({"job_id": job_id, "created": float(now)}, ensure_ascii=False).encode("utf-8")
        with meta_path.open("xb") as out:
            meta_path.chmod(0o600)
            out.write(meta_raw)
    except Exception:
        path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        raise
    return ident


def load_staged_actions(
    ident,
    directory,
    *,
    expected_job_id=None,
    require_job_binding=False,
    now=None,
    allowed_url_hosts=None,
):
    now = time.time() if now is None else now
    if not isinstance(ident, str) or not re.fullmatch(r"[a-f0-9]{32}", ident):
        raise ValueError("invalid result reference")
    directory = Path(directory)
    if not directory.exists() or directory.is_symlink():
        raise ValueError("result unavailable")
    cleanup_results(directory, now=now)
    root = directory.resolve()
    path = directory / (ident + ".json")
    if path.is_symlink() or not path.is_file():
        raise ValueError("result unavailable")
    if root not in path.resolve().parents:
        raise ValueError("result path outside directory")
    stat = path.stat()
    if stat.st_size <= 0 or stat.st_size > MAX_RESULT_BYTES:
        raise ValueError("result too large")
    if now - stat.st_mtime > RESULT_TTL_SECONDS:
        raise ValueError("result expired")

    must_bind = require_job_binding or (expected_job_id is not None)
    if must_bind and (not isinstance(expected_job_id, str) or not expected_job_id.strip()):
        raise ValueError("result missing execution binding")

    meta_path = directory / (ident + ".meta.json")
    if not meta_path.exists():
        if must_bind:
            raise ValueError("result missing execution binding")
    else:
        if meta_path.is_symlink() or not meta_path.is_file() or root not in meta_path.resolve().parents:
            raise ValueError("invalid result metadata")
        meta_stat = meta_path.stat()
        if meta_stat.st_size <= 0 or meta_stat.st_size > MAX_META_BYTES:
            raise ValueError("invalid result metadata")
        if now - meta_stat.st_mtime > RESULT_TTL_SECONDS:
            raise ValueError("result metadata expired")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid result metadata") from exc
        if not isinstance(meta, dict):
            raise ValueError("invalid result metadata")
        bound_job = meta.get("job_id")
        created = meta.get("created")
        if not isinstance(bound_job, str) or not bound_job.strip():
            raise ValueError("invalid result metadata")
        if type(created) not in {int, float} or now - float(created) > RESULT_TTL_SECONDS or float(created) - now > 60:
            raise ValueError("result metadata expired")
        if expected_job_id is not None and bound_job != expected_job_id:
            raise ValueError("result bound to another execution")

    value = json.loads(path.read_bytes())
    validate_actions(value, from_model=False, allowed_url_hosts=allowed_url_hosts)
    return value


def main():
    job_id = os.environ.get("ATTENDANCE_JOB_ID", "").strip()
    if not job_id:
        raise ValueError("ATTENDANCE_JOB_ID required")
    directory = Path(os.environ["ATTENDANCE_RESULTS_DIR"])
    allowed_hosts = None
    if "ATTENDANCE_ALLOWED_URL_HOSTS" in os.environ:
        raw_hosts = os.environ["ATTENDANCE_ALLOWED_URL_HOSTS"]
        allowed_hosts = [h.strip() for h in raw_hosts.split(",") if h.strip()]
    value = json.load(sys.stdin)
    ident = stage_actions(value, directory, job_id=job_id, allowed_url_hosts=allowed_hosts)
    print(json.dumps({"actions_ref": ident}))


if __name__ == "__main__":
    main()
