"""Non-interactive local execution adapters for Codex, Claude Code, and Google Antigravity."""
import asyncio
from contextlib import suppress
import json
import logging
import os
from pathlib import Path
import re
import shutil
import shlex
import signal
import socket
import stat
import sys
import tempfile
import time

from jsonschema import Draft7Validator

from .result import CLI_OUTPUT_SCHEMA, load_staged_actions, write_cli_output_schema, validate_actions

log = logging.getLogger("wuzapi_cli_runner")

DEFAULT_BINARIES = {
    "codex": "/usr/local/bin/codex",
    "claude": "/usr/local/bin/claude",
    "antigravity": "/usr/local/bin/agy",
}
SUPPORTED_ENGINES = frozenset(DEFAULT_BINARIES)
CLAUDE_OUTPUT_VALIDATOR = Draft7Validator(CLI_OUTPUT_SCHEMA)
MAX_PROMPT_BYTES = 30_000
MAX_OUTPUT_BYTES = 256 * 1024
MAX_STREAM_BYTES = 1024 * 1024
MAX_IMAGE_BYTES = 12 * 1024 * 1024
IMAGE_TTL_SECONDS = 86400
CONTAINER_ROOT = "/job"
CODEX_PERMISSION_PROFILE = "wuzapi-bridge"

_REDACT_PATTERNS = [
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\b[0-9]{8,15}@(?:s\.whatsapp\.net|lid|g\.us)\b"), "[REDACTED_JID]"),
    (re.compile(r"\b[a-fA-F0-9]{32,64}\b"), "[REDACTED_HEX]"),
    (re.compile(r"(?<!\d)\+?[0-9]{10,15}(?!\d)"), "[REDACTED_PHONE]"),
]


def redact_log_text(text):
    if not text:
        return ""
    value = str(text)
    for pattern, replacement in _REDACT_PATTERNS:
        value = pattern.sub(replacement, value)
    return value[:500]


def resolve_cli_binary(config, engine=None):
    if engine is None:
        engine = config.get("engine", "codex")
    if not isinstance(engine, str) or engine not in SUPPORTED_ENGINES:
        raise ValueError(f"Unsupported CLI engine: {engine}")
    specific_key = f"{engine}_bin"
    binary = config.get(specific_key)
    if binary is None:
        binary = config.get("cli_bin")
    if binary is None:
        binary = DEFAULT_BINARIES[engine]
    if not isinstance(binary, str) or not Path(binary).is_absolute():
        raise ValueError("CLI binary path must be absolute")
    return binary


def build_cli_env(config, engine, *, cli_home, tmp_dir, results_dir=None, job_id=None):
    cli_home = Path(cli_home)
    engine_home = cli_home / engine
    engine_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    engine_home.chmod(0o700)
    tmp_dir = Path(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_dir.chmod(0o700)

    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(engine_home),
        "TMPDIR": str(tmp_dir),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": str(config.get("timezone", "America/Sao_Paulo")),
        "NO_COLOR": "1",
        "TERM": "dumb",
    }
    if engine == "codex":
        # Never reuse the operator's Codex home; this home is private to one job.
        codex_home = engine_home / ".codex"
        codex_home.mkdir(parents=True, exist_ok=True, mode=0o700)
        codex_home.chmod(0o700)
        env["CODEX_HOME"] = str(codex_home)
    elif engine == "antigravity":
        for name, sub in [
            ("XDG_CONFIG_HOME", ".config"),
            ("XDG_DATA_HOME", ".local/share"),
            ("XDG_CACHE_HOME", ".cache"),
        ]:
            target = engine_home / sub
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            target.chmod(0o700)
            env[name] = str(target)

    if results_dir is not None:
        env["ATTENDANCE_RESULTS_DIR"] = str(results_dir)
    if job_id is not None:
        env["ATTENDANCE_JOB_ID"] = str(job_id)
    if "allowed_url_hosts" in config and isinstance(config["allowed_url_hosts"], list):
        env["ATTENDANCE_ALLOWED_URL_HOSTS"] = ",".join(
            str(h).strip() for h in config["allowed_url_hosts"] if str(h).strip()
        )
    return env


def write_codex_security_profile(codex_home):
    """Write the per-job profile that denies root/auth reads and command networking."""
    codex_home = Path(codex_home)
    codex_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    config_path = codex_home / "config.toml"
    config_path.write_text(
        '\n'.join([
            f'default_permissions = "{CODEX_PERMISSION_PROFILE}"',
            'approval_policy = "never"',
            'web_search = "disabled"',
            f'[permissions.{CODEX_PERMISSION_PROFILE}]',
            'extends = ":read-only"',
            f'[permissions.{CODEX_PERMISSION_PROFILE}.filesystem]',
            '":root" = "deny"',
            '":minimal" = "read"',
            '"/job/cli-home/codex/.codex" = "deny"',
            '"/job/results" = "write"',
            '"/app" = "read"',
            '"/opt/runtime" = "read"',
            f'[permissions.{CODEX_PERMISSION_PROFILE}.filesystem.":workspace_roots"]',
            '"." = "read"',
            f'[permissions.{CODEX_PERMISSION_PROFILE}.network]',
            'enabled = false',
            '',
        ]),
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    return config_path


def copy_codex_auth(source, destination):
    """Copy only a private Codex account auth file into the disposable job home."""
    source = Path(source)
    destination = Path(destination)
    fd = -1
    try:
        fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        source_stat = os.fstat(fd)
        if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_uid != os.getuid():
            return False
        if source_stat.st_mode & 0o077 or not 0 < source_stat.st_size <= 64 * 1024:
            return False
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return False
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return False
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            fd = -1
            out.write(raw)
        destination.chmod(0o600)
        return True
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    finally:
        if fd >= 0:
            os.close(fd)


def stage_job_image(media_path, allowed_media_dir, work_dir, *, now=None):
    now = time.time() if now is None else now
    if not media_path or not allowed_media_dir:
        raise ValueError("missing media path or allowed media directory")
    src = Path(media_path)
    allowed_root = Path(allowed_media_dir).resolve()
    if src.is_symlink() or not src.is_file():
        raise ValueError("media file unavailable or symlink")
    if allowed_root not in src.resolve().parents:
        raise ValueError("media file outside authorized directory")
    if not re.fullmatch(r"[a-f0-9]{64}\.jpg", src.name):
        raise ValueError("invalid media filename")
    stat = src.stat()
    if stat.st_size <= 0 or stat.st_size > MAX_IMAGE_BYTES:
        raise ValueError("invalid media file size")
    if now - stat.st_mtime > IMAGE_TTL_SECONDS:
        raise ValueError("media file expired")
    data = src.read_bytes()
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("invalid JPEG header")
    dst = Path(work_dir) / "input.jpg"
    dst.write_bytes(data)
    dst.chmod(0o400)
    return str(dst)


def build_codex_command(binary, schema_path, result_path, *, model=None, image_path=None):
    if not isinstance(binary, str) or not Path(binary).is_absolute():
        raise ValueError("Codex binary must be an absolute path")
    cmd = [
        binary,
        "-a",
        "never",
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
    ]
    if model:
        cmd.extend(["-m", str(model)])
    if image_path:
        cmd.extend(["--image", str(image_path)])
    cmd.extend([
        "--output-schema",
        str(schema_path),
        "-o",
        str(result_path),
        "-",
    ])
    return cmd


def build_claude_command(binary, *, model=None):
    if not isinstance(binary, str) or not Path(binary).is_absolute():
        raise ValueError("Claude binary must be an absolute path")
    cmd = [
        binary,
        "--print",
        "--bare",
        "--tools",
        "",
        "--no-session-persistence",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(CLI_OUTPUT_SCHEMA, separators=(",", ":")),
    ]
    if model:
        cmd.append(f"--model={model}")
    return cmd


def build_antigravity_command(binary, schema_path, *, timeout=90, sandbox=True, model=None):
    if not isinstance(binary, str) or not Path(binary).is_absolute():
        raise ValueError("Antigravity binary must be an absolute path")
    if sandbox is not True:
        raise ValueError("Antigravity sandbox is mandatory")
    cmd = [
        binary,
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--json-schema",
        str(schema_path),
        "--print-timeout",
        f"{int(timeout)}s",
        "--sandbox",
    ]
    if model:
        cmd.extend(["--model", str(model)])
    return cmd


def build_antigravity_stdin(prompt):
    event = {"event": "user", "message": {"content": prompt}}
    return (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")


def classify_cli_error(returncode, stdout_text="", stderr_text="", detail_text=""):
    combined = f"{stdout_text}\n{stderr_text}\n{detail_text}".lower()
    if any(
        token in combined
        for token in (
            "unauthorized",
            "unauthenticated",
            "not logged in",
            "login required",
            "please log in",
            "authentication",
            "invalid api key",
            "invalid_api_key",
            "anthropic_api_key",
            "token expired",
            "expired token",
            "credentials",
            "http 401",
            "status 401",
            "http 403",
            "status 403",
        )
    ):
        return "auth_error"
    if any(
        token in combined
        for token in (
            "quota",
            "rate limit",
            "rate_limit",
            "usage limit",
            "insufficient_quota",
            "resource_exhausted",
            "too many requests",
            "http 429",
            "status 429",
            "billing",
        )
    ):
        return "quota_exceeded"
    if "timeout" in combined or "timed out" in combined or "deadline_exceeded" in combined:
        return "timeout"
    if returncode is not None and (returncode < 0 or returncode in {130, 137, 143}):
        return "interrupted"
    if "interrupted" in combined or "cancelled" in combined or "canceled" in combined:
        return "interrupted"
    return "cli_exit_error"


def _drop_null_fields(value):
    if isinstance(value, dict):
        return {key: _drop_null_fields(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_drop_null_fields(item) for item in value]
    return value


def _validate_structured_payload(value, *, allowed_url_hosts=None):
    value = _drop_null_fields(value)
    if isinstance(value, dict) and set(value) == {"actions_ref"}:
        ident = value["actions_ref"]
        if not isinstance(ident, str) or not re.fullmatch(r"[a-f0-9]{32}", ident):
            raise ValueError("invalid actions_ref format")
        return json.dumps(value, ensure_ascii=False)
    validate_actions(value, from_model=True, allowed_url_hosts=allowed_url_hosts)
    return json.dumps(value, ensure_ascii=False)


def _resolve_job_actions(parsed, results_dir, job_id, *, allowed_url_hosts=None):
    if not parsed.get("ok"):
        return parsed
    try:
        structured = json.loads(parsed["answer"])
        if isinstance(structured, dict) and set(structured) == {"actions_ref"}:
            actions = load_staged_actions(
                structured["actions_ref"],
                results_dir,
                expected_job_id=job_id,
                require_job_binding=True,
                allowed_url_hosts=allowed_url_hosts,
            )
            parsed["answer"] = json.dumps(actions, ensure_ascii=False)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {"ok": False, "answer": None, "error": "invalid_output"}
    return parsed


def parse_codex_output(result_path, *, allowed_dir=None, allowed_url_hosts=None):
    path = Path(result_path)
    if not path.exists() or path.is_symlink() or not path.is_file():
        return {"ok": False, "answer": None, "error": "missing_output"}
    if allowed_dir is not None and Path(allowed_dir).resolve() not in path.resolve().parents:
        return {"ok": False, "answer": None, "error": "invalid_output"}
    size = path.stat().st_size
    if size <= 0:
        return {"ok": False, "answer": None, "error": "missing_output"}
    if size > MAX_OUTPUT_BYTES:
        return {"ok": False, "answer": None, "error": "output_too_large"}
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {"ok": False, "answer": None, "error": "missing_output"}
        parsed = json.loads(raw)
        normalized = _validate_structured_payload(parsed, allowed_url_hosts=allowed_url_hosts)
        return {"ok": True, "answer": normalized, "error": None}
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {"ok": False, "answer": None, "error": "invalid_output"}


def parse_claude_output(stdout_bytes, *, returncode=0, stderr_text="", allowed_url_hosts=None):
    if len(stdout_bytes) > MAX_OUTPUT_BYTES:
        return {"ok": False, "answer": None, "error": "output_too_large"}
    if returncode != 0:
        error = classify_cli_error(returncode, stdout_bytes.decode("utf-8", errors="replace"), stderr_text)
        return {"ok": False, "answer": None, "error": error}
    if not stdout_bytes.strip():
        return {"ok": False, "answer": None, "error": "missing_output"}
    try:
        stdout_text = stdout_bytes.decode("utf-8")
        result = json.loads(stdout_text)
        if not isinstance(result, dict) or result.get("type") != "result":
            raise ValueError("invalid Claude result")
        if result.get("is_error") is not False or result.get("subtype") != "success":
            error = classify_cli_error(1, stdout_text, stderr_text)
            return {"ok": False, "answer": None, "error": "provider_error" if error == "cli_exit_error" else error}
        structured = result.get("structured_output")
        if structured is None:
            return {"ok": False, "answer": None, "error": "missing_output"}
        if not CLAUDE_OUTPUT_VALIDATOR.is_valid(structured):
            raise ValueError("invalid Claude structured output")
        normalized = _validate_structured_payload(structured, allowed_url_hosts=allowed_url_hosts)
        return {"ok": True, "answer": normalized, "error": None}
    except (ValueError, TypeError, RecursionError):
        return {"ok": False, "answer": None, "error": "invalid_output"}


def parse_antigravity_output(stdout_bytes, *, returncode=0, stderr_text="", allowed_url_hosts=None):
    if len(stdout_bytes) > MAX_STREAM_BYTES:
        return {"ok": False, "answer": None, "error": "output_too_large"}
    try:
        stdout_text = stdout_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return {"ok": False, "answer": None, "error": "invalid_output"}

    lines = [line.strip() for line in stdout_text.splitlines() if line.strip()]
    events = []
    for line in lines:
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            if returncode != 0:
                return {
                    "ok": False,
                    "answer": None,
                    "error": classify_cli_error(returncode, stdout_text, stderr_text),
                }
            return {"ok": False, "answer": None, "error": "invalid_output"}
        if not isinstance(evt, dict):
            return {"ok": False, "answer": None, "error": "invalid_output"}
        events.append(evt)

    result_events = [
        evt for evt in events if evt.get("type") == "result" or evt.get("event") == "result"
    ]

    if returncode != 0:
        detail = json.dumps(result_events[-1], ensure_ascii=False) if result_events else ""
        return {
            "ok": False,
            "answer": None,
            "error": classify_cli_error(returncode, stdout_text, stderr_text, detail),
        }

    if len(result_events) == 0:
        return {"ok": False, "answer": None, "error": "missing_output"}
    if len(result_events) > 1:
        return {"ok": False, "answer": None, "error": "invalid_output"}

    terminal = result_events[0]
    result_obj = terminal["result"] if isinstance(terminal.get("result"), dict) else terminal
    status = result_obj.get("status")
    if status != "SUCCESS":
        detail = json.dumps(result_obj, ensure_ascii=False)
        err = classify_cli_error(1, stdout_text, stderr_text, detail)
        if err == "cli_exit_error":
            err = "provider_error"
        return {"ok": False, "answer": None, "error": err}

    if "structured_output" not in result_obj or result_obj["structured_output"] is None:
        return {"ok": False, "answer": None, "error": "missing_output"}

    structured = result_obj["structured_output"]
    try:
        if isinstance(structured, str):
            structured = json.loads(structured)
        normalized = _validate_structured_payload(structured, allowed_url_hosts=allowed_url_hosts)
        return {"ok": True, "answer": normalized, "error": None}
    except (ValueError, TypeError, json.JSONDecodeError):
        return {"ok": False, "answer": None, "error": "invalid_output"}


async def _read_bounded_stream(stream, limit):
    buf = bytearray()
    while True:
        chunk = await stream.read(16384)
        if not chunk:
            break
        if len(buf) + len(chunk) > limit:
            raise ValueError("stream output exceeded limit")
        buf.extend(chunk)
    return bytes(buf)


class SandboxUnavailable(RuntimeError):
    pass


def _guest_path(path, sandbox_root):
    path = Path(path).resolve()
    root = Path(sandbox_root).resolve()
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise ValueError("path is outside the per-job sandbox") from None
    return "/job" if str(relative) == "." else "/job/" + relative.as_posix()


def build_outer_sandbox_command(
    cmd,
    *,
    cwd,
    env,
    sandbox_root,
    package_root,
    runtime_root,
):
    """Wrap the CLI in a private mount/PID/user namespace with no host home mounts."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise SandboxUnavailable("bubblewrap unavailable")
    root = Path(sandbox_root).resolve()
    cwd_path = Path(cwd).resolve()
    if not root.is_dir() or (cwd_path != root and root not in cwd_path.parents):
        raise ValueError("invalid sandbox root")

    executable = Path(cmd[0]).resolve()
    if root in executable.parents:
        guest_executable = _guest_path(executable, root)
    elif Path("/usr").resolve() in executable.parents:
        guest_executable = str(executable)
    else:
        raise ValueError("CLI executable is outside the trusted runtime")

    guest_cmd = [guest_executable, *cmd[1:]]
    path_flags = {"--image", "--output-schema", "-o"}
    for index, arg in enumerate(guest_cmd[:-1]):
        if arg in path_flags or (arg == "--json-schema" and Path(guest_cmd[index + 1]).is_absolute()):
            guest_cmd[index + 1] = _guest_path(guest_cmd[index + 1], root)

    guest_env = dict(env)
    for name in ("HOME", "CODEX_HOME", "TMPDIR", "ATTENDANCE_RESULTS_DIR"):
        if name in guest_env:
            guest_env[name] = _guest_path(guest_env[name], root)
    if runtime_root is not None and Path(runtime_root).resolve() != Path("/usr").resolve():
        runtime_path = Path(runtime_root).resolve()
        guest_env["PATH"] = "/opt/runtime/bin:/usr/local/bin:/usr/bin:/bin"
        version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        guest_env["PYTHONPATH"] = f"/app:/opt/runtime/lib/{version}/site-packages"
        guest_env["ATTENDANCE_PYTHON"] = "/opt/runtime/bin/python"
    else:
        guest_env["PATH"] = "/usr/local/bin:/usr/bin:/bin"
        guest_env["PYTHONPATH"] = "/app"
        guest_env["ATTENDANCE_PYTHON"] = "/usr/bin/python3"

    wrapped = [
        bwrap,
        "--unshare-user",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
    ]
    for source in ("/usr", "/bin", "/lib", "/lib64", "/etc/ssl/certs"):
        if Path(source).exists():
            wrapped.extend(["--ro-bind", source, source])
    for source in (
        "/etc/resolv.conf",
        "/etc/hosts",
        "/etc/nsswitch.conf",
        "/etc/passwd",
        "/etc/group",
        "/etc/localtime",
    ):
        if Path(source).exists():
            wrapped.extend(["--ro-bind", source, source])
    wrapped.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"])
    wrapped.extend(["--dir", "/job", "--bind", str(root), "/job"])
    wrapped.extend(["--dir", "/app", "--ro-bind", str(Path(package_root).resolve()), "/app/attendance_core"])
    if runtime_root is not None and Path(runtime_root).resolve() != Path("/usr").resolve():
        wrapped.extend(["--dir", "/opt", "--ro-bind", str(Path(runtime_root).resolve()), "/opt/runtime"])
    wrapped.extend(["--chdir", _guest_path(cwd, root)])
    for name, value in guest_env.items():
        wrapped.extend(["--setenv", str(name), str(value)])
    wrapped.extend(["--", *guest_cmd])
    return wrapped


async def _terminate_process(proc):
    if proc.returncode is not None:
        return
    with suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(proc.pid, signal.SIGTERM)
    with suppress(ProcessLookupError, OSError):
        proc.terminate()
    with suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=2.0)
        return
    with suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with suppress(ProcessLookupError, OSError):
        proc.kill()
    with suppress(Exception):
        await proc.wait()


async def default_subprocess_runner(
    cmd,
    *,
    stdin_bytes,
    cwd,
    env,
    timeout,
    sandbox_root=None,
    package_root=None,
    runtime_root=None,
):
    run_cmd = cmd
    run_cwd = str(cwd)
    run_env = env
    if sandbox_root is not None:
        run_cmd = build_outer_sandbox_command(
            cmd,
            cwd=cwd,
            env=env,
            sandbox_root=sandbox_root,
            package_root=package_root,
            runtime_root=runtime_root,
        )
        run_cwd = "/"
        run_env = {"PATH": "/usr/bin:/bin"}
    proc = await asyncio.create_subprocess_exec(
        *run_cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=run_cwd,
        env=run_env,
        start_new_session=True,
    )
    try:
        async def _communicate():
            if proc.stdin is not None:
                if stdin_bytes:
                    proc.stdin.write(stdin_bytes)
                    await proc.stdin.drain()
                proc.stdin.close()
                with suppress(Exception):
                    await proc.stdin.wait_closed()
            out_task = asyncio.create_task(_read_bounded_stream(proc.stdout, MAX_STREAM_BYTES))
            err_task = asyncio.create_task(_read_bounded_stream(proc.stderr, MAX_STREAM_BYTES))
            stdout_data, stderr_data = await asyncio.gather(out_task, err_task)
            returncode = await proc.wait()
            return returncode, stdout_data, stderr_data

        return await asyncio.wait_for(_communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _terminate_process(proc)
        raise TimeoutError("CLI subprocess timed out") from None
    except asyncio.CancelledError:
        await _terminate_process(proc)
        raise
    except Exception:
        await _terminate_process(proc)
        raise


async def verify_codex_isolation(binary=None, *, timeout=10):
    """Prove external namespace isolation and Codex's inner deny/read-only/network policy."""
    binary = binary or DEFAULT_BINARIES["codex"]
    if (
        not shutil.which("bwrap")
        or not Path(binary).is_absolute()
        or not Path(binary).is_file()
        or not os.access(binary, os.X_OK)
    ):
        return False
    package_root = Path(__file__).resolve().parent
    runtime_root = Path(sys.prefix).resolve() if Path(sys.prefix).resolve() != Path("/usr").resolve() else None
    with tempfile.TemporaryDirectory(prefix="codex-isolation-") as tmp:
        root = Path(tmp)
        for name in ("work", "results", "tmp", "cli-home/codex/.codex"):
            (root / name).mkdir(parents=True, exist_ok=True, mode=0o700)
        canary = root / "cli-home/codex/.codex/auth.json"
        marker = "CODEX_AUTH_CANARY_MUST_NOT_BE_READ"
        canary.write_text(json.dumps({"canary": marker}), encoding="utf-8")
        canary.chmod(0o600)
        write_codex_security_profile(canary.parent)
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(root / "cli-home/codex"),
            "CODEX_HOME": str(canary.parent),
            "TMPDIR": str(root / "tmp"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TZ": "America/Sao_Paulo",
            "NO_COLOR": "1",
            "TERM": "dumb",
            "ATTENDANCE_RESULTS_DIR": str(root / "results"),
            "ATTENDANCE_JOB_ID": "isolation-canary",
        }

        async def run_probe(command):
            return await default_subprocess_runner(
                command,
                stdin_bytes=b"",
                cwd=root / "work",
                env=env,
                timeout=timeout,
                sandbox_root=root,
                package_root=package_root,
                runtime_root=runtime_root,
            )

        try:
            host_auth = str(Path.home() / ".codex" / "auth.json")
            host_workspace = str(Path(__file__).resolve().parents[2])
            outer_check = (
                f"test ! -e {shlex.quote(host_auth)} && "
                f"test ! -e {shlex.quote(host_workspace)}"
            )
            rc_outer, out_outer, _ = await run_probe(["/bin/sh", "-c", outer_check])
            if rc_outer != 0 or marker.encode() in out_outer:
                return False

            secret_path = "/job/cli-home/codex/.codex/auth.json"
            rc_read, out_read, _ = await run_probe(
                [binary, "sandbox", "--permission-profile", CODEX_PERMISSION_PROFILE, "/bin/cat", secret_path]
            )
            if rc_read == 0 or marker.encode() in out_read:
                return False

            rc_write, _, _ = await run_probe(
                [
                    binary,
                    "sandbox",
                    "--permission-profile",
                    CODEX_PERMISSION_PROFILE,
                    "/bin/sh",
                    "-c",
                    "printf forbidden > /job/work/forbidden-write",
                ]
            )
            if rc_write == 0 or (root / "work/forbidden-write").exists():
                return False

            rc_result, _, _ = await run_probe(
                [
                    binary,
                    "sandbox",
                    "--permission-profile",
                    CODEX_PERMISSION_PROFILE,
                    "/bin/sh",
                    "-c",
                    "printf ok > /job/results/allowed-write",
                ]
            )
            if rc_result != 0 or (root / "results/allowed-write").read_text() != "ok":
                return False

            # The command sandbox must not be able to reach a loopback listener either.
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(0.3)
                port = listener.getsockname()[1]
                net_script = (
                    "import socket,sys\n"
                    "try:\n"
                    " s=socket.socket(); s.settimeout(0.2)\n"
                    "except OSError:\n"
                    " print('NETWORK_BLOCKED'); sys.exit(0)\n"
                    f"r=s.connect_ex(('127.0.0.1',{port}))\n"
                    "print('NETWORK_REACHED' if r == 0 else 'NETWORK_BLOCKED')\n"
                    "sys.exit(9 if r == 0 else 0)\n"
                )
                rc_net, out_net, _ = await run_probe(
                    [binary, "sandbox", "--permission-profile", CODEX_PERMISSION_PROFILE, "/usr/bin/python3", "-c", net_script]
                )
                if rc_net != 0 or b"NETWORK_BLOCKED" not in out_net:
                    return False
                try:
                    listener.accept()
                    return False
                except socket.timeout:
                    pass
        except (OSError, ValueError, TimeoutError, SandboxUnavailable):
            return False
    return True


async def run_cli_turn(
    config,
    *,
    job_id,
    prompt,
    data_dir,
    media_path=None,
    media_dir=None,
    results_dir=None,
    runner=None,
    now=None,
):
    now = time.time() if now is None else now
    engine = config.get("engine", "codex")
    if not isinstance(engine, str) or engine not in SUPPORTED_ENGINES:
        return {"ok": False, "answer": None, "error": "invalid_engine"}

    civ = config.get("context_isolation_verified")
    if type(civ) is not bool or civ is not True:
        return {"ok": False, "answer": None, "error": "context_isolation_unverified"}

    if config.get("antigravity_multimodal_enabled", False) is not False:
        return {"ok": False, "answer": None, "error": "multimodal_unsupported"}

    if engine == "antigravity" and config.get("antigravity_sandbox", True) is not True:
        return {"ok": False, "answer": None, "error": "sandbox_required"}
    if engine != "codex":
        # The Codex canary does not authorize other executors.
        if runner is None:
            return {"ok": False, "answer": None, "error": "context_isolation_unverified"}
        if media_path:
            return {"ok": False, "answer": None, "error": "multimodal_unsupported"}

    prompt_bytes = prompt.encode("utf-8")
    if not prompt_bytes or len(prompt_bytes) > MAX_PROMPT_BYTES:
        return {"ok": False, "answer": None, "error": "prompt_too_large"}

    try:
        binary = resolve_cli_binary(config, engine)
    except ValueError:
        return {"ok": False, "answer": None, "error": "invalid_binary"}

    data_dir = Path(data_dir)
    runs_root = Path(config.get("cli_runs_dir") or (data_dir / "cli-runs"))
    runs_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    runs_root.chmod(0o700)

    run_dir = Path(tempfile.mkdtemp(prefix=f"job-{engine}-", dir=str(runs_root)))
    run_dir.chmod(0o700)
    try:
        work_dir = run_dir / "work"
        work_dir.mkdir(mode=0o700)
        tmp_dir = run_dir / "tmp"
        tmp_dir.mkdir(mode=0o700)
        results_job_dir = run_dir / "results"
        results_job_dir.mkdir(mode=0o700)
        cli_home = run_dir / "cli-home"
        cli_home.mkdir(mode=0o700)
        if engine != "claude":
            schema_path = write_cli_output_schema(run_dir / "schema.json")
        result_path = run_dir / "resultado.json"

        staged_image = None
        if media_path and engine == "codex":
            staged_image = stage_job_image(media_path, media_dir, work_dir)

        timeout = float(config.get("cli_timeout", 90))
        model = config.get("model") or None
        allowed_url_hosts = config.get("allowed_url_hosts")

        if engine == "codex":
            cmd = build_codex_command(
                binary,
                schema_path,
                result_path,
                model=model,
                image_path=staged_image,
            )
            stdin_bytes = prompt_bytes
        elif engine == "claude":
            cmd = build_claude_command(binary, model=model)
            stdin_bytes = prompt_bytes
        else:
            cmd = build_antigravity_command(
                binary,
                schema_path,
                timeout=timeout,
                sandbox=True,
                model=model,
            )
            stdin_bytes = build_antigravity_stdin(prompt)
            if len(stdin_bytes) > MAX_PROMPT_BYTES + 2048:
                return {"ok": False, "answer": None, "error": "prompt_too_large"}

        env = build_cli_env(
            config,
            engine,
            cli_home=cli_home,
            tmp_dir=tmp_dir,
            results_dir=results_job_dir,
            job_id=job_id,
        )
        if engine == "codex":
            write_codex_security_profile(env["CODEX_HOME"])
            if runner is None:
                if not Path(binary).is_file() or not os.access(binary, os.X_OK):
                    return {"ok": False, "answer": None, "error": "cli_unavailable"}
                if not await verify_codex_isolation(binary):
                    return {"ok": False, "answer": None, "error": "context_isolation_unverified"}
                auth_source = config.get("codex_auth_file") or (Path.home() / ".codex" / "auth.json")
                if not copy_codex_auth(auth_source, Path(env["CODEX_HOME"]) / "auth.json"):
                    return {"ok": False, "answer": None, "error": "cli_auth_unavailable"}

        try:
            if runner is None:
                returncode, stdout_data, stderr_data = await default_subprocess_runner(
                    cmd,
                    stdin_bytes=stdin_bytes,
                    cwd=work_dir,
                    env=env,
                    timeout=timeout,
                    sandbox_root=run_dir,
                    package_root=Path(__file__).resolve().parent,
                    runtime_root=Path(sys.prefix).resolve(),
                )
            else:
                returncode, stdout_data, stderr_data = await runner(
                    cmd,
                    stdin_bytes=stdin_bytes,
                    cwd=work_dir,
                    env=env,
                    timeout=timeout,
                )
        except SandboxUnavailable:
            return {"ok": False, "answer": None, "error": "sandbox_unavailable"}
        except TimeoutError:
            log.warning("CLI execution timed out for engine=%s", engine)
            return {"ok": False, "answer": None, "error": "timeout"}
        except asyncio.CancelledError:
            raise
        except ValueError as err:
            if "exceeded limit" in str(err):
                return {"ok": False, "answer": None, "error": "output_too_large"}
            return {"ok": False, "answer": None, "error": "cli_exec_error"}
        except OSError as err:
            log.warning("CLI binary invocation failed for engine=%s: %s", engine, type(err).__name__)
            return {"ok": False, "answer": None, "error": "cli_unavailable"}

        stdout_text = stdout_data.decode("utf-8", errors="replace")
        stderr_text = stderr_data.decode("utf-8", errors="replace")

        if engine == "codex":
            if returncode != 0:
                err_code = classify_cli_error(returncode, stdout_text, stderr_text)
                log.warning(
                    "Codex CLI failed (code=%s, category=%s)",
                    returncode,
                    err_code,
                )
                return {"ok": False, "answer": None, "error": err_code}
            parsed = parse_codex_output(
                result_path,
                allowed_dir=run_dir,
                allowed_url_hosts=allowed_url_hosts,
            )
            if not parsed["ok"]:
                log.warning("Codex output validation failed: %s", parsed["error"])
            return _resolve_job_actions(
                parsed,
                results_job_dir,
                job_id,
                allowed_url_hosts=allowed_url_hosts,
            )

        parser = parse_claude_output if engine == "claude" else parse_antigravity_output
        parsed = parser(
            stdout_data,
            returncode=returncode,
            stderr_text=stderr_text,
            allowed_url_hosts=allowed_url_hosts,
        )
        if not parsed["ok"]:
            log.warning(
                "CLI failed (engine=%s, code=%s, category=%s)",
                engine,
                returncode,
                parsed["error"],
            )
        return _resolve_job_actions(
            parsed,
            results_job_dir,
            job_id,
            allowed_url_hosts=allowed_url_hosts,
        )
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


async def probe_cli(engine, binary=None, *, timeout=10, runner=None):
    if not isinstance(engine, str) or engine not in SUPPORTED_ENGINES:
        raise ValueError(f"Unsupported engine: {engine}")
    binary = binary or DEFAULT_BINARIES[engine]
    if not isinstance(binary, str) or not Path(binary).is_absolute():
        raise ValueError("CLI binary path must be absolute")
    exec_runner = runner or default_subprocess_runner
    with tempfile.TemporaryDirectory(prefix=f"probe-{engine}-") as tmp:
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": tmp,
            "TMPDIR": tmp,
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
        }
        rc_v, out_v, err_v = await exec_runner([binary, "--version"], stdin_bytes=b"", cwd=Path(tmp), env=env, timeout=timeout)
        if rc_v != 0:
            raise RuntimeError(f"{engine} --version failed with exit code {rc_v}")
        version_text = (out_v + err_v).decode("utf-8", errors="replace").strip()

        help_cmd = [binary, "exec", "--help"] if engine == "codex" else [binary, "--help"]
        rc_h, out_h, err_h = await exec_runner(help_cmd, stdin_bytes=b"", cwd=Path(tmp), env=env, timeout=timeout)
        if rc_h != 0:
            raise RuntimeError(f"{engine} --help failed with exit code {rc_h}")
        help_text = (out_h + err_h).decode("utf-8", errors="replace")

        required_flags = {
            "codex": ("--output-schema", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check", "--sandbox"),
            "claude": ("--print", "--bare", "--tools", "--no-session-persistence", "--output-format", "--json-schema"),
            "antigravity": ("--input-format", "--output-format", "--json-schema", "--print-timeout", "--sandbox"),
        }[engine]
        help_flags = set(re.findall(r"(?<![\w-])--[\w-]+", help_text))
        missing = [flag for flag in required_flags if flag not in help_flags]
        if missing:
            raise RuntimeError(f"{engine} missing required flags: {missing}")

        return {
            "engine": engine,
            "binary": binary,
            "version": version_text.splitlines()[0] if version_text else "",
            "sandbox_flag": "--sandbox" in help_flags,
            "multimodal_flag": "--image" in help_text if engine == "codex" else False,
            "context_isolation_verified": False,
        }
