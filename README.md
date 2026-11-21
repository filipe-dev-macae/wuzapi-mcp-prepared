# WuzAPI MCP

Adaptador MCP em Python para consultar e operar uma instalação própria do
WuzAPI, com autenticação por chave, escopos e restrições por instância.

## Arquitetura

- **WuzAPI** é o serviço Go que mantém sessões WhatsApp. Instale-o separadamente a partir do [upstream oficial](https://github.com/asternic/wuzapi).
- **MCP** usa [FastMCP](https://github.com/PrefectHQ/fastmcp) e expõe HTTP Streamable com Bearer. O catálogo é gerado a partir das rotas e dos schemas da revisão WuzAPI escolhida.
- **Atendimento** é um pacote Python opcional. Recebe eventos por webhook HMAC, persiste a fila em SQLite e usa Codex CLI para propor ações que o backend valida e autoriza via MCP. O contrato Antigravity existe em testes simulados e fica bloqueado em execução real.

```text
Cliente MCP → MCP → WuzAPI → WhatsApp
WuzAPI → webhook assinado → atendimento → Codex CLI → ações validadas → MCP
```

Comece pelo [guia de instalação](docs/INSTALL.md). Para VPS, use systemd.
O Compose cobre apenas o atendimento e é experimental, sem suporte comprovado ao despacho.
Mantenha código, sessões, dados e credenciais em diretórios separados.

## Recursos

| Ferramenta | Uso | Escopo |
| --- | --- | --- |
| `get_usage_guide` | Skill e referências por seção | `read` |
| `health` | Saúde do WuzAPI | `read` |
| `list_instances` | Instâncias e estados, com tokens ocultados | `read` |
| `create_instance` | Nova instância com token forte interno | `admin` |
| `session` | Status, conectar, desconectar ou logout | `read` / `write` |
| `pairing_code` | Código para vincular telefone | `write` |
| `pairing_qr` | Imagem de QR Code | `write` |
| `delete_instance` | Remoção completa ou preservando dispositivos | `admin` |
| `send_text` | Texto com prévia desativada | `send` |
| `send_buttons` | Resposta, URL, copiar, ligação e combinações | `send` |
| `configure_webhook` | Configuração de destino bloqueada | `write` |
| `api_operations` | Descobrir outros endpoints e seus parâmetros | `read` |
| `api_schema` | Consultar schemas referenciados pelo catálogo | `read` |
| `api_call` | Usar endpoints JSON do catálogo | Conforme operação |

O catálogo empacotado serve como referência. Na instalação, gere o catálogo
a partir das rotas **ativas** da mesma revisão usada para compilar o WuzAPI.
O servidor disponibiliza a interseção com as rotas revisadas da versão empacotada.
Consulte os [bloqueios de destino](docs/SECURITY.md#bloqueios-no-destino) antes da instalação.
Há acesso genérico a envio de mídias, grupos, contatos, enquetes, listas,
carrosséis, histórico e configurações. Esses recursos dependem das capacidades
e dos requisitos da versão instalada; não foram todos testados em celulares.

A gravação de voz por upload `multipart/form-data` não passa pelo adaptador JSON.
Para áudio, use os endpoints JSON `/chat/send/audio` ou outros que constarem do
catálogo. Histórico exige habilitar retenção na instância; não é ativado por
padrão pelo MCP. Webhooks são configurados no WuzAPI, não recebidos pelo MCP.

## Exemplos de chamadas

Antes da primeira operação, consulte `get_usage_guide`. O guia principal também
é enviado nas instruções da conexão e como skill/recursos MCP; detalhes em
[Skill e orientação automática](docs/SKILLS.md). Clientes decidem o que carregar
no contexto da LLM; ferramentas de WhatsApp continuam exigindo autorização.

Obtenha primeiro o `instance_id` com `list_instances`.

Texto com link:

```json
{
  "instance_id": "ID_DA_INSTANCIA",
  "phone": "12025550103",
  "text": "Veja esta oferta: https://example.com/oferta",
  "link_preview": false
}
```

Botões mistos com `send_buttons`:

```json
{
  "instance_id": "ID_DA_INSTANCIA",
  "phone": "12025550103",
  "text": "Como você quer continuar?",
  "buttons": [
    {"type": "reply", "title": "Quero saber mais", "id": "interesse"},
    {"type": "cta_url", "title": "Abrir oferta", "url": "https://example.com/oferta"},
    {"type": "copy", "title": "Copiar código", "copy_code": "TESTE123"},
    {"type": "cta_call", "title": "Ligar", "phone_number": "+12025550102"}
  ]
}
```

Os títulos têm até 20 caracteres. Os campos `image`, `footer`, `envelope` e
`message_id` são opcionais. O envelope padrão `original` foi validado no teste
real. `fork`, `viewonce`, imagens nos botões e `voice_call` não foram validados
nesse teste e continuam experimentais. Quantidade aceita pelo adaptador não é
garantia de exibição pelo WhatsApp.

Para parear: `session(action="connect")`, aguarde o início da conexão e use
`pairing_code` com DDI/DDD, sem pontuação. O titular confirma no WhatsApp.
Consulte `session(action="status")` até `loggedIn` ser verdadeiro. O retorno de
`connect` indica que o processo foi iniciado, não que o pareamento terminou.

## Instalação, conexão e manutenção

- [Instalar em uma VPS / ambiente local](docs/INSTALL.md)
- [Cliente CLI](docs/CLI.md) e [sandbox local opcional](docs/SANDBOX-LOCAL.md)
- [Conectar Composio, ZapIA e OpenBot](docs/CONNECTORS.md)
- [Skill, descoberta e instruções aos agentes](docs/SKILLS.md)
- [Serviços, backups, atualização e recuperação](docs/OPERATIONS.md)
- [Autenticação, permissões e limites](docs/SECURITY.md)
- [Rotação manual de chaves, somente quando solicitada](docs/ROTATION.md)
- [Validação e resultados](docs/VALIDATION.md)
- [Grupos, reações, respostas citadas e cards com botões](docs/WHATSAPP.md)

Desenvolvimento:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install -e . --no-deps
.venv/bin/pytest -q
```

Os testes não usam contas reais e não enviam mensagens. Para iniciar, configure
os caminhos dos arquivos privados conforme `.env.example` e execute:

```bash
.venv/bin/python -m wuzapi_mcp.server
```

## Atualização automática

O timer consulta a branch `main` oficial a cada 15 minutos, com até 60 segundos
de dispersão. Quando há commit novo, compila e testa o WuzAPI, gera um catálogo
novo, testa o MCP, faz uma verificação isolada de API e, se tudo passar, cria
backup consistente e implanta a versão. Falhas de implantação acionam rollback.
Habilite o timer somente com autorização do operador responsável.

As ferramentas MCP mantêm seus nomes. Endpoints novos aparecem no catálogo
atualizado, sem exigir implementar uma ferramenta por endpoint. Mudanças
incompatíveis nos contratos usados podem bloquear a implantação. O processo
não escreve correções de código por inteligência artificial nem garante
compatibilidade com qualquer mudança futura.

## Preparar uma publicação pública

Revise o diff, a árvore candidata e o histórico que seria publicado. Exclua
credenciais, bancos, sessões, logs, backups e perfis privados. Use os exemplos
fictícios para documentar configuração e preserve os avisos de terceiros.
A CI define jobs independentes para os dois pacotes em Python 3.12.

## Licenças e limites

Adaptador sob [MIT](LICENSE). O catálogo contém material derivado do WuzAPI,
com atribuição e licença em [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Dependências conservam suas próprias licenças.

O WuzAPI usa uma integração não oficial com o WhatsApp. Mudanças no protocolo
podem interromper funcionalidades, e o uso pode acarretar bloqueio de contas.
Um retorno `Sent` não comprova entrega, leitura ou renderização do botão.
