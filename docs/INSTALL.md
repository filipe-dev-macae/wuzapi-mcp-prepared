# Instalação em desenvolvimento e VPS

Use Python 3.12 com suporte a venv e Git. Os exemplos usam a conta fictícia `wuzapi-service`,
o checkout `/opt/exemplo-wuzapi/mcp` e o domínio reservado
`mcp.example.invalid`. Substitua esses valores pelos seus antes de instalar.

## Desenvolvimento local

Abra um checkout limpo do adaptador. Crie um ambiente virtual por pacote.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install -e . --no-deps
.venv/bin/pytest -q
(
  cd attendance
  python3.12 -m venv .venv
  .venv/bin/pip install -r requirements.lock
  .venv/bin/pip install -e . --no-deps
  .venv/bin/pytest -q
)
```

As suítes usam fixtures e transportes simulados. Para executar o MCP
localmente, instale o WuzAPI conforme a seção abaixo, copie `.env.example`
para `.env`, ajuste os caminhos e execute `.venv/bin/python -m wuzapi_mcp.server`.
Mantenha o WuzAPI e o MCP em loopback. Informe em `WUZAPI_SOURCE_DIR` o
diretório que contém `mcp-operations.json` da revisão instalada. Se o arquivo
estiver ausente, o MCP usa o catálogo empacotado, que pode divergir do servidor.

`WUZAPI_ADMIN_TOKEN_FILE` e `MCP_CLIENTS_FILE` são obrigatórios para iniciar o
MCP. As variáveis de runtime, checkout, Go e chave de monitoramento servem à
manutenção na VPS. `WUZAPI_MCP_ENV_FILE` permite selecionar um arquivo fora
do checkout. O atendimento, a publicação HTTPS e o timer de atualização
são opcionais.

## Preparar a VPS

Use Linux com systemd, Python 3.12, suporte a venv, Git e Go na versão que o
`go.mod` da revisão WuzAPI selecionada exige. Instale FFmpeg se precisar de
conversão de mídia. Obtenha as ferramentas de fontes oficiais e confira os
checksums publicados para seu sistema e arquitetura. Os comandos de build
abaixo assumem Go acessível em `PATH`. Use uma conta Linux dedicada e sem
sudo. O administrador deve preparar seu diretório de checkout e ativar
`loginctl enable-linger wuzapi-service` para execução após logout e reboot.

Na conta dedicada, obtenha o código do adaptador, instale-o conforme a
seção de desenvolvimento e copie `.env.example` como referência. Para os
templates systemd, mantenha o runtime WuzAPI em `$HOME/wuzapi` ou ajuste
todos os caminhos correspondentes, inclusive os de dados, catálogo e logs.

## WuzAPI separado do repositório MCP

Na conta dedicada, prepare o runtime:

```bash
umask 077
mkdir -p "$HOME/wuzapi/secrets" "$HOME/wuzapi/data" "$HOME/wuzapi/releases" "$HOME/wuzapi/logs"
git clone https://github.com/asternic/wuzapi.git "$HOME/wuzapi/source"
```

Escolha uma revisão oficial cujo layout de rotas e OpenAPI seja compatível
com o gerador do adaptador. Compile a revisão, gere o catálogo e monte uma
release. Se a geração falhar, interrompa a instalação e revise a
compatibilidade. Execute como a conta de serviço fictícia
`wuzapi-service`, a partir de `/opt/exemplo-wuzapi/mcp`:

```bash
git -C "$HOME/wuzapi/source" switch --detach REVISAO_UPSTREAM_VERIFICADA
task_commit=$(git -C "$HOME/wuzapi/source" rev-parse HEAD)
task_release="$HOME/wuzapi/releases/$task_commit"
mkdir "$task_release"
cd "$HOME/wuzapi/source"
CGO_ENABLED=0 GOMAXPROCS=2 go test ./...
CGO_ENABLED=0 GOMAXPROCS=2 go build -o "$task_release/wuzapi" .
cp -a static "$task_release/static"
cp API.md "$task_release/API.md"
printf '%s\n' "$task_commit" > "$task_release/UPSTREAM_COMMIT"
cd /opt/exemplo-wuzapi/mcp
.venv/bin/python -m wuzapi_mcp.catalog "$HOME/wuzapi/source" "$task_commit" "$task_release/mcp-operations.json"
ln -s "$task_release" "$HOME/wuzapi/current"
```

## Gerar segredos sem imprimi-los

Na conta de execução, execute uma única vez:

```bash
python3 - <<'PY'
from pathlib import Path
import os, secrets, shutil
os.umask(0o077)
root = Path.home() / 'wuzapi'
folder = root / 'secrets'
go_bin = shutil.which('go')
if not go_bin:
    raise SystemExit('Instale Go e ajuste PATH antes de continuar')
admin = secrets.token_urlsafe(32)
encryption = secrets.token_hex(16)
files = {
    'admin-token': admin + '\n',
    'wuzapi.env': f'WUZAPI_ADMIN_TOKEN={admin}\nWUZAPI_GLOBAL_ENCRYPTION_KEY={encryption}\nWUZAPI_AUTO_PRESENCE=unavailable\nTZ=America/Sao_Paulo\nLOG_LEVEL=info\n',
    'mcp.env': f'WUZAPI_BASE_URL=http://127.0.0.1:8081\nWUZAPI_ADMIN_TOKEN_FILE={folder}/admin-token\nMCP_CLIENTS_FILE={folder}/mcp-clients.json\nMCP_PUBLIC_URL=http://127.0.0.1:8082\nMCP_HOST=127.0.0.1\nMCP_PORT=8082\nWUZAPI_SOURCE_DIR={root}/current\nWUZAPI_RUNTIME_DIR={root}\nWUZAPI_MCP_PROJECT_DIR=/opt/exemplo-wuzapi/mcp\nWUZAPI_GO_BIN={go_bin}\nXDG_RUNTIME_DIR=/run/user/{os.getuid()}\nDBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{os.getuid()}/bus\n',
}
if any((folder / name).exists() for name in files):
    raise SystemExit('Configuração existente: não sobrescrita')
for name, value in files.items():
    with (folder / name).open('x') as output:
        output.write(value)
print('Segredos criados em arquivos privados; nenhum valor exibido.')
PY
```

**Não gere outra chave de criptografia
para os dados existentes**: isso pode impedir a recuperação de valores cifrados.

Crie uma chave de menor privilégio por cliente. O comando grava o segredo em um arquivo `.key` privado. Crie primeiro a chave local de monitoramento:

```bash
cd /opt/exemplo-wuzapi/mcp
.venv/bin/python -m wuzapi_mcp.keys create mcp-probe \
  --file "$HOME/wuzapi/secrets/mcp-clients.json" --scopes read
```

Depois de iniciar os serviços, use uma chave administrativa dedicada apenas
para provisionar instâncias quando autorizado. Para clientes comuns, crie
chaves com `--instances ID_DA_INSTANCIA` e apenas os escopos necessários,
por exemplo `read` para consulta. Para o atendimento completo, use
`read send write` com uma única instância. Presença e marcação de leitura
exigem `write` e reações exigem `send`. Download de mídia por MCP fica
bloqueado. Mantenha `require_link_preview: false` e valide os
[bloqueios no destino](SECURITY.md#bloqueios-no-destino) antes de publicar.
Confira em `list_instances` se cada chave vê somente a instância esperada.

## Instalar o atendimento opcional

Crie previamente a conta Linux `atendimento-exemplo`. Como administrador do
host, prepare o diretório privado de configuração; os comandos de instalação do
pacote e execução do backend abaixo são feitos pela conta de serviço, sem `sudo`:

```bash
sudo install -d -o atendimento-exemplo -g atendimento-exemplo -m 0700 /etc/exemplo-atendimento
```

Na conta de serviço, instale o pacote e os modelos com caminhos relativos ao
diretório atual:

```bash
cd /opt/exemplo-wuzapi/mcp/attendance
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install --no-deps -e .
.venv/bin/pytest -q
install -m 0600 deploy/config.example.json /etc/exemplo-atendimento/config.json
install -m 0600 deploy/POLICY.md /etc/exemplo-atendimento/POLICY.md
```

Gere `hmac.key` e `action.key` como tokens de texto com 32 bytes de entropia,
sem imprimir ou sobrescrever arquivos existentes:

```bash
python3 - <<'PY'
from pathlib import Path
import os, secrets
root = Path('/etc/exemplo-atendimento')
os.umask(0o077)
for name in ('hmac.key', 'action.key'):
    path = root / name
    if path.exists():
        raise SystemExit(f'{name} já existe; não foi sobrescrito')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='ascii') as output:
        output.write(secrets.token_urlsafe(32) + '\n')
print('Chaves locais criadas; nenhum valor foi exibido.')
PY
```

Como a conta do WuzAPI, crie uma chave MCP `attendance-service`, restrita a
`read send write` e à instância atendida. Transfira somente o `.key` resultante
para o atendimento; não copie nem compartilhe o registro inteiro:

```bash
cd /opt/exemplo-wuzapi/mcp
.venv/bin/python -m wuzapi_mcp.keys create attendance-service \
  --file "$HOME/wuzapi/secrets/mcp-clients.json" \
  --scopes read send write --instances ID_DA_INSTANCIA
```

Como administrador, instale o arquivo privado gerado (ajuste o caminho de origem
ao diretório home real da conta WuzAPI):

```bash
sudo install -o atendimento-exemplo -g atendimento-exemplo -m 0600 \
  /home/wuzapi-service/wuzapi/secrets/attendance-service.key \
  /etc/exemplo-atendimento/mcp.key
```

Para avaliar o despacho por Codex, configure `"engine": "codex"`, instale
Codex CLI e Bubblewrap de fontes verificadas e autentique uma conta dedicada.
Use um caminho absoluto em `"cli_bin"` e configure `"allowed_url_hosts"`
somente para os domínios HTTPS necessários. A lista vazia bloqueia links.
Claude Code e Antigravity têm adaptadores exercitados com runners simulados.
Em uma implementação futura de execução real, o modo bare do Claude exige
chave de API do Claude Console e pode gerar cobranças por uso da API.
O despacho real para Claude exige autenticação isolada e verificação própria.
Antigravity permanece bloqueado até que suas ferramentas gerais possam ser
restringidas e verificadas. O canário do Codex é específico desse executor.

**Isolamento operacional obrigatório**: como `-s read-only` no Codex apenas restringe escritas e `--sandbox` no `--help` do CLI não prova por si só bloqueio de leitura de arquivos do mesmo usuário Linux, mantenha `"context_isolation_verified": false` e `"dispatch_enabled": false` até configurar e comprovar no host de destino (com canário sintético) que o subprocesso do CLI não consegue ler as chaves do backend (`/etc/exemplo-atendimento/*.key`) nem o banco SQLite. Só o booleano `true` após essa verificação operacional habilita o gate de despacho.

Depois de conferir que configuração e chaves estão presentes e que o despacho
continua desabilitado, instale a unidade como administrador do host. Ajuste
conta e caminhos antes de ativá-la; ela é separada dos serviços de usuário do
MCP e do WuzAPI:

```bash
sudo install -o root -g root -m 0644 \
  /opt/exemplo-wuzapi/mcp/attendance/deploy/attendance.service \
  /etc/systemd/system/attendance.service
sudo systemctl daemon-reload
sudo systemctl enable --now attendance.service
```

A unidade cria `/var/lib/exemplo-atendimento` para a conta de serviço com
permissões `0700`. Se mudar o diretório de estado, ajuste também
`StateDirectory=` e os caminhos da unidade e da configuração.

Consulte os requisitos e a validação pendente em
[atendimento](../attendance/README.md).

### Vincular um SQLite legado à instância

A inicialização vincula apenas um SQLite criado em um caminho novo. Um arquivo
preexistente sem vínculo válido ou vinculado a outra instância impede o startup
antes de alterações na base. A migração é manual.

Com o serviço de atendimento parado e sem outros processos usando a base,
revise manualmente a procedência da base, dos contatos e das mídias antes de
usar `--confirm-instance`. Um `instance_id` explícito e divergente em
`events` ou `activity` impede a migração. IDs ausentes ou nulos são aceitos
após a confirmação. O comando não infere vínculo pelo histórico nem comprova
a procedência dos registros sem ID ou das transcrições, cuja tabela não tem
coluna `instance_id`.
Faça um backup operacional do estado antes de prosseguir. Como conta de serviço, a partir de `/opt/exemplo-wuzapi/mcp/attendance`,
execute:

```bash
.venv/bin/python -m attendance_core.instance_db \
  --config /etc/exemplo-atendimento/config.json \
  --database /var/lib/exemplo-atendimento/bridge.sqlite \
  --confirm-instance 'ID_DA_INSTANCIA' \
  --backup /var/lib/exemplo-atendimento/bridge-antes-do-vinculo.sqlite
```

Substitua `ID_DA_INSTANCIA` pelo valor literal do único item de `instance_ids`.
Escolha um caminho de backup novo em um diretório privado já existente. O
comando cria uma cópia SQLite consistente com permissões `0600`, verifica
`PRAGMA quick_check` e só então grava o vínculo em transação. A cópia contém
apenas o banco. Guarde também o backup operacional das mídias. Se houver
arquivos auxiliares SQLite (`-wal`, `-shm` ou `-journal`), a inicialização e
a migração são recusadas. Revise o estado offline e preserve esses arquivos
durante a recuperação. Se o comando falhar,
inspecione qualquer cópia criada e use um destino novo para uma nova tentativa.

## Serviços do usuário

Os templates em `deploy/` assumem o código em `/opt/exemplo-wuzapi/mcp` e a execução
em `$HOME/wuzapi`. Ajuste os templates antes de instalá-los em outros caminhos.

```bash
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
mkdir -p "$HOME/.config/systemd/user"
cp /opt/exemplo-wuzapi/mcp/deploy/*.service /opt/exemplo-wuzapi/mcp/deploy/*.timer "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now wuzapi.service wuzapi-mcp.service
systemctl --user enable --now wuzapi-backup.timer
```

Confira `systemctl --user status wuzapi.service wuzapi-mcp.service` e use o
cliente de consulta em `CONNECTORS.md`. Para comandos de manutenção fora do
systemd, informe o arquivo de configuração:

```bash
cd /opt/exemplo-wuzapi/mcp
WUZAPI_MCP_ENV_FILE="$HOME/wuzapi/secrets/mcp.env" \
  .venv/bin/python -m wuzapi_mcp.maintenance backup
```

Confira os caminhos, crie a chave MCP privada de monitoramento e teste um backup
antes de habilitar o timer de atualização. Veja [operação](OPERATIONS.md).

## Publicação por Cloudflare Tunnel

Quando houver autorização para publicar, crie um túnel **remotamente gerenciado**, dedicado ao MCP, configure o
ingress conforme `deploy/cloudflare-ingress.example.json`, ajuste `MCP_PUBLIC_URL`
para a URL HTTPS do MCP sem o sufixo `/mcp` e configure o CNAME proxied do
subdomínio para `<ID_DO_TUNEL>.cfargotunnel.com`. Não sobrescreva registros existentes.

Instale o binário oficial `cloudflared` em `.toolchains/cloudflared`, confira
o checksum oficial do release e permita execução pela conta de serviço definida
na instalação.
Armazene o token do túnel em `$HOME/wuzapi/secrets/cloudflared-token`, com
permissão `600`, e habilite `wuzapi-tunnel.service`. O serviço usa `--token-file`;
não inclua o token diretamente no comando, em arquivos versionados ou em URLs.
