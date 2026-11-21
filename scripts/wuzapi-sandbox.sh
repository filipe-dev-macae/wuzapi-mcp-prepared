#!/usr/bin/env bash
set -euo pipefail
umask 077

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME="$ROOT/.local-runtime"
SOURCE="$RUNTIME/source"
SECRETS="$RUNTIME/secrets"
BIN="$RUNTIME/bin/wuzapi"
PYTHON="$ROOT/.venv/bin/python"
UPSTREAM_COMMIT="${WUZAPI_UPSTREAM_COMMIT:-}"

need() {
  command -v "$1" >/dev/null 2>&1 || {
    printf 'Dependência ausente: %s\n' "$1" >&2
    exit 1
  }
}

create_config() {
  install -d -m 700 "$RUNTIME" "$RUNTIME/bin" "$RUNTIME/catalog" \
    "$RUNTIME/data" "$RUNTIME/logs" "$RUNTIME/pids" "$SECRETS"
  RUNTIME="$RUNTIME" "$PYTHON" - <<'PY'
from pathlib import Path
import os
import secrets
import sys

root = Path(os.environ["RUNTIME"])
secrets_dir = root / "secrets"
admin_file = secrets_dir / "admin-token"
wuzapi_env = secrets_dir / "wuzapi.env"
mcp_env = secrets_dir / "mcp.env"

backend_pair = (admin_file.exists(), wuzapi_env.exists())
if backend_pair == (False, False):
    admin = secrets.token_urlsafe(32)
    encryption = secrets.token_hex(16)  # 32 ASCII bytes, as expected by Go AES-256.
    admin_file.write_text(admin + "\n")
    wuzapi_env.write_text(
        f"WUZAPI_ADMIN_TOKEN={admin}\n"
        f"WUZAPI_GLOBAL_ENCRYPTION_KEY={encryption}\n"
        "WUZAPI_AUTO_PRESENCE=unavailable\n"
        "TZ=America/Sao_Paulo\n"
        "LOG_LEVEL=info\n"
    )
elif backend_pair != (True, True):
    sys.exit("Configuração WuzAPI parcial; arquivos existentes foram preservados.")

if not mcp_env.exists():
    mcp_env.write_text(
        f"WUZAPI_BASE_URL=http://127.0.0.1:8081\n"
        f"WUZAPI_ADMIN_TOKEN_FILE={admin_file}\n"
        f"MCP_CLIENTS_FILE={secrets_dir / 'mcp-clients.json'}\n"
        "MCP_PUBLIC_URL=http://127.0.0.1:8082\n"
        "MCP_HOST=127.0.0.1\n"
        "MCP_PORT=8082\n"
        f"WUZAPI_SOURCE_DIR={root / 'catalog'}\n"
    )
for path in (admin_file, wuzapi_env, mcp_env):
    os.chmod(path, 0o600)
PY

  local clients="$SECRETS/mcp-clients.json"
  local key="$SECRETS/sandbox-local.key"
  if [[ ! -e "$clients" && ! -e "$key" ]]; then
    "$PYTHON" -m wuzapi_mcp.keys create sandbox-local --file "$clients" \
      --scopes read --instances '*'
  elif [[ ! -f "$clients" || ! -f "$key" ]]; then
    printf 'Configuração MCP parcial; arquivos existentes foram preservados.\n' >&2
    exit 1
  fi
  chmod 600 "$clients" "$key"
}

setup() {
  if [[ ! "$UPSTREAM_COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
    printf 'Defina WUZAPI_UPSTREAM_COMMIT com o SHA completo da revisão oficial verificada.\n' >&2
    exit 1
  fi
  need git
  need go
  need curl
  [[ -x "$PYTHON" ]] || {
    printf 'Ambiente Python do projeto ausente: %s\n' "$PYTHON" >&2
    exit 1
  }
  install -d -m 700 "$RUNTIME" "$RUNTIME/bin" "$RUNTIME/catalog"
  if [[ ! -d "$SOURCE/.git" ]]; then
    git clone --depth 1 https://github.com/asternic/wuzapi.git "$SOURCE"
  elif [[ "$(git -C "$SOURCE" remote get-url origin 2>/dev/null || true)" != \
          "https://github.com/asternic/wuzapi.git" ]]; then
    printf 'O checkout local não é o repositório oficial esperado; nenhuma alteração feita.\n' >&2
    exit 1
  fi
  if [[ -n "$(git -C "$SOURCE" status --porcelain)" ]]; then
    printf 'Checkout upstream local contém alterações; foi preservado sem sobrescrita.\n' >&2
    exit 1
  fi
  git -C "$SOURCE" fetch --depth 1 origin "$UPSTREAM_COMMIT"
  git -C "$SOURCE" checkout --detach "$UPSTREAM_COMMIT"
  (
    cd "$SOURCE"
    go test ./...
    CGO_ENABLED=0 GOMAXPROCS=2 go build -o "$BIN" .
  )
  "$PYTHON" -m wuzapi_mcp.catalog "$SOURCE" "$UPSTREAM_COMMIT" \
    "$RUNTIME/catalog/mcp-operations.json"
  create_config
  chmod 700 "$RUNTIME" "$RUNTIME/bin" "$RUNTIME/catalog" "$RUNTIME/data" \
    "$RUNTIME/logs" "$RUNTIME/pids" "$SECRETS"
  printf 'Setup pronto. Código upstream: %s\nRuntime privado: %s\n' \
    "$UPSTREAM_COMMIT" "$RUNTIME"
}

pid_matches() {
  local pid="$1" marker="$2"
  [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null || return 1
  [[ -r "/proc/$pid/cmdline" ]] || return 1
  tr '\0' ' ' < "/proc/$pid/cmdline" | grep -Fq -- "$marker"
}

start_one() {
  local name="$1" marker="$2"
  shift 2
  local pidfile="$RUNTIME/pids/$name.pid"
  if [[ -f "$pidfile" ]]; then
    local oldpid
    oldpid="$(cat "$pidfile")"
    if pid_matches "$oldpid" "$marker"; then
      return 0
    fi
    rm -f "$pidfile"
  fi
  nohup "$@" >>"$RUNTIME/logs/$name.log" 2>&1 </dev/null &
  printf '%s\n' "$!" > "$pidfile"
  chmod 600 "$pidfile"
}

wait_http() {
  local url="$1" label="$2"
  for _ in $(seq 1 40); do
    if curl --silent --show-error --fail --max-time 2 "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.5
  done
  printf '%s não respondeu; consulte o log local correspondente em %s/logs\n' \
    "$label" "$RUNTIME" >&2
  return 1
}

start() {
  [[ -x "$BIN" && -f "$SECRETS/wuzapi.env" && -f "$SECRETS/mcp.env" && \
     -f "$SECRETS/mcp-clients.json" && -f "$SECRETS/sandbox-local.key" ]] || {
    printf 'Execute primeiro: %s setup\n' "$0" >&2
    exit 1
  }
  (
    set -a
    # Arquivo gerado pelo setup, com permissões 600.
    source "$SECRETS/wuzapi.env"
    set +a
    start_one wuzapi "$BIN" "$BIN" -address=127.0.0.1 -port=8081 \
      -datadir="$RUNTIME/data" -logtype=json -autopresence=unavailable
  )
  wait_http http://127.0.0.1:8081/health WuzAPI
  start_one mcp 'wuzapi_mcp.server' env \
    WUZAPI_MCP_ENV_FILE="$SECRETS/mcp.env" "$PYTHON" -m wuzapi_mcp.server
  wait_http http://127.0.0.1:8082/healthz MCP
  printf 'WuzAPI e MCP ativos apenas em 127.0.0.1; nenhuma instância WhatsApp foi pareada.\n'
}

stop_one() {
  local name="$1" marker="$2" pidfile="$RUNTIME/pids/$name.pid" pid
  [[ -f "$pidfile" ]] || return 0
  pid="$(cat "$pidfile")"
  if ! pid_matches "$pid" "$marker"; then
    rm -f "$pidfile"
    return 0
  fi
  kill -TERM "$pid"
  for _ in $(seq 1 20); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.25
  done
  if kill -0 "$pid" 2>/dev/null; then
    printf '%s ainda está encerrando; não foi terminado à força.\n' "$name" >&2
  else
    rm -f "$pidfile"
  fi
}

stop() {
  stop_one mcp 'wuzapi_mcp.server'
  stop_one wuzapi "$BIN"
  printf 'Solicitado encerramento local; nenhuma sessão do WhatsApp foi manipulada.\n'
}

status() {
  local failed=0
  for entry in 'WuzAPI http://127.0.0.1:8081/health' 'MCP http://127.0.0.1:8082/healthz'; do
    local label="${entry%% *}" url="${entry#* }"
    if curl --silent --show-error --fail --max-time 2 "$url"; then
      printf '\n%s: disponível em localhost\n' "$label"
    else
      printf '%s: indisponível em localhost\n' "$label"
      failed=1
    fi
  done
  return "$failed"
}

case "${1:-}" in
  setup) setup ;;
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  *) printf 'Uso: %s {setup|start|stop|restart|status}\n' "$0" >&2; exit 2 ;;
esac
