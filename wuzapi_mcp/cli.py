"""Cliente CLI direto do servidor MCP WuzAPI via FastMCP Streamable HTTP."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any
from urllib.parse import urlsplit

from fastmcp import Client
from fastmcp.client.client import CallToolResult
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
import httpx2 as httpx
from mcp import MCPError
from mcp.types import REQUEST_TIMEOUT, Tool
from pydantic_core import to_jsonable_python

from .backend import redact

DEFAULT_MCP_URL = "http://127.0.0.1:8082/mcp"
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 300.0
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
BEARER_TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/-]+=*")
MAX_KEY_FILE_BYTES = 4096


def _scrub_secret(value: Any, secret: str) -> Any:
    if isinstance(value, dict):
        return {
            name.replace(secret, "[REDACTED]"): _scrub_secret(item, secret)
            for name, item in value.items()
        }
    if isinstance(value, list):
        return [_scrub_secret(item, secret) for item in value]
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    if isinstance(value, int) and secret.isdecimal() and secret in str(value):
        return "[REDACTED]"
    return value


def validate_mcp_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL do servidor MCP é obrigatória")
    if "\\" in url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        raise ValueError("URL do servidor MCP contém caracteres inválidos")
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise ValueError("URL do servidor MCP inválida") from None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("URL do servidor MCP deve ser HTTP(S) absoluta com host válido")
    if "@" in parsed.netloc or "?" in url or "#" in url:
        raise ValueError(
            "URL do servidor MCP não pode conter credenciais, query string ou fragmento"
        )
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError("Porta inválida na URL do servidor MCP") from None
    if parsed.scheme == "http" and parsed.hostname.lower() not in LOOPBACK_HOSTS:
        raise ValueError("HTTP sem TLS só é permitido em loopback")
    if parsed.path != "/mcp":
        raise ValueError("URL do servidor MCP deve apontar exatamente para o caminho /mcp")
    return parsed.geturl()


def validate_timeout(timeout: float) -> float:
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        raise ValueError("Timeout deve ser um número válido em segundos") from None
    if not math.isfinite(value) or not (0 < value <= MAX_TIMEOUT):
        raise ValueError(f"Timeout deve estar entre 0 e {int(MAX_TIMEOUT)} segundos")
    return value


def load_api_key(path: Path) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            mode = os.fstat(fd).st_mode
            if not stat.S_ISREG(mode):
                raise ValueError("Caminho de chave deve ser um arquivo regular")
            if mode & 0o077:
                raise ValueError("Arquivo de chave deve ter permissão 600 ou mais restritiva")
            raw = os.read(fd, MAX_KEY_FILE_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        raise ValueError("Não foi possível ler o arquivo de chave privado") from None
    if len(raw) > MAX_KEY_FILE_BYTES:
        raise ValueError("Arquivo de chave MCP excede o tamanho permitido")
    try:
        key = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ValueError("Arquivo de chave com codificação inválida") from None
    if not key:
        raise ValueError("Arquivo de chave MCP está vazio")
    if not BEARER_TOKEN_RE.fullmatch(key):
        raise ValueError("Arquivo de chave MCP contém formato inválido")
    if len(key) < 32 or len(key) > 512:
        raise ValueError("Comprimento da chave MCP inválido")
    return key


def _parse_finite_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("Número JSON não representável")
    return value


def _load_json(raw: str) -> Any:
    return json.loads(raw, parse_float=_parse_finite_float, parse_constant=_parse_finite_float)


def parse_tool_args(raw: str | None) -> dict[str, Any]:
    if raw is None:
        return {}
    try:
        parsed = _load_json(raw)
    except (ValueError, RecursionError):
        raise ValueError("Argumentos da ferramenta devem ser um JSON válido") from None
    if not isinstance(parsed, dict):
        raise ValueError("Argumentos da ferramenta devem ser um objeto JSON")
    return parsed


def validate_tool_name(name: str) -> str:
    if not isinstance(name, str) or not TOOL_NAME_RE.fullmatch(name):
        raise ValueError("Nome de ferramenta MCP inválido")
    return name


def _default_http_client_factory(
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
    **kwargs: Any,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers=headers,
        timeout=timeout or httpx.Timeout(DEFAULT_TIMEOUT, read=MAX_TIMEOUT),
        auth=auth,
        follow_redirects=False,
        max_redirects=0,  # O SDK MCP também tem sua própria lógica de redirecionamento.
        trust_env=False,
    )


def build_transport(
    url: str,
    key: str,
    httpx_client_factory: Any = None,
    on_http_error: Any = None,
) -> StreamableHttpTransport:
    base_factory = httpx_client_factory or _default_http_client_factory

    def wrapped_factory(**kwargs: Any) -> httpx.AsyncClient:
        client = base_factory(**kwargs)
        if on_http_error is not None:
            async def _record_status(response: httpx.Response) -> None:
                if response.request.method == "POST" and response.status_code >= 300:
                    on_http_error(response.status_code)

            client.event_hooks.setdefault("response", []).append(_record_status)
        return client

    return StreamableHttpTransport(
        url=url,
        auth=key,
        httpx_client_factory=wrapped_factory,
    )


def serialize_tool(tool: Tool) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": tool.name,
        "description": tool.description or "",
        "inputSchema": tool.input_schema,
    }
    if tool.output_schema is not None:
        item["outputSchema"] = tool.output_schema
    if tool.annotations is not None:
        dumped = tool.annotations.model_dump(mode="json", by_alias=True, exclude_none=True)
        if dumped:
            item["annotations"] = dumped
    return item


def serialize_call_result(result: CallToolResult) -> Any:
    if result.data is not None:
        return to_jsonable_python(result.data)
    if result.structured_content is not None:
        return result.structured_content
    blocks = [
        block.model_dump(mode="json", by_alias=True, exclude_none=True)
        for block in result.content
    ]
    if (
        len(blocks) == 1
        and isinstance(blocks[0], dict)
        and blocks[0].get("type") == "text"
        and isinstance(blocks[0].get("text"), str)
    ):
        text = blocks[0]["text"]
        try:
            return _load_json(text)
        except (ValueError, RecursionError):
            return text
    return blocks


def _unwrap_exception(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    if isinstance(exc, RuntimeError) and exc.__cause__ is not None:
        return _unwrap_exception(exc.__cause__)
    return exc


def _format_error(
    exc: Exception,
    secret: str,
    http_status: int | None = None,
) -> str:
    root = _unwrap_exception(exc)
    status = http_status
    if isinstance(root, httpx.HTTPStatusError):
        status = root.response.status_code
    if isinstance(root, (httpx.TimeoutException, TimeoutError)) or (
        isinstance(root, MCPError) and root.code == REQUEST_TIMEOUT
    ):
        return "Timeout ao comunicar com o servidor MCP. Resultado pode estar incerto. Confira o estado antes de repetir um envio."
    if status is not None:
        if status in {401, 403}:
            return f"Erro HTTP {status} do servidor MCP: acesso não autorizado."
        return f"Erro HTTP {status} do servidor MCP."
    if isinstance(root, ToolError):
        return _scrub_secret(f"Erro na ferramenta MCP: {root}", secret)
    if isinstance(root, MCPError):
        return f"Erro de protocolo MCP (código {root.code})."
    if isinstance(root, httpx.RequestError):
        return f"Falha de conexão com o servidor MCP ({type(root).__name__})."
    return "Falha ao processar a resposta do servidor MCP."


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        super().error("Argumentos inválidos. Consulte --help para ver o uso.")


def _common_parser(*, suppress_defaults: bool) -> argparse.ArgumentParser:
    default: Any = argparse.SUPPRESS if suppress_defaults else None
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--url",
        default=default,
        help=f"Endpoint MCP Streamable HTTP (padrão: WUZAPI_MCP_URL ou {DEFAULT_MCP_URL})",
    )
    common.add_argument(
        "--key-file",
        "-k",
        default=default,
        help="Arquivo privado (permissão 600) com a Bearer API key do MCP (ou WUZAPI_MCP_KEY_FILE)",
    )
    common.add_argument(
        "--timeout",
        default=default,
        help=f"Timeout em segundos (padrão: WUZAPI_MCP_TIMEOUT ou {int(DEFAULT_TIMEOUT)})",
    )
    common.add_argument(
        "--compact",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Emite JSON compacto em uma única linha",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    root_common = _common_parser(suppress_defaults=False)
    sub_common = _common_parser(suppress_defaults=True)

    parser = _ArgumentParser(
        prog="wuzapi",
        description=__doc__,
        parents=[root_common],
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser(
        "list-tools",
        aliases=["tools", "list"],
        parents=[sub_common],
        help="Lista ferramentas disponíveis no servidor MCP",
    )
    list_parser.add_argument(
        "name",
        nargs="?",
        default=None,
        help="Filtra opcionalmente por uma ferramenta específica",
    )

    call_parser = subparsers.add_parser(
        "call",
        aliases=["call-tool"],
        parents=[sub_common],
        help="Chama uma ferramenta MCP pelo nome com argumentos JSON",
    )
    call_parser.add_argument("tool", help="Nome da ferramenta MCP")
    call_parser.add_argument(
        "arguments",
        nargs="?",
        default=None,
        help="Objeto JSON com os argumentos da ferramenta (opcional, padrão: {})",
    )
    call_parser.add_argument(
        "--args",
        "--arguments",
        "-a",
        dest="args_json",
        default=None,
        help="Objeto JSON com os argumentos da ferramenta",
    )
    return parser


def _resolve_options(namespace: argparse.Namespace) -> argparse.Namespace:
    if namespace.url is None:
        namespace.url = os.environ.get("WUZAPI_MCP_URL", DEFAULT_MCP_URL)
    if namespace.key_file is None:
        namespace.key_file = os.environ.get("WUZAPI_MCP_KEY_FILE")
    if namespace.timeout is None:
        raw_timeout = os.environ.get("WUZAPI_MCP_TIMEOUT")
        namespace.timeout = raw_timeout if raw_timeout is not None else DEFAULT_TIMEOUT
    namespace.compact = bool(namespace.compact)
    return namespace


async def run_cli(
    args: argparse.Namespace,
    *,
    transport: Any = None,
    httpx_client_factory: Any = None,
) -> Any:
    url = validate_mcp_url(args.url)
    timeout = validate_timeout(args.timeout)
    if not args.key_file:
        raise ValueError(
            "Arquivo de chave MCP obrigatório: informe --key-file ou defina WUZAPI_MCP_KEY_FILE"
        )
    is_listing = args.command in {"list-tools", "tools", "list"}
    if is_listing:
        if args.name is not None:
            validate_tool_name(args.name)
    elif args.command in {"call", "call-tool"}:
        validate_tool_name(args.tool)
        if args.arguments is not None and args.args_json is not None:
            raise ValueError("Informe os argumentos JSON apenas uma vez (posicional ou --args)")
        raw_json = args.args_json if args.args_json is not None else args.arguments
        tool_args = parse_tool_args(raw_json)
    else:
        raise ValueError("Comando desconhecido")

    key = load_api_key(Path(args.key_file))

    http_errors: list[int] = []
    active_transport = (
        transport
        if transport is not None
        else build_transport(
            url,
            key,
            httpx_client_factory=httpx_client_factory,
            on_http_error=http_errors.append,
        )
    )

    try:
        async with Client(
            active_transport,
            timeout=timeout,
            init_timeout=timeout,
            mode="legacy",
        ) as client:
            if is_listing:
                tools = await client.list_tools()
                payload = [serialize_tool(t) for t in tools if args.name is None or t.name == args.name]
            else:
                result = await client.call_tool(args.tool, tool_args, timeout=timeout)
                payload = serialize_call_result(result)
                if args.tool != "api_schema":  # As propriedades do schema têm nomes de campos, sem valores de credenciais.
                    payload = redact(payload)
        safe_payload = _scrub_secret(payload, key)
    except Exception as exc:
        last_status = http_errors[-1] if http_errors else None
        raise RuntimeError(_format_error(exc, key, http_status=last_status)) from None

    if is_listing and args.name is not None and not payload:
        raise ValueError("Ferramenta MCP não encontrada")
    return safe_payload


def main(
    argv: list[str] | None = None,
    *,
    transport: Any = None,
    httpx_client_factory: Any = None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = _resolve_options(parser.parse_args(raw_argv))
    previous_log_level = logging.root.manager.disable
    # O SDK registra mensagens e respostas remotas antes da redação feita pela CLI.
    logging.disable(logging.CRITICAL)
    try:
        output = asyncio.run(
            run_cli(args, transport=transport, httpx_client_factory=httpx_client_factory)
        )
    except ValueError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    except RuntimeError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        print("Erro: operação interrompida. Confira o estado antes de repetir um envio.", file=sys.stderr)
        raise SystemExit(130) from None
    finally:
        logging.disable(previous_log_level)

    indent = None if args.compact else 2
    try:
        text = json.dumps(output, indent=indent, ensure_ascii=False, allow_nan=False)
        print(text)
    except (TypeError, ValueError, RecursionError):
        print("Erro: a resposta do servidor MCP não pôde ser emitida como JSON válido.", file=sys.stderr)
        raise SystemExit(1) from None
    return 0


if __name__ == "__main__":
    main()
