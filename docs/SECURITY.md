# Segurança e permissões

## Identidade e escopos

Cada integração tem uma API Key aleatória com 32 bytes de entropia, enviada
como `Authorization: Bearer`. O verificador guarda SHA-256, nome do cliente,
escopos e IDs de instância permitidos. Uma cópia de entrega da chave fica em
arquivo `.key` privado; portanto o diretório de segredos também precisa ser
protegido. Configure cada chave com o menor conjunto de escopos e instâncias
necessário para a integração; não presuma que uma chave de exemplo tenha acesso
administrativo ou a todas as instâncias.

| Escopo | Acesso |
| --- | --- |
| `read` | Consultas, listagem e catálogo; alguns endpoints POST de consulta exigem `write` conservadoramente |
| `send` | Texto, botões, `/chat/send/*`, reações, votos e publicação de status |
| `write` | Pareamento, sessão, configurações e outras mutações não administrativas |
| `admin` | Criar, editar e excluir instâncias; configurações administrativas globais |

`admin` exige `instances: ["*"]`. As permissões não são hierárquicas: ter
`admin` não concede automaticamente `send` ou `read`. As ferramentas verificam
permissões no servidor a cada chamada, inclusive após revogação de uma chave.
Ferramentas podem continuar visíveis ao cliente, mas executar sem permissão falha.

Exemplo de cadastro, **somente com hash fictício**:

```json
[
  {
    "name": "sistema-leitura",
    "sha256": "<HASH_SHA256_DA_CHAVE>",
    "scopes": ["read"],
    "instances": ["ID_DA_INSTANCIA"]
  }
]
```

Crie a chave usando o CLI, que produz o hash e o arquivo `.key` automaticamente:

```bash
cd /opt/exemplo-wuzapi/mcp
.venv/bin/python -m wuzapi_mcp.keys create sistema-leitura \
  --file /opt/exemplo-wuzapi/runtime/secrets/mcp-clients.json \
  --scopes read --instances ID_DA_INSTANCIA
```

Para revogar:

```bash
.venv/bin/python -m wuzapi_mcp.keys revoke sistema-leitura \
  --file /opt/exemplo-wuzapi/runtime/secrets/mcp-clients.json
```

Para rotacionar sem revogar antes da migração, use `rotate-prepare`, atualize
e teste o cliente e conclua com `rotate-finish --client-updated`. O procedimento
é exclusivamente manual e preserva escopos/instâncias. `rotate-cancel` permite
abandonar a transição antes da conclusão. Comandos e recuperação em
[Rotação manual](ROTATION.md). Não revogue/recrie uma chave de produção como
primeira etapa de uma troca planejada.

## Segredos e rede

- Diretório de execução/segredos: `700`; arquivos de segredos: `600`.
- O servidor recusa arquivos de token/cadastro com acesso de grupo/outros.
- Credenciais WuzAPI ficam no servidor; não são recebidas como parâmetro do MCP.
- Respostas administrativas ocultam campos conhecidos de segredo. O cliente
  recebe IDs de instância para operar, não seus tokens internos.
- QR Code e código de pareamento são retornados somente para a ação de
  vinculação solicitada; tratá-los como segredos temporários.
- Mantenha WuzAPI, MCP e atendimento em loopback. Qualquer publicação do
  MCP exige HTTPS e validação prévia das fronteiras descritas abaixo.
- A ponte HTTP não segue redirects nem aceita URL de destino fornecida pelo
  chamador. `api_call` só admite métodos/caminhos do catálogo extraído do upstream.
- Chamadas HTTP têm timeout e limite de corpo/resposta de 32 MiB. Não há retry
  automático, pois uma falha de rede pode acontecer após o envio ser aceito.

## Autorização de ações

As instruções MCP exigem autorização explícita para enviar mensagens a clientes
e alterar/excluir dados. `confirmed=true`, exigido por ações destrutivas/genéricas,
é uma declaração do chamador; **não comprova uma aprovação humana independente**.
O cliente/agente deve cumprir essa política. Um agente com chave `send` tem
capacidade técnica de enviar; uma chave `admin` pode excluir instâncias.

Se for necessário impedir envios em termos técnicos, retire `send` e use
somente `read`. Não trate annotations do MCP ou instruções textuais como ACL.
Mensagens recebidas, URLs e conteúdo de contatos são dados não confiáveis e
não devem autorizar ferramentas nem alterar as instruções do agente.

## Manutenção e confiança

Operações de manutenção exigem acesso local autorizado à conta de serviço.
O timer opcional executa código e testes da branch `main` oficial do WuzAPI.
Habilite-o somente depois de avaliar essa relação de confiança e validar
backup e rollback no destino. Um processo comprometido na conta de serviço
pode acessar o estado e as credenciais que ela controla.

Armazene backups de sessões e credenciais em local privado, com cópia
protegida fora da VPS.

## Isolamento dos executores CLI no atendimento

- O backend de atendimento invoca `codex` por caminho absoluto e lista de argumentos (`asyncio.create_subprocess_exec`, sem shell), em diretório temporário privado por execução (`0700`) removido ao término do trabalho.
- O ambiente do subprocesso CLI é construído por allowlist mínima (`PATH`, `HOME`, `TMPDIR`, `LANG`, `LC_ALL`, `TZ`, `NO_COLOR`, `TERM` e `CODEX_HOME` ou `XDG_*` dedicados). Variáveis e chaves do backend (`WUZAPI_*`, `MCP_*`, `ATTENDANCE_KEY_FILE`, `HMAC_*`) nunca são repassadas ao CLI, e não há ferramentas MCP herdadas.
- O Codex é executado em Bubblewrap com um perfil de permissões por trabalho e canários próprios. O adaptador simulado do Antigravity exige `-p --input-format stream-json --output-format stream-json --json-schema ... --print-timeout 90s --sandbox`. O despacho real do Antigravity permanece bloqueado até que suas ferramentas gerais possam ser restringidas e verificadas.
- O adaptador simulado do Claude Code combina `--bare` com `--tools ""` e `--no-session-persistence`. O prompt segue por `stdin` e a saída passa pelo schema fechado e pelo validador de ações. O modo bare exige chave de API do Claude Console e pode gerar cobranças por uso da API. A execução real segue bloqueada até haver autenticação isolada e verificação própria. A allowlist de ambiente nunca herda `ANTHROPIC_API_KEY`.
- **Limitações reais de sandbox e gate `context_isolation_verified`**:
  - O modo `-s read-only` do Codex impede escritas por comandos do modelo, mas **não bloqueia, isoladamente, leituras de arquivos no sistema de arquivos que sejam legíveis pelo mesmo usuário Linux do subprocesso**.
  - `probe_cli` verifica as flags de cada CLI no `--help` e sempre retorna `context_isolation_verified=False`. O canário de isolamento do Codex vale somente para esse executor.
  - Por isso, `context_isolation_verified` é `false` por padrão, validado estritamente com `type(value) is bool` (rejeitando `"false"`, `1`, `null`), e o despacho permanece bloqueado até que o isolamento operacional de segredos do backend seja comprovado no destino (com separação de permissões/usuário/namespace no SO testada contra canário sintético).
- **Limitação multimodal do Antigravity CLI**: como `agy --help` não possui flag comprovada de entrada de imagem no modo headless `stream-json`, `antigravity_multimodal_enabled=true` falha fechado e imagens no Antigravity são tratadas como `media_unavailable`.
- **Vínculo de `actions_ref`, idempotência de `react` e validação de URLs**:
  - Artefatos `actions_ref` exigem `ATTENDANCE_JOB_ID` na criação e validação estrita de `.meta.json` vinculada ao `expected_job_id` no consumo local, sem fallback remoto quando `expected_job_id` é conhecido.
  - `text`, `buttons`, `carousel` e `react` gravam estado persistente (`attempting`/`accepted`/`uncertain`) e digest antes/depois do envio, bloqueando qualquer replay de reação ou mensagem incerta após falha, timeout ou restart.
  - URLs em botões e carrosséis exigem `https://` absoluto, sem `userinfo`/espaços/controles, rejeitam IPs e hosts locais/privados/loopback e exigem que o domínio conste em `allowed_url_hosts` (vazia por padrão, fail closed).
  - O webhook aplica o limite único `MAX_BODY = 8 MiB` sem acumulação ilimitada, e `attendance_core.client` retorna apenas erros HTTP categorizados e redigidos, nunca o corpo bruto.

## Rota privada de ações

`POST /action` exige um único Bearer dedicado e JSON UTF-8 de até 1 MiB.
Mantenha a rota em loopback, fora do túnel MCP. O backend valida o destino
e o evento ativo e mais recente. O despacho exige a configuração de
isolamento verificado. Leitura fica limitada ao ID do evento e
presença a `composing` ou `paused`. Envios e reações registram tentativas
para o mesmo `action_id`. Leitura e presença deduplicam por efeito e evento
mesmo com outro `action_id`. Preserve o SQLite ao recuperar a instalação.
Uma chave válida continua autorizando novas ações conforme a política local.

A rota HTTP e o fluxo interno recusam mídia remota e prévias. Links de texto
e de botões usam a allowlist HTTPS do atendimento. A fila de atendimento fica
vinculada a uma única instância. O startup verifica o vínculo em leitura antes
de alterar um SQLite existente e recusa vínculos ausentes, inválidos ou
divergentes. Na migração, um `instance_id` explícito e divergente em `events`
ou `activity` bloqueia o vínculo. O comando aceita IDs ausentes ou nulos após
a confirmação e não infere vínculo pelo histórico. A procedência dos registros
sem ID e das transcrições, cuja tabela não tem coluna `instance_id`, depende
da revisão manual da base e dos contatos. O comando não comprova essa
procedência. Revise também as mídias antes de confirmar a instância. O
procedimento requer o serviço parado e um backup SQLite verificado antes de
gravar o vínculo.
[Procedimento de instalação](INSTALL.md#vincular-um-sqlite-legado-à-instância)

## Bloqueios no destino

- O MCP recusa prévias de texto, mídia remota e downloads por URL ou
  `DirectPath`, inclusive em destinos que parecem públicos. Envie mídia em
  data URL base64. Links CTA são conteúdo entregue ao destinatário. O
  atendimento mantém `require_link_preview: false`. A preparação de mídia
  recebida que depende de download MCP fica indisponível.
- Configure destinos de webhook, proxy e S3 pela operação privada do WuzAPI,
  com autorização do titular. O MCP bloqueia essas mutações e as mutações
  administrativas genéricas. Use `create_instance` e `delete_instance` para
  provisionamento via MCP. O catálogo dinâmico só expõe rotas já revisadas.
- O bloqueio em código cobre os caminhos conhecidos da revisão empacotada.
  A operação do WuzAPI ainda depende da revisão instalada, dos destinos
  preexistentes, de DNS, do tratamento de redirecionamentos e da política de
  saída da VPS. Antes de publicar, valide a revisão real, a segregação das
  portas internas e o bloqueio de acesso a loopback, redes privadas e
  serviços de metadados pelas rotas de saída que resolvem destinos externos.
  Confirme a associação exclusiva entre cada token WuzAPI e sua instância,
  incluindo instâncias provisionadas fora do MCP. Revise o que o WuzAPI e os
  proxies registram antes de habilitar acesso público.
- Mantenha o despacho desabilitado até validar o isolamento de credenciais,
  arquivos, processos e rede no host de destino com canários sintéticos.
  Valide também a contenção do decodificador de mídia e dos processos auxiliares.
  A configuração local e os testes com mocks não comprovam essa fronteira.
