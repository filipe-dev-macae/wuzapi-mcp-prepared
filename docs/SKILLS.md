# Skill e orientação automática dos clientes

A skill `wuzapi-mcp` é mantida em
[`wuzapi_mcp/skills/wuzapi-mcp/SKILL.md`](../wuzapi_mcp/skills/wuzapi-mcp/SKILL.md).
As três referências cobrem mensagens, administração e operação da VPS. Essa
é a fonte única: o servidor carrega os arquivos do pacote na inicialização,
e a ferramenta de consulta devolve o mesmo conteúdo servido como recursos.
Não há cópia de credenciais, números reais ou sessões dentro da skill.

## Como o agente recebe a orientação

| Caminho | O que acontece | Dependência do cliente |
| --- | --- | --- |
| Instruções de conexão | O guia principal inteiro é enviado em `initialize.result.instructions` no protocolo legado | O host precisa apresentar essas instruções ao modelo |
| Skill nativa | FastMCP publica descoberta e manifesto pela extensão Skills (SEP-2640) | Cliente precisa negociar a extensão; suporte ainda experimental |
| Recursos MCP | Arquivos disponíveis em `skill://wuzapi-mcp/...` | Cliente precisa oferecer leitura de resources ao agente |
| Ferramenta de consulta | `get_usage_guide` lê o guia ou uma referência | Funciona em clientes que só repassam tools, após sincronizar a ferramenta |

As descrições de envio e descoberta também apontam para `get_usage_guide`.
O guia orienta o agente a consultá-lo antes da primeira operação na sessão,
ou carregar apenas a referência necessária se já recebeu o guia na conexão.

**O servidor disponibiliza a orientação automaticamente, mas não controla o
prompt de todo cliente.** Um host pode ignorar instructions, recursos ou a
extensão. Nenhum mecanismo aqui força uma LLM a obedecer ou instala arquivos
na máquina do usuário sem que o host escolha isso. A skill também não substitui
autenticação, escopos, isolamento de instância ou autorização do proprietário.

## Consultar pelo MCP

```text
get_usage_guide()
get_usage_guide(section="messages")
get_usage_guide(section="administration")
get_usage_guide(section="operations")
```

As quatro opções são fechadas; o chamador não pode fornecer caminho de arquivo.
A ferramenta exige escopo `read`, não chama WuzAPI e não envia mensagens.
O transporte autenticado também protege os recursos. Não foi criada rota HTTP
pública de download da documentação.

URIs dos arquivos:

```text
skill://wuzapi-mcp/SKILL.md
skill://wuzapi-mcp/references/messages.md
skill://wuzapi-mcp/references/administration.md
skill://wuzapi-mcp/references/operations.md
```

Clientes FastMCP 4.2 podem usar `read_skill` para obter o pacote e verificar os
digests/tamanhos do manifesto. Clientes antigos continuam usando resources ou
a ferramenta; o teste de handshake `2025-06-18` cobre essa compatibilidade.

## Composio, ZapIA e OpenBot

No Composio, sincronize as ferramentas do Custom MCP após esta implantação.
A lista do servidor passa de 13 para 14 ferramentas. Confirme que a ferramenta
equivalente a `get_usage_guide` aparece no toolkit e execute uma leitura.
O prefixo `CUSTOM_*` é atribuído pelo Composio; não copie um slug presumido.
As descrições das ferramentas já existentes também mudaram e podem ser cacheadas.

Se precisar sincronizar futuras mudanças de ferramentas, a operação oficial é
[Sync a custom toolkit](https://docs.composio.dev/reference/api-reference/toolkits/postCustomToolkitsSync),
que usa API key do projeto Composio, diferente da chave deste MCP. Use uma
integração administrativa autorizada ou o painel; não cole a chave no chat.

Para cards e prévias, use os fluxos abaixo:
carrossel de links em `section="messages"` e recebimento/automação em
`section="administration"`. O guia principal aponta para essas seções e
explica que um card com três botões não atende a um pedido de três cards.
Esses fluxos não adicionam extrator de páginas, conversor ou receptor de eventos
ao MCP: ausência real dessas capacidades deve ser informada, sem enviar outro
formato por conta própria. Como só o conteúdo mudou, basta consultar o guia
novamente; não é necessária nova sincronização de ferramentas.

O relato posterior do OpenBot também orientou um fluxo de preparação de cards:
403 na leitura HTTP leva ao navegador autorizado disponível; extração de dados
da página e conversão WebP em JPEG/PNG são preparadas em lote. Guia, destino e
schemas já carregados são reutilizados enquanto confiáveis no mesmo contexto,
sem repetir a descoberta a cada card. A skill não garante latência nem torna
um navegador/conversor disponível para clientes que não os tenham.

No fluxo ZapIA → Composio, não presuma que as instructions do servidor original
sejam repassadas. Se o cliente permitir instruções próprias, use:

```text
Ao usar WuzAPI, consulte get_usage_guide do conector antes da primeira operação
e carregue a seção pertinente. Siga o guia e as autorizações do usuário.
```

Esse texto é uma opção para hosts que descartam instructions, não um novo
requisito do protocolo. No OpenBot conectado diretamente, reconectar ao MCP
atualiza a descoberta; a aplicação das instruções depende da implementação dele.

Para um agente com suporte local a Agent Skills, copie a pasta inteira
`wuzapi_mcp/skills/wuzapi-mcp` para o diretório de skills que ele documentar.
Não copie somente o SKILL.md, pois ele referencia três arquivos. Em instalações
na mesma máquina, um link para essa pasta evita cópias divergentes. Instalação
local é opcional: o servidor já oferece os mesmos arquivos remotamente.

A [CLI Vercel Skills](https://github.com/vercel-labs/skills#install-a-skill)
suporta Codex e instala no projeto por padrão. Ela exige Node.js 22.20 ou
superior e é opcional para gerenciar skills locais. O MCP carrega as skills
empacotadas sem Node.js ou essa CLI, e o subprocesso do atendimento usa
configuração própria.

A skill operacional opcional `skills/rotacionar-wuzapi`, na raiz do projeto,
orienta a rotação local de chave somente a pedido explícito. Não é servida como
ferramenta remota e tem invocação implícita desativada nos hosts que respeitam
`agents/openai.yaml`. Detalhes e limites em `ROTATION.md`.

## Manutenção e validação

Inclua os arquivos Markdown no pacote Python ao publicar/buildar. Alterar o
guia requer reiniciar apenas `wuzapi-mcp.service`; não exige reconectar o
WhatsApp. Após mudar descrições ou adicionar ferramentas, sincronize o cliente.
O catálogo de operações segue a atualização automática do WuzAPI; a skill é
documentação versionada do adaptador e não é reescrita automaticamente.

Validações usadas:

- Validador Agent Skills: frontmatter, nome e integridade do conteúdo.
- Testes: descoberta nativa, leitura do manifesto e recursos, igualdade com
  retorno da ferramenta, rejeição de seção arbitrária, escopo e revogação de chave.
- Handshake legado: instructions e resources disponíveis, com ferramenta extra.
- Build de wheel: skill e referências presentes fora do checkout de desenvolvimento.
- Consulta real autenticada após reiniciar o MCP, sem enviar WhatsApp.

O validador e os testes não garantem obediência de uma LLM. Para avaliar um
cliente, peça que consulte o guia e descreva como enviaria um carrossel com
botão, sem executar o envio. A resposta deve usar a URL no botão, evitar
`LinkPreview` no card e diferenciar GIF como documento de GIF em loop.

## Referências pesquisadas

Repositórios oficiais consultados em 16/11/2026, com contagens de estrelas
obtidas na API pública GitHub (contagens variam):

- [PrefectHQ/fastmcp](https://github.com/PrefectHQ/fastmcp), cerca de 28,6 mil:
  biblioteca já instalada; [documentação de skills da versão 4.2.0](https://github.com/PrefectHQ/fastmcp/blob/v4.2.0/docs/servers/skills.mdx)
  orientou o uso de SkillCatalogProvider, arquivos e descoberta nativa.
- [anthropics/skills](https://github.com/anthropics/skills), cerca de 195,8 mil:
  estrutura SKILL.md e referências carregadas conforme a tarefa.
- [modelcontextprotocol/python-sdk](https://github.com/modelcontextprotocol/python-sdk),
  cerca de 24,9 mil: implementação oficial e compatibilidade de protocolo.
- [Agent Skills Specification](https://agentskills.io/specification): formato
  portátil de nome, descrição e arquivos de referência.
- [MCP Lifecycle 2025-06-18](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle):
  campo `instructions` na inicialização e negociação de capacidades.

Nenhum código externo desses repositórios foi copiado. A integração reutiliza
a dependência FastMCP existente, sem adicionar protocolo ou biblioteca nova.
