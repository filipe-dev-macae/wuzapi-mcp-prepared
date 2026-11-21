# Cliente CLI do WuzAPI MCP (`wuzapi`)

A CLI `wuzapi` (também disponível como `wuzapi-mcp-cli` ou `python -m wuzapi_mcp.cli`) é um cliente direto do servidor MCP WuzAPI existente. Ela utiliza exclusivamente o cliente oficial `fastmcp.Client` sobre transporte **Streamable HTTP** autenticado por cabeçalho `Authorization: Bearer <API_KEY>` no endpoint `/mcp`, sem contornar o servidor MCP e sem acessar a API privada do WuzAPI (`127.0.0.1:8081`) ou o WhatsApp diretamente.

## Instalação e pontos de entrada

No ambiente virtual do repositório:

```bash
.venv/bin/pip install -e . --no-deps
```

Isso registra os executáveis no ambiente virtual:

- `.venv/bin/wuzapi`
- `.venv/bin/wuzapi-mcp-cli`
- Execução direta via módulo: `.venv/bin/python -m wuzapi_mcp.cli`

## Configuração e higiene de credenciais

A CLI exige um arquivo de chave explícito e privado (permissão `600`) gerado pelo gerenciador de chaves do MCP (`wuzapi-mcp-keys`).

| Opção | Variável de ambiente | Padrão | Descrição |
| --- | --- | --- | --- |
| `--url` | `WUZAPI_MCP_URL` | `http://127.0.0.1:8082/mcp` | URL do endpoint MCP Streamable HTTP (caminho obrigatório `/mcp`). |
| `--key-file`, `-k` | `WUZAPI_MCP_KEY_FILE` | *(obrigatório)* | Caminho para arquivo regular privado, com modo `600` ou `400`, contendo a chave MCP. |
| `--timeout` | `WUZAPI_MCP_TIMEOUT` | `30` | Timeout em segundos para a inicialização e para cada requisição MCP (`> 0` e `<= 300`). |
| `--compact` | — | `false` | Emite a saída JSON em uma única linha (útil para pipelines). |

Regras de segurança aplicadas antes de qualquer conexão:

- **Proibição de chave em linha de comando ou URL**: a chave nunca é aceita por flag de valor literal nem em `user:pass@`, query string (`?key=...`) ou fragmento (`#...`).
- O cliente valida e lê o mesmo arquivo aberto. Aceita arquivos regulares legíveis sem permissões para grupo e outros usuários. A chave deve ter de 32 a 512 caracteres válidos em um token Bearer, em um arquivo de até 4 KiB.
- **Loopback por padrão**: conexões `http://` sem TLS só são permitidas para `127.0.0.1`, `localhost` ou `::1`. Endpoints remotos exigem `https://` e caminho exato `/mcp`.
- O cliente redige a chave nos resultados e nas mensagens de erro e suprime os logs do transporte e as notificações de log do servidor.
- O cliente HTTP ignora proxies configurados no ambiente e rejeita redirecionamentos, inclusive para outro caminho no mesmo host.

## Uso e exemplos

### 1. Listar ferramentas MCP disponíveis

Lista todas as ferramentas expostas pelo servidor MCP com `name`, `description`, `inputSchema` (e `outputSchema`/`annotations` quando presentes):

```bash
export WUZAPI_MCP_KEY_FILE=/opt/exemplo-wuzapi/runtime/secrets/mcp-client.key

.venv/bin/wuzapi list-tools
```

Aliases aceitos para listagem: `list-tools`, `tools`, `list`.

Para inspecionar o schema de uma única ferramenta pelo nome:

```bash
.venv/bin/wuzapi list-tools send_text
```

### 2. Chamar uma ferramenta MCP

Chama uma ferramenta pelo nome passando um objeto JSON como argumento posicional ou via `--args` (`-a` / `--arguments`). Quando a ferramenta não exige parâmetros, o argumento JSON é opcional (`{}` por padrão):

```bash
# Consulta de saúde (escopo read)
.venv/bin/wuzapi call health

# Listar instâncias autorizadas para a chave (escopo read)
.venv/bin/wuzapi call list_instances

# Consultar o guia oficial de uso antes de operar (escopo read)
.venv/bin/wuzapi call get_usage_guide --args '{"section": "overview"}'

# Consultar status de sessão de uma instância (escopo read)
.venv/bin/wuzapi call session '{"instance_id": "ID_DA_INSTANCIA", "action": "status"}'
```

Aliases aceitos para chamada: `call`, `call-tool`. As opções globais (`--url`, `--key-file`, `--timeout`, `--compact`) podem ser informadas antes ou depois do subcomando.

## Formato de saída e códigos de retorno

- **`stdout`**: exclusivamente JSON válido (`indent=2` por padrão, ou linha única com `--compact`), com campos sensíveis redigidos (`[REDACTED]`).
- **`stderr`**: diagnósticos de erro. Para erros de sintaxe da linha de comando, a CLI indica `--help` sem reproduzir os argumentos recebidos.
- **Códigos de saída**:
  - `0`: execução concluída com sucesso.
  - `1`: erro de conexão, timeout, erro HTTP do servidor MCP (como `401` ou `500`), erro de protocolo MCP, resposta incompatível com JSON ou erro retornado pela ferramenta (`ToolError`, incluindo falta de escopo ou acesso negado à instância).
  - `2`: erro local de uso, validação de argumentos, JSON inválido, URL inválida ou problema de leitura/permissão do arquivo de chave.
  - `130`: execução interrompida pelo usuário.

## Limitações

- **Ausência de retry automático**: em conformidade com a política do repositório, a CLI nunca repete chamadas após timeout ou falha de rede. Se uma operação de envio (`send_text`, `send_buttons`, `api_call`) falhar por timeout ou erro incerto, verifique o estado antes de tentar novamente para evitar mensagens duplicadas.
- **Escopos e instâncias governados pelo servidor MCP**: a listagem de ferramentas exibe o catálogo do servidor, mas cada execução de ferramenta é autorizada pelo servidor MCP conforme os escopos (`read`, `send`, `write`, `admin`) e a lista `instances` associados à chave utilizada.
- **Escopo estrito de protocolo**: a CLI apenas consome ferramentas MCP existentes em `/mcp`; não executa comandos de sistema, não gerencia serviços nem substitui `wuzapi-mcp-keys` na criação ou rotação local de chaves.
