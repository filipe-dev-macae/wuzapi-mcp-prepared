"""Extrai somente rotas ativas e documentação do checkout oficial do WuzAPI."""
import argparse
import json
from pathlib import Path
import re

import yaml

UPSTREAM = "https://github.com/asternic/wuzapi"


_INVITE_URL = re.compile(r"https?://chat\.whatsapp\.com/[A-Za-z0-9_-]+", re.IGNORECASE)
_JID = re.compile(r"\b\d{5,18}@(s\.whatsapp\.net|g\.us|lid)\b", re.IGNORECASE)
_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}", re.IGNORECASE)
_TOKEN = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d ().-]{8,}\d(?!\w)")


def _sanitize_catalog(value):
    """Remove upstream examples and redact identifier-like strings before exposure."""
    if isinstance(value, dict):
        return {
            key: _sanitize_catalog(item)
            for key, item in value.items()
            if str(key).lower() not in {"example", "examples"}
        }
    if isinstance(value, list):
        return [_sanitize_catalog(item) for item in value]
    if isinstance(value, str):
        value = _INVITE_URL.sub("[convite removido]", value)
        value = _JID.sub("[JID de exemplo]", value)
        value = _BEARER.sub("Bearer [credencial removida]", value)
        value = _TOKEN.sub("[credencial removida]", value)
        return _PHONE.sub("[telefone removido]", value)
    return value


def generate(source: Path, commit: str) -> dict:
    routes = (source / "routes.go").read_text()
    spec = yaml.safe_load((source / "static/api/spec.yml").read_text())
    operations = []
    for line in routes.splitlines():
        line = line.strip()
        if line.startswith("//"):
            continue
        match = re.search(r'(s\.router|adminRoutes)\.Handle\("([^"]+)".*\.Methods\("([A-Z]+)"\)', line)
        if not match:
            continue
        router, path, method = match.groups()
        if router == "adminRoutes":
            path = "/admin" + path
        docs = spec.get("paths", {}).get(path, {}).get(method.lower(), {})
        content = docs.get("requestBody", {}).get("content", {})
        operations.append({"method": method, "path": path,
                           "summary": docs.get("summary", "Consulte API.md do WuzAPI para detalhes"),
                           "parameters": docs.get("parameters", []),
                           "body_schema": content.get("application/json", {}).get("schema", {}),
                           "multipart_only": bool(content) and "application/json" not in content})
    if len(operations) < 20:
        raise ValueError("Formato das rotas mudou; catálogo incompleto, atualização bloqueada")
    # Upstream currently mixes OpenAPI 3 paths with Swagger 2 definitions.
    return _sanitize_catalog({"upstream": UPSTREAM, "commit": commit, "operations": operations,
                             "schemas": {**spec.get("definitions", {}), **spec.get("components", {}).get("schemas", {})}})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("commit")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(generate(args.source, args.commit), indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
