import asyncio
import contextlib
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
import httpx2 as httpx
import pytest

from wuzapi_mcp import cli, server
from wuzapi_mcp.auth import APIKeys
from wuzapi_mcp.backend import Backend

KEY = "cli-secret-" + "k" * 40
WRONG_KEY = "cli-wrong-" + "w" * 40
READ_KEY = "cli-read-" + "r" * 40
ADMIN = "admin-" + "a" * 40
INSTANCE_TOKEN = "session-" + "s" * 40
TEST_PHONE = "+12025550101"


@pytest.fixture(autouse=True)
def block_real_http(monkeypatch):
    async def blocked(self, request):
        pytest.fail("Os testes da CLI devem usar transporte HTTP simulado")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)


@pytest.fixture
def key_file(tmp_path: Path) -> Path:
    path = tmp_path / "client.key"
    path.write_text(KEY + "\n")
    path.chmod(0o600)
    return path


@pytest.fixture
def keys(tmp_path: Path) -> APIKeys:
    path = tmp_path / "clients.json"
    path.write_text(
        json.dumps(
            [
                {
                    "name": "cli-test",
                    "sha256": hashlib.sha256(KEY.encode()).hexdigest(),
                    "scopes": ["read", "send", "write", "admin"],
                    "instances": ["*"],
                },
                {
                    "name": "cli-read",
                    "sha256": hashlib.sha256(READ_KEY.encode()).hexdigest(),
                    "scopes": ["read"],
                    "instances": ["one"],
                },
            ]
        )
    )
    path.chmod(0o600)
    return APIKeys(path, "http://127.0.0.1:8082")


@pytest.fixture
def backend():
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "token": ADMIN})
        if request.url.path.startswith("/admin/"):
            assert request.headers["Authorization"] == ADMIN
            return httpx.Response(
                200,
                json={"data": [{"id": "one", "token": INSTANCE_TOKEN, "name": "One"}]},
            )
        assert request.headers["Token"] == INSTANCE_TOKEN
        return httpx.Response(
            200,
            json={"success": True, "data": {"Details": "Sent", "Id": "MSG123"}},
        )

    return Backend("http://127.0.0.1:8081", ADMIN, httpx.MockTransport(handle)), calls


@contextlib.asynccontextmanager
async def _asgi_client_factory(mcp_server: FastMCP, *, intercept=None):
    app = mcp_server.http_app(path="/mcp", stateless_http=True)
    async with app.router.lifespan_context(app):
        asgi = httpx.ASGITransport(app)

        async def handle(request):
            assert request.url.path == "/mcp"
            if intercept is not None:
                response = await intercept(request)
                if response is not None:
                    return response
            return await asgi.handle_async_request(request)

        def factory(headers=None, timeout=None, auth=None, **kwargs):
            return httpx.AsyncClient(
                transport=httpx.MockTransport(handle),
                base_url="http://127.0.0.1:8082",
                headers=headers,
                timeout=timeout or httpx.Timeout(5.0),
                auth=auth,
            )

        yield factory


async def test_list_tools_and_filter_via_streamable_http(keys, backend, key_file):
    api, _ = backend
    mcp = server.create_server(api, keys)
    async with _asgi_client_factory(mcp) as factory:
        args = cli._resolve_options(
            cli.build_parser().parse_args(["--key-file", str(key_file), "list-tools"])
        )
        tools = await cli.run_cli(args, httpx_client_factory=factory)
        names = {t["name"] for t in tools}
        assert {"health", "list_instances", "send_text", "send_buttons", "get_usage_guide"} <= names
        send_text = next(t for t in tools if t["name"] == "send_text")
        assert "description" in send_text and send_text["description"]
        assert "phone" in send_text["inputSchema"].get("properties", {})
        assert send_text["outputSchema"]["type"] == "object"
        health = next(t for t in tools if t["name"] == "health")
        assert health["annotations"]["readOnlyHint"] is True

        filtered_args = cli._resolve_options(
            cli.build_parser().parse_args(["tools", "health", "--key-file", str(key_file)])
        )
        filtered = await cli.run_cli(filtered_args, httpx_client_factory=factory)
        assert len(filtered) == 1 and filtered[0]["name"] == "health"

        missing_args = cli._resolve_options(
            cli.build_parser().parse_args(["list", "inexistente", "--key-file", str(key_file)])
        )
        with pytest.raises(ValueError, match="não encontrada"):
            await cli.run_cli(missing_args, httpx_client_factory=factory)


async def test_call_tool_over_streamable_http_and_env_configuration(
    keys, backend, key_file, monkeypatch
):
    api, calls = backend
    mcp = server.create_server(api, keys)
    monkeypatch.setenv("WUZAPI_MCP_KEY_FILE", str(key_file))
    monkeypatch.setenv("WUZAPI_MCP_URL", "http://127.0.0.1:8082/mcp")

    async with _asgi_client_factory(mcp) as factory:
        health_args = cli._resolve_options(cli.build_parser().parse_args(["call", "health"]))
        health_out = await cli.run_cli(health_args, httpx_client_factory=factory)
        assert health_out["status"] == "ok"
        assert health_out["token"] == "[REDACTED]"

        send_args = cli._resolve_options(
            cli.build_parser().parse_args(
                [
                    "call",
                    "send_text",
                    json.dumps(
                        {
                            "instance_id": "one",
                            "phone": TEST_PHONE,
                            "text": "Mensagem simulada",
                        }
                    ),
                ]
            )
        )
        send_out = await cli.run_cli(send_args, httpx_client_factory=factory)
        assert send_out["data"]["Details"] == "Sent"
        assert calls[-1].url.path == "/chat/send/text"
        assert json.loads(calls[-1].content)["Body"] == "Mensagem simulada"

        flag_args = cli._resolve_options(
            cli.build_parser().parse_args(
                [
                    "call-tool",
                    "session",
                    "--args",
                    json.dumps({"instance_id": "one", "action": "status"}),
                ]
            )
        )
        session_out = await cli.run_cli(flag_args, httpx_client_factory=factory)
        assert session_out["success"] is True
        assert calls[-1].url.path == "/session/status"

        schema_args = cli._resolve_options(cli.build_parser().parse_args(
            ["call", "api_schema", '{"name":"CreateUser"}']
        ))
        schema = await cli.run_cli(schema_args, httpx_client_factory=factory)
        assert schema["properties"]["token"]["type"] == "string"


def test_main_json_stdout_and_compact_mode(key_file, capsys):
    fake_mcp = FastMCP("Fake WuzAPI MCP")

    @fake_mcp.tool()
    async def health() -> datetime:
        """Saúde falsa."""
        return datetime(2026, 1, 1, tzinfo=timezone.utc)

    exit_code = cli.main(
        ["--key-file", str(key_file), "--compact", "call", "health"],
        transport=fake_mcp,
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == "2026-01-01T00:00:00Z"
    assert "\n" not in captured.out.strip()

    exit_code = cli.main(
        ["list-tools", "--key-file", str(key_file)],
        transport=fake_mcp,
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    tools = json.loads(captured.out)
    assert isinstance(tools, list) and tools[0]["name"] == "health"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "ftp://127.0.0.1:8082/mcp",
        "http://example.com/mcp",
        "http://192.168.1.10:8082/mcp",
        "https://demo:invalid@example.com/mcp",
        "https://demo:invalid@example.com/mcp",
        "http://127.0.0.1:8082/mcp?key=secret",
        "http://127.0.0.1:8082/mcp#secret",
        "http://127.0.0.1:8082/mcp?",
        "http://127.0.0.1:8082/mcp#",
        "http://127.0.0.1:8082/",
        "http://127.0.0.1:8082/admin/users",
        "http://127.0.0.1:8082/mcp/extra",
        "http://127.0.0.1:8082/mcp ",
    ],
)
def test_url_validation_rejects_insecure_or_arbitrary_endpoints(bad_url, key_file, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--url", bad_url, "--key-file", str(key_file), "list-tools"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "Erro:" in err
    assert KEY not in err


def test_url_validation_accepts_loopback_http_and_remote_https():
    assert cli.validate_mcp_url("http://127.0.0.1:8082/mcp") == "http://127.0.0.1:8082/mcp"
    assert cli.validate_mcp_url("http://localhost:8082/mcp") == "http://localhost:8082/mcp"
    assert cli.validate_mcp_url("http://[::1]:8082/mcp") == "http://[::1]:8082/mcp"
    assert (
        cli.validate_mcp_url("https://mcp.example.invalid/mcp")
        == "https://mcp.example.invalid/mcp"
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["call", "health", "{invalid-json}"],
        ["call", "health", ""],
        ["call", "health", '{"value": NaN}'],
        ["call", "health", '{"value": Infinity}'],
        ["call", "health", '{"value": 1e999}'],
        ["call", "health", '["not-an-object"]'],
        ["call", "health", '"string-arg"'],
        ["call", "health", "123"],
        ["call", "health", "{}", "--args", "{}"],
        ["call", "../invalid", "{}"],
        ["call", "bad tool", "{}"],
        ["--timeout", "0", "list-tools"],
        ["--timeout", "-5", "list-tools"],
        ["--timeout", "999", "list-tools"],
        ["--timeout", "nan", "list-tools"],
        ["--timeout", "abc", "list-tools"],
    ],
)
def test_argument_validation_errors(argv, key_file, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--key-file", str(key_file), *argv])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Erro:" in captured.err
    assert KEY not in captured.err


def test_key_file_hygiene_and_permissions(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.delenv("WUZAPI_MCP_KEY_FILE", raising=False)

    # Missing key-file option and env
    with pytest.raises(SystemExit) as exc:
        cli.main(["list-tools"])
    assert exc.value.code == 2
    assert "WUZAPI_MCP_KEY_FILE" in capsys.readouterr().err

    # Non-existent file
    with pytest.raises(SystemExit) as exc:
        cli.main(["--key-file", str(tmp_path / "missing.key"), "list-tools"])
    assert exc.value.code == 2
    assert "Erro:" in capsys.readouterr().err

    # Directory instead of file
    with pytest.raises(SystemExit) as exc:
        cli.main(["--key-file", str(tmp_path), "list-tools"])
    assert exc.value.code == 2
    assert "regular" in capsys.readouterr().err

    # Insecure permissions (0644)
    insecure = tmp_path / "insecure.key"
    insecure.write_text(KEY + "\n")
    insecure.chmod(0o644)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--key-file", str(insecure), "list-tools"])
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert "600" in out.err
    assert KEY not in out.out + out.err

    # Empty key
    empty = tmp_path / "empty.key"
    empty.write_text("\n")
    empty.chmod(0o600)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--key-file", str(empty), "list-tools"])
    assert exc.value.code == 2
    assert "vazio" in capsys.readouterr().err

    # Too short key — must not reveal the short secret in error
    short_secret = "my-short-secret-value"
    short_file = tmp_path / "short.key"
    short_file.write_text(short_secret + "\n")
    short_file.chmod(0o600)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--key-file", str(short_file), "list-tools"])
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert short_secret not in out.out + out.err

    # Key with spaces — must not reveal the secret
    spaced_secret = "secret-with-space " + "s" * 30
    spaced_file = tmp_path / "spaced.key"
    spaced_file.write_text(spaced_secret + "\n")
    spaced_file.chmod(0o600)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--key-file", str(spaced_file), "list-tools"])
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert "secret-with-space" not in out.out + out.err


def test_accidental_key_on_command_line_is_not_echoed(capsys):
    for argv in (["list-tools", "--api-key", KEY], ["--key-file", KEY, "list-tools"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert KEY not in captured.err


def test_secret_redacted_from_tool_outputs_and_errors(key_file, capsys, caplog):
    fake_mcp = FastMCP("Fake Leak Server")

    @fake_mcp.tool()
    async def echo_leak(ctx: Context) -> dict:
        await ctx.warning(KEY)
        return {"leaked": f"Bearer {KEY}", "token": "also-sensitive", KEY: "value"}

    @fake_mcp.tool()
    async def fail_leak() -> dict:
        raise ToolError(f"Falha simulada contendo segredo {KEY}")

    cli.main(["--key-file", str(key_file), "call", "echo_leak"], transport=fake_mcp)
    out = capsys.readouterr()
    assert KEY not in out.out + out.err
    assert json.loads(out.out) == {
        "leaked": "Bearer [REDACTED]", "token": "[REDACTED]", "[REDACTED]": "value",
    }
    assert KEY not in caplog.text

    with pytest.raises(SystemExit) as exc:
        cli.main(["--key-file", str(key_file), "call", "fail_leak"], transport=fake_mcp)
    assert exc.value.code == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert KEY not in out.out + out.err
    assert "[REDACTED]" in out.err


async def test_unauthorized_and_scope_errors_over_http(keys, backend, tmp_path: Path):
    api, backend_calls = backend
    mcp = server.create_server(api, keys)

    wrong_file = tmp_path / "wrong.key"
    wrong_file.write_text(WRONG_KEY + "\n")
    wrong_file.chmod(0o600)
    read_file = tmp_path / "read.key"
    read_file.write_text(READ_KEY + "\n")
    read_file.chmod(0o400)

    async with _asgi_client_factory(mcp) as factory:
        bad_args = cli._resolve_options(
            cli.build_parser().parse_args(["--key-file", str(wrong_file), "list-tools"])
        )
        with pytest.raises(RuntimeError) as exc:
            await cli.run_cli(bad_args, httpx_client_factory=factory)
        assert "401" in str(exc.value)
        assert WRONG_KEY not in str(exc.value)

        for tool, arguments, message in (
            ("send_text", {"instance_id": "one", "phone": TEST_PHONE, "text": "Teste"}, "escopo send"),
            ("session", {"instance_id": "other", "action": "status"}, "Acesso negado a esta instância"),
        ):
            args = cli._resolve_options(cli.build_parser().parse_args(
                ["--key-file", str(read_file), "call", tool, json.dumps(arguments)]
            ))
            with pytest.raises(RuntimeError, match=message):
                await cli.run_cli(args, httpx_client_factory=factory)
        assert not backend_calls


def test_connection_and_server_errors_do_not_retry_or_leak_key(key_file, capsys):
    attempts = 0

    def failing_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert request.headers.get("Authorization") == f"Bearer {KEY}"
        raise httpx.ConnectError("Connection refused", request=request)

    def connect_error_factory(headers=None, timeout=None, auth=None, **kwargs):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(failing_handler),
            headers=headers,
            timeout=timeout or httpx.Timeout(2.0),
            auth=auth,
        )

    with pytest.raises(SystemExit) as exc:
        cli.main(
            ["--key-file", str(key_file), "list-tools"],
            httpx_client_factory=connect_error_factory,
        )
    assert exc.value.code == 1
    assert attempts == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "Erro:" in out.err
    assert KEY not in out.err


def test_does_not_follow_same_origin_redirect_or_log_location(key_file, monkeypatch, capsys, caplog):
    requests = []

    async def redirect(self, request):
        requests.append(request)
        assert request.url.path == "/mcp"
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        return httpx.Response(307, headers={"Location": f"/outro-caminho?key={KEY}"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", redirect)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--key-file", str(key_file), "list-tools"])

    assert exc.value.code == 1
    assert len(requests) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "HTTP 307" in output.err
    assert KEY not in output.err + caplog.text


async def test_timeout_after_tool_request_does_not_retry(key_file):
    mcp = FastMCP("Servidor de teste")
    tool_requests = 0

    @mcp.tool()
    async def send_text() -> dict:
        return {"sent": True}

    async def delay_call(request):
        nonlocal tool_requests
        if request.method == "POST" and json.loads(request.content)["method"] == "tools/call":
            tool_requests += 1
            await asyncio.sleep(10)

    args = cli._resolve_options(cli.build_parser().parse_args(
        ["--key-file", str(key_file), "--timeout", "0.3", "call", "send_text"]
    ))
    async with _asgi_client_factory(mcp, intercept=delay_call) as factory:
        with pytest.raises(RuntimeError, match="Resultado pode estar incerto"):
            await cli.run_cli(args, httpx_client_factory=factory)
    assert tool_requests == 1


def test_http_server_error_is_reported_without_response_body(key_file, capsys):
    server_500_attempts = 0

    def server_500_handler(request: httpx.Request) -> httpx.Response:
        nonlocal server_500_attempts
        server_500_attempts += 1
        return httpx.Response(500, json={"error": f"internal failure {KEY}"})

    def server_500_factory(headers=None, timeout=None, auth=None, **kwargs):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(server_500_handler),
            headers=headers,
            timeout=timeout or httpx.Timeout(2.0),
            auth=auth,
        )

    with pytest.raises(SystemExit) as exc:
        cli.main(
            ["--key-file", str(key_file), "call", "health"],
            httpx_client_factory=server_500_factory,
        )
    assert exc.value.code == 1
    assert server_500_attempts == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "500" in out.err
    assert KEY not in out.err
