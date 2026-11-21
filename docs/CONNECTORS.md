# Conexão dos clientes

## Composio e ZapIA

Quando o cliente não aceitar Bearer direto, um intermediário que suporte API Key
pode conectar-se ao MCP. Use o fluxo ZapIA → Composio → MCP quando a conta e o
plano permitirem Custom MCP.

Após publicar seu MCP com autorização, informe a URL HTTPS final. Substitua o domínio fictício abaixo:

```text
https://mcp.example.invalid/mcp
```

Cadastre um Custom MCP no projeto Composio com estes valores:

```json
{
  "name": "WuzAPI",
  "mcp_url": "https://mcp.example.invalid/mcp",
  "auth_schemes": [
    {"mode": "API_KEY", "headers": {"Authorization": "Bearer {{generic_api_key}}"}}
  ],
  "user_id": "all"
}
```

`user_id: "all"` compartilha a definição do conector com o projeto. Se precisar
de definição privada por usuário, use o ID correto e verifique o plano do
Composio. A disponibilidade de cada ferramenta nas sessões depende da inclusão
do toolkit `CUSTOM_*` retornado pelo cadastro e da conta conectada correta.

Conecte a conta fornecendo a chave dedicada ao Composio a partir do arquivo
privado criado durante a configuração. Transfira-a por um meio privado,
nunca em URL, README, issue ou commit. Não use o token administrativo do WuzAPI.

As ferramentas sincronizam após a conexão. Teste `health` e `list_instances`
antes de autorizar envios. Depois, selecione esse conector na conexão da ZapIA
com o Composio. O primeiro teste com mensagens deve ter destinatário e conteúdo
explicitamente autorizados.

O recurso Custom MCP do Composio é experimental. Consulte os passos atuais em:
https://docs.composio.dev/docs/extending-sessions/custom-mcp

Se mudar somente o catálogo de endpoints, os nomes das ferramentas MCP
permanecem iguais. Se o código adicionar ferramentas MCP, sincronize o toolkit
novamente conforme a documentação do Composio.

O servidor oferece `get_usage_guide`. Sincronize a
lista e leia o guia pelo conector antes de operar. Como o Composio pode repassar
somente ferramentas, não presuma propagação automática das instructions nem
da extensão Skills até a ZapIA. Veja [mecanismos e limites](SKILLS.md).

## Atendimento local com CLIs de modelos

O backend em [`attendance/`](../attendance/README.md) substitui o conector local do OpenBot por execução não interativa via **Codex CLI** (`engine="codex"`). Claude Code (`engine="claude"`) e Antigravity (`engine="antigravity"`) têm adaptadores exercitados com runners simulados. O modo bare do Claude exige chave de API do Claude Console e pode gerar cobranças por uso da API. O despacho real exige autenticação isolada e verificação própria do executor. Antigravity permanece bloqueado até que suas ferramentas gerais possam ser restringidas e verificadas.

Crie uma chave MCP dedicada ao atendimento, restrita aos escopos `read` e `send` e apenas à instância autorizada:

```bash
cd /opt/exemplo-wuzapi/mcp
.venv/bin/python -m wuzapi_mcp.keys create attendance-service \
  --file /opt/exemplo-wuzapi/runtime/secrets/mcp-clients.json \
  --scopes read send --instances ID_DA_INSTANCIA
```

Copie o arquivo `.key` gerado para o diretório privado do serviço de atendimento (`/etc/exemplo-atendimento/mcp.key`, permissão `600`, proprietário `atendimento-exemplo`). O subprocesso do CLI (`codex`) roda em diretório temporário isolado e ambiente sanitizado: ele **não** recebe a chave do MCP nem acessa `http://127.0.0.1:8082/mcp` diretamente; apenas devolve o JSON `{"actions":[...]}` para validação e execução pelo backend.

## OpenBot (legado / acesso direto ao MCP)

Um cliente com chave dedicada pode acessar diretamente:

```text
http://127.0.0.1:8082/mcp
Authorization: Bearer <conteúdo do arquivo de chave do cliente>
```

Use o caminho do arquivo privado do cliente. O campo `type`
exato depende do cliente. Um exemplo comum de configuração é:

```json
{
  "mcpServers": {
    "wuzapi": {
      "type": "http",
      "url": "http://127.0.0.1:8082/mcp",
      "headers": {"Authorization": "Bearer <CHAVE_PRIVADA_DO_CLIENTE>"}
    }
  }
}
```

Também é possível testar localmente sem imprimir o segredo:

```python
import asyncio
from pathlib import Path
from fastmcp import Client

async def main():
    key = Path('/opt/exemplo-wuzapi/runtime/secrets/mcp-client.key').read_text().strip()
    async with Client('http://127.0.0.1:8082/mcp', auth=key) as client:
        print([tool.name for tool in await client.list_tools()])
        result = await client.call_tool('health', {})
        print(result.data)

asyncio.run(main())
```

## Outros sistemas

Crie uma chave nova por sistema com o CLI documentado em `SECURITY.md`.
Clientes externos precisam aceitar Streamable HTTP e Bearer em cabeçalho.
Este servidor oferece Bearer por API Key. Use um intermediário compatível para
clientes que exigem OAuth/DCR.
