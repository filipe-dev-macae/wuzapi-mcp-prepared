# Atendimento WuzAPI

Backend de atendimento independente para WhatsApp via WuzAPI e MCP, com execução local não interativa via **Codex CLI** (`codex`) somente quando o isolamento é comprovado. Os adaptadores de Claude Code (`claude`) e Google Antigravity (`agy`) são exercitados com runners simulados.

Os exemplos mantêm o despacho desabilitado e fechado por padrão (`dispatch_enabled=false`, `context_isolation_verified=false`, `policy_approved=false`, `allow_all_private=false`, `allow_manager=false`, `allowed_chats=[]`, `allowed_url_hosts=[]`).

## Arquitetura

```text
WhatsApp → WuzAPI → webhook assinado (<= 8 MiB) → backend de atendimento → fila SQLite
                                                        ↓
                                                 CLI escolhido por empresa (codex / agy)
                                                        ↓
                                                   ações em JSON
                                                        ↓
                                            validação e autorização no backend
                                                        ↓
                                                   MCP → WuzAPI → WhatsApp
```

O backend roda como conta de serviço dedicada, sem `sudo`, com banco SQLite e diretórios próprios. Cada processo de atendimento vincula uma única instância (`len(instance_ids) == 1`). Em operação real, o executor permitido é `engine="codex"`; Claude Code e Antigravity permanecem bloqueados para despacho real.

O CLI tem exclusivamente o papel de interpretar a conversa e propor ações estruturadas em JSON. O backend valida o schema e a allowlist de hosts de URLs, resolve destinatário e identificadores a partir do evento autenticado original, aplica as travas de horário comercial, pausa humana e deduplicação, e executa os envios pelo adaptador MCP.

### Limites de entrada

- `POST /webhook`: exige assinatura HMAC-SHA256 em `x-hmac-signature` e aplica o limite único `MAX_BODY = 8 MiB` (`8 * 1024 * 1024` bytes, compartilhado entre `bridge.py` e `attendance_bridge.py`), rejeitando com HTTP `413` antes de acumular bytes além do teto.
- `POST /action`: exige `Authorization: Bearer` e aplica limite de `1 MiB` (`MAX_ACTION_BODY`).

### Isolamento, limitações reais de sandbox e execução não interativa

- **Gate estrito `context_isolation_verified`**: validado com `type(value) is bool` em `settings()`, `verify_dispatch_gate()`, `Bridge.step()` e `run_cli_turn()`. Valores não booleanos (`"false"`, `"true"`, `1`, `0`, `null`) falham fechado com `ValueError`. Mesmo com o valor booleano `true`, cada chamada Codex real repete canários de isolamento antes de iniciar o modelo; qualquer falha bloqueia o turno.
- **Sandbox externo do Codex**: cada chamada roda dentro de `bwrap`/namespaces com home e checkout do host ocultos; somente `/usr` e arquivos de runtime em leitura, o código do backend de atendimento em leitura e o diretório temporário do trabalho são montados. O perfil de permissões Codex nega leitura da raiz e do `CODEX_HOME`, permite leitura do workspace e escrita apenas em `results/` do trabalho; shell sem rede e `web_search` desativado. O token de login do Codex é copiado para o `CODEX_HOME` efêmero com modo `0600`, não entra no prompt nem no ambiente do shell, e o diretório é removido ao terminar.
- **Canários operacionais sem modelo**: `verify_codex_isolation()` exige `bwrap` e confirma que o subprocesso não vê o home/checkout do host, não lê uma credencial sintética, não grava no workspace, consegue gravar somente o diretório de resultados e não consegue abrir socket de loopback. Em Linux sem `bwrap`, a chamada falha fechado. `probe_cli` continua sendo apenas uma inspeção de flags e não declara isolamento verificado.
- **Antigravity desativado para execução real**: a observação anterior de ferramentas gerais (incluindo ferramentas MCP/mensagens) não foi resolvida por uma política comprovável. `run_cli_turn()` recusa Antigravity sem runner simulado; `--sandbox` sozinho não é aceito como prova de isolamento.
- **Uma execução por trabalho**: cada evento elegível inicia um subprocesso novo, sem shell do backend (`asyncio.create_subprocess_exec`), com caminho absoluto do binário, ambiente allowlistado, home/results exclusivos (`0700`) removidos ao final do turno. A sandbox externa também impede que comandos derivados leiam `hmac.key`, `action.key`, `mcp.key`, banco SQLite ou configurações fora do trabalho.
- **Histórico controlado pelo backend**: o histórico recente e as solicitações anteriores pendentes (`earlier_history`) vêm do SQLite exclusivo do atendimento, vinculado a uma única instância. Na tabela `transcript`, o backend compara o `chat_jid` com a coluna `chat`. A tabela não tem coluna `instance_id`. Antes de confirmar o vínculo de uma base legada, revise manualmente a procedência da base e dos contatos. Registros sem ID e transcrições não permitem atribuição automática a uma instância.
- **Persistência antes do envio e idempotência**: o ID estável do trabalho (`job_id = "wuzapi-" + event_key`) e o resultado validado (`answer`) são gravados no SQLite antes de iniciar qualquer chamada ao MCP. Todas as operações com efeito de mensagem ou reação (`text`, `buttons`, `carousel` e `react`) persistem chave estável (`AVBOT...`), digest em `action_payload`, vínculo em `event_outgoing` e estado `attempting` → `accepted` / `uncertain` em `outgoing`, impedindo replay cego após timeout, falha ou reinício.
- **Troca explícita de provedor**. Para trocar o executor, drene ou reconcilie a fila. O despacho real exige Codex com canários aprovados.

## Contratos dos CLIs

### Codex CLI (`engine="codex"`, padrão)

Contrato de execução esperado. Valide as flags e os canários da versão instalada:

```bash
/usr/local/bin/codex -a never exec --ephemeral --skip-git-repo-check --output-schema /job/schema.json -o /job/resultado.json -
```

- O CLI pai usa exclusivamente a configuração efêmera do trabalho e autenticação de conta em `CODEX_HOME`; não herda configuração, MCP servers nem chaves de API do usuário.
- Entrada enviada via `stdin`; modelo opcional via `-m <model>`. O backend não injeta chave de API paga.
- Lê exclusivamente o arquivo final `-o resultado.json` no diretório privado da execução. A política `wuzapi-bridge` aplicada aos comandos do modelo nega `CODEX_HOME`, a raiz do host e qualquer rede, exceto escrita na pasta isolada de resultados.
- Para fotos prontas (`media_status="image_ready"`), valida e copia o JPEG do trabalho para o diretório temporário da execução (`0400`) e passa `--image /diretorio-privado/work/input.jpg`.

### Claude Code CLI (`engine="claude"`, bloqueado em execução real)

O adaptador envia o prompt exclusivamente por `stdin`. Usa `--print --bare --tools "" --no-session-persistence --output-format json --json-schema <schema JSON>` e aceita `--model` opcional. `--bare` suprime personalizações e descoberta de MCP, e o argumento vazio de `--tools` desabilita as ferramentas internas. O parser exige um resultado de sucesso com `structured_output`, valida o schema fechado e aplica as mesmas restrições de ações e destinatário. Fotos ficam indisponíveis neste modo.

O modo bare exige autenticação por chave de API do Claude Console (`ANTHROPIC_API_KEY` ou `apiKeyHelper`) e pode gerar cobranças por uso da API. O backend não carrega essa chave. A execução real permanece bloqueada até que haja autenticação isolada e verificação própria do executor no destino. O canário do Codex não libera o Claude. Para simulação, `claude_bin` aceita um caminho absoluto e tem precedência sobre `cli_bin`.

### Google Antigravity CLI (`engine="antigravity"`, bloqueado em execução real)

Contrato exercitado com runner simulado:

```bash
/usr/local/bin/agy -p --input-format stream-json --output-format stream-json --json-schema /diretorio-privado/schema.json --print-timeout 90s --sandbox
```

- Entrada enviada em linha única JSONL no `stdin`: `{"event":"user","message":{"content":"..."}}`, fechando `stdin` em seguida. Modelo opcional via `--model <model>`. `--sandbox` é sempre obrigatório (`antigravity_sandbox=false` é rejeitado).
- Esse contrato só é exercitado por testes com runner simulado. A rota de execução real retorna `context_isolation_unverified` até que o conjunto de ferramentas gerais, inclusive MCP, seja comprovadamente restringido e o isolamento seja verificado para o Antigravity. O modo headless exige credenciais em cache de um login interativo anterior.
- Exige código de saída `0`, um único evento terminal `result` com `status == "SUCCESS"` e extrai `structured_output`.
- **Limitação multimodal comprovada**: o `--help` da versão instalada do `agy` oferece `--input-format`, `--output-format`, `--json-schema`, `--print-timeout` e `--sandbox`, mas **não oferece opção comprovada de entrada de imagem** no modo headless `stream-json`. Por isso, `antigravity_multimodal_enabled` deve permanecer `false`; ativar `antigravity_multimodal_enabled=true` falha fechado na configuração e no runner (`multimodal_unsupported`), impedindo execução sem a imagem. No modo Antigravity, fotos `image_ready` são sempre marcadas como `media_status="media_unavailable"` para que o atendimento peça descrição em texto ou áudio curto.

### Falhas observáveis

Código de saída diferente de zero, arquivo ausente, schema inválido, múltiplos eventos terminais, timeout, interrupção, erro de autenticação (`auth_error`) e limite de cota (`quota_exceeded`) são classificados e registrados no evento como `state="failed"` com código de erro sanitizado, sem expor dados pessoais ou tokens nos logs.

## Instalação e teste

Python 3.12+.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install --no-deps -e .
.venv/bin/python -m pytest -q
```

`deploy/config.example.json` e `deploy/POLICY.md` são modelos sanitizados. Configurações e chaves devem ter permissão `0600` e diretórios `0700`.

```sh
.venv/bin/wuzapi-attendance --config /etc/exemplo-atendimento/config.json --data /var/lib/exemplo-atendimento
```

### Testar uma configuração isolada

Comece com despacho desabilitado, banco vazio e destinatários ausentes. Para
verificações de integração, use um webhook sintético em memória e um MCP
simulado. Antes de qualquer despacho autorizado, configure uma chave MCP
dedicada com escopos `read send write` restritos à instância pretendida, confirme
o webhook privado e verifique os canários de isolamento sob o usuário do serviço.
Ambientes que hibernam ou encerram processos não garantem disponibilidade
contínua nem atendimento sem perda.

## Contrato de saída do agente e validação de URLs

O agente devolve exclusivamente JSON compatível com o schema de saída (`wuzapi_attendance.result.OUTPUT_SCHEMA`):

```json
{"actions":[{"operation":"text","body":{"Body":"Olá! Como posso ajudar?"}}]}
```

Para Structured Outputs, o Codex recebe `CLI_OUTPUT_SCHEMA`, um schema de transporte fechado sem campos de destinatário; os campos conhecidos mas irrelevantes à operação usam `null` e são removidos pelo parser antes da validação. Em seguida, `validate_actions()` aplica o contrato estrito por operação, rejeitando extras e qualquer tentativa de escolher destinatário. Esse schema evita objetos livres incompatíveis com o formato JSON estrito do provider.

`{"actions":[]}` encerra sem resposta ao cliente. Operações padrão: `text`, `buttons`, `carousel`, `react` e `handoff`. `local_carousel` é uma solicitação sem imagens, restrita ao perfil `studio-demo` quando `agent_id` e `local_carousel_manifest_file` estão configurados; sem essa configuração, o backend rejeita o pedido antes de enviar.

- O backend rejeita campos extras, destinatários (`Phone`, `Chat`, `chat_jid`, `instance_id`), IDs impostos pelo modelo (`Id`, `action_id`, `event_id`), operações desconhecidas e imagens base64 diretas na saída do modelo.
- **Validação de URLs e `allowed_url_hosts`**: URLs em botões (`cta_url`) e imagens/cards (`Image` e `Buttons`) devem ser estritamente `https://` absolutos, sem `userinfo`, espaços ou caracteres de controle. São rejeitados esquemas não-HTTPS (`http://`, `ftp://`, `file://`, `javascript:`, `data:`), literais de IP, IPs locais/privados/link-local e nomes de loopback/rede interna (`localhost`, `*.local`, `*.internal`, etc.). Além disso, o backend valida o host contra a allowlist configurável `allowed_url_hosts`, que vem vazia (`[]`, fail closed) em `deploy/config.example.json` até o operador configurar os domínios permitidos (ex.: `["loja.example.invalid", "cdn.example.invalid"]`).
- Destinatário, `Id` de correlação (`AVBOT...`) e ID da mensagem alvo em `react` são resolvidos pelo backend a partir do evento original.

No perfil demo, o modelo pode solicitar somente o catálogo fixo `studio-demo-concepts`. O backend monta localmente o carrossel a partir de JPEGs verificados por manifesto e SHA-256, e então aplica as validações normais de `carousel`. A distribuição não inclui catálogo nem imagens do perfil. O exemplo público usa somente fixtures sintéticas em testes.

Para carrosséis com imagens processadas por script auxiliar fora da saída direta do modelo, use `wuzapi_attendance.result` com `ATTENDANCE_RESULTS_DIR` e `ATTENDANCE_JOB_ID` obrigatórios:

```sh
.venv/bin/python -m wuzapi_attendance.result < acoes.json
```

O helper recusa criar artefato sem `ATTENDANCE_JOB_ID`, valida o schema e a allowlist de hosts, grava `.json` e `.meta.json` de forma transacional (removendo ambos em caso de falha parcial) e devolve `{"actions_ref":"<32_hex>"}`. O consumidor local no backend exige metadata presente, válida, não expirada e vinculada ao `expected_job_id` da execução, desativando qualquer fallback remoto (`connector_url`) quando `expected_job_id` é conhecido.

### Fotos, áudio e cliente local

Para consultar status ou materializar foto localmente pelo cliente protegido (`wuzapi_attendance.client`):

```text
ATTENDANCE_URL=http://127.0.0.1:8090
ATTENDANCE_KEY_FILE=/etc/exemplo-atendimento/action.key
ATTENDANCE_MEDIA_DIR=/var/lib/exemplo-atendimento/agent-media
```

Em caso de erro HTTP, `wuzapi_attendance.client` nunca imprime o corpo bruto da resposta (que poderia conter segredos ou PII); retorna apenas JSON categorizado e redigido (`{"status": "error"|"uncertain", "error": "<categoria>", "http_status": <code>}`). O áudio (até 5 minutos) é transcrito antes da chamada ao CLI pelo worker `faster-whisper`. Fotos expiram em 24 horas.

## Backup, migração e rollback

```sh
.venv/bin/python -m wuzapi_attendance.backup snapshot /var/lib/exemplo-atendimento /backup/novo
.venv/bin/python -m wuzapi_attendance.backup restore /backup/novo /destino/vazio
```

1. **Antes do corte**: bloqueie novas execuções (`dispatch_enabled=false`), aguarde término de subprocessos CLI/mídia e pare o serviço. O lock exclusivo impede snapshot com consumidor ativo.
2. **Reconciliação**: falhas comprovadamente anteriores a qualquer envio (`outgoing` vazio para o evento) podem ser recolocadas em `pending` via `bridge.reconcile()`. Envios ou reações com estado `uncertain` em `outgoing` nunca são repetidos automaticamente.
3. **Prevenção de sessão duplicada**: nunca inicie duas cópias ativas conectadas à mesma identidade/sessão do WhatsApp.
4. **Rollback**: se for necessário reverter após novos envios, preserve a tabela `outgoing` atual para que o estado antigo não reenvie mensagens ou reações já entregues ao cliente.

## Múltiplas instâncias e números

Para novos imports, use o namespace público `wuzapi_attendance`. Ele encaminha
para os mesmos módulos de `attendance_core`, sem duplicar estado nem trocar a implementação.
O namespace Python `attendance_core`, a distribuição `attendance_core-attendance` e os comandos
`attendance_core-*` continuam como aliases de compatibilidade. Os novos executáveis são
`wuzapi-attendance`, `wuzapi-attendance-backup` e `wuzapi-attendance-connector`.
O nome de distribuição antigo é mantido deliberadamente para não exigir migração
de instalações `pip`; o campo `agent_id` de configurações existentes também não
é alterado pela troca de namespace.

Cada processo de atendimento aceita exatamente uma instância WuzAPI por configuração.
Para atender mais de um número, use uma unidade systemd distinta por instância
ou um container distinto quando houver suporte comprovado. Separe banco, config,
segredos, portas, diretórios e webhook de cada processo. Use credenciais MCP com
escopo por instância. Concorrência entre processos, failover, multi-tenancy num
único processo e atendimento sem perda ainda precisam de validação.

O escopo `write` autoriza presença, marcação de leitura e outras alterações na
instância permitida. Reações exigem `send`. Mantenha a chave no backend de
atendimento. A preparação de mídia depende dos bytes inline no evento.

## Containers

O Dockerfile e o Compose cobrem apenas o pacote de atendimento. A rota é
experimental e não tem suporte comprovado ao despacho. A imagem não inclui
Codex CLI nem Bubblewrap. O build e a execução do Compose não foram testados
nesta revisão. O contexto de build usa uma lista de arquivos permitidos.
O diretório privado `attendance/runtime/` entra somente como mount de leitura
no Compose e precisa ser preparado separadamente. Os caminhos de configuração
do exemplo systemd apontam para `/etc`, e os endereços de loopback dentro do
container pertencem ao próprio container. Qualquer avaliação do Compose
precisa ajustar os caminhos para `/config` e validar a rede separadamente.
Use systemd para instalação em VPS. Teste primeiro uma versão verificada do
Codex CLI e Bubblewrap no kernel e na conta de serviço do
destino. Mantenha o despacho desligado até comprovar isolamento e canários
com privilégios mínimos.

## Integrações externas

MCPs externos configurados para o Codex interativo do operador não são
herdados pelo subprocesso. O Codex CLI pai precisa de autenticação para
acessar o modelo. Os comandos-filhos seguem o perfil do sandbox, que restringe
rede e ferramentas e protege o arquivo de autenticação do CLI. Chaves do
backend ficam no backend. Para uma futura integração, implemente uma consulta
de leitura no backend com destino fixo, credencial dedicada, timeout e
validação da resposta. Injete apenas os campos necessários no contexto
ou encaminhe a tarefa para um operador autorizado fora do subprocesso.

Mantenha `require_link_preview: false`. Ações internas e HTTP rejeitam mídia remota
e prévias. Consulte os [bloqueios no destino](../docs/SECURITY.md#bloqueios-no-destino).
