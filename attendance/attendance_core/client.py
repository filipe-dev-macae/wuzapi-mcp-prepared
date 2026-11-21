"""Agent action client; secrets are read from files, never command arguments."""
from contextlib import suppress
import io
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

from .attendance_media import cleanup
from .bridge import private_text
from .cli_runner import redact_log_text
from .connector import endpoint

_SAFE_ERROR_CODES = {
    "unauthorized": "unauthorized",
    "authorization": "unauthorized",
    "too large": "payload_too_large",
    "too_large": "payload_too_large",
    "invalid media": "invalid_media",
    "invalid_media": "invalid_media",
    "media unavailable": "media_unavailable",
    "media_unavailable": "media_unavailable",
    "invalid event": "bad_request",
    "invalid_event": "bad_request",
    "configuration": "configuration_error",
}


def categorize_http_error(status_code, raw_body=b""):
    code = int(status_code or 0)
    if code in {401, 403}:
        category = "unauthorized"
    elif code == 400:
        category = "bad_request"
    elif code == 404:
        category = "not_found"
    elif code == 413:
        category = "payload_too_large"
    elif code == 429:
        category = "rate_limited"
    elif code >= 500:
        category = "upstream_error"
    else:
        category = "http_error"

    if raw_body:
        with suppress(Exception):
            parsed = json.loads(raw_body[:4096].decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                err_key = str(parsed.get("error", "")).strip().lower()
                if err_key in _SAFE_ERROR_CODES:
                    category = _SAFE_ERROR_CODES[err_key]

    safe_category = redact_log_text(category)[:64]
    return {
        "status": "uncertain" if code >= 500 else "error",
        "error": safe_category,
        "http_status": code,
    }


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_backend(request, *, timeout):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    return opener.open(request, timeout=timeout)


def _materialize_from_backend(url, key, ident, media_dir):
    if not re.fullmatch(r"[a-f0-9]{64}", ident):
        raise ValueError("invalid media id")
    req = urllib.request.Request(
        url + "/media/" + ident,
        headers={"Authorization": "Bearer " + key},
        method="GET",
    )
    with _open_backend(req, timeout=45) as response:
        content = response.read(12 * 1024 * 1024 + 1)
    if not content or len(content) > 12 * 1024 * 1024:
        raise ValueError("media too large")
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = 20_000_000
    with Image.open(io.BytesIO(content)) as picture:
        picture.verify()
    directory = Path(media_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    cleanup(directory)
    path = directory / (ident + ".jpg")
    path.write_bytes(content)
    path.chmod(0o600)
    return str(path.resolve())


def main():
    value = json.load(sys.stdin)
    url = endpoint(os.environ["ATTENDANCE_URL"])
    key = private_text(Path(os.environ["ATTENDANCE_KEY_FILE"]))
    request = urllib.request.Request(
        url + "/action",
        data=json.dumps(value).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    try:
        with _open_backend(request, timeout=75) as response:
            result = json.load(response)
        incoming = result.get("latest_incoming") or {}
        if value.get("operation") == "status" and incoming.get("media_status") == "image_ready":
            if os.environ.get("ATTENDANCE_MEDIA_DIR"):
                incoming["media_path"] = _materialize_from_backend(
                    url,
                    key,
                    incoming["media_id"],
                    os.environ["ATTENDANCE_MEDIA_DIR"],
                )
            elif os.environ.get("ATTENDANCE_CONNECTOR_URL"):
                connector = endpoint(os.environ["ATTENDANCE_CONNECTOR_URL"])
                media = urllib.request.Request(
                    connector + "/materialize/" + incoming["media_id"],
                    data=b"",
                    headers={"Authorization": "Bearer " + key},
                    method="POST",
                )
                with _open_backend(media, timeout=45) as response:
                    incoming["media_path"] = json.load(response)["media_path"]
        print(json.dumps(result, ensure_ascii=False))
    except urllib.error.HTTPError as error:
        raw = b""
        with suppress(Exception):
            raw = error.read(4096)
        print(json.dumps(categorize_http_error(error.code, raw), ensure_ascii=False))
        sys.exit(1)
    except (OSError, TimeoutError, ValueError):
        print(json.dumps({"status": "uncertain"}))
        sys.exit(1)


if __name__ == "__main__":
    main()
