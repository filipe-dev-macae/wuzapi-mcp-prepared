# Rodar no Sandbox sem depender da VPS

O adaptador MCP e o backend WuzAPI podem executar no Sandbox sem Docker: o WuzAPI é Go, aceita execução nativa e usa SQLite por padrão. O script `scripts/wuzapi-sandbox.sh` prepara o código oficial, testa e compila o backend, gera um catálogo compatível com o MCP e cria uma configuração privada local.

## Configurar e operar

Na raiz do clone, com o ambiente Python instalado conforme o
[guia de instalação](INSTALL.md) e com Git, Go compatível com o `go.mod`
do upstream, Bash e curl disponíveis:

```bash
WUZAPI_UPSTREAM_COMMIT=REVISAO_OFICIAL_VERIFICADA scripts/wuzapi-sandbox.sh setup
scripts/wuzapi-sandbox.sh start
scripts/wuzapi-sandbox.sh status
```

Para verificar o MCP sem alterar uma instância:

```bash
.venv/bin/wuzapi --url http://127.0.0.1:8082/mcp \
  --key-file .local-runtime/secrets/sandbox-local.key list-tools
.venv/bin/wuzapi --url http://127.0.0.1:8082/mcp \
  --key-file .local-runtime/secrets/sandbox-local.key call health '{}'
```

A chave criada pelo setup tem somente o escopo `read`. O MCP e a API WuzAPI ficam vinculados a `127.0.0.1` nas portas 8082 e 8081; não há túnel, publicação, pareamento, envio, criação de instância nem acesso à VPS. Encerre os dois processos com `scripts/wuzapi-sandbox.sh stop`.

## Arquivos e persistência

O checkout oficial, binário, banco SQLite, logs e segredos ficam em `.local-runtime/`, ignorado pelo Git. O setup cria chaves aleatórias persistidas em arquivos com permissões privadas; ele não imprime os valores nem substitui uma configuração existente. Escolha o SHA completo de uma revisão oficial compatível com o gerador de catálogo antes de executar o setup. O setup não acompanha a branch principal automaticamente.

Use `setup` com os processos do sandbox parados. Ele recompila o binário e
regenera o catálogo no mesmo diretório. Para atualizar um sandbox que já
contém dados, faça backup privado antes de trocar a revisão.

O Sandbox é uma máquina cloud de desenvolvimento, não um substituto de VPS sempre ligado. Os arquivos ficam no clone, mas não há garantia de disponibilidade contínua; hibernação ou encerramento do ambiente interrompe os processos, e não se deve tratar o Sandbox como armazenamento durável de sessão WhatsApp. O modo preparado é privado e acessível apenas dentro do próprio ambiente.

## O que falta para usar o WhatsApp

Para parear futuramente, é necessário criar uma instância WuzAPI, conceder ao cliente MCP local permissões específicas para ela e iniciar a conexão. O titular precisará confirmar o vínculo no WhatsApp do telefone, lendo um QR Code ou confirmando um código de pareamento. A configuração de exemplo mantém a chave do MCP somente para leitura e não autoriza essas ações; ela também não valida se a rede de saída do Sandbox sustenta a conexão WebSocket com o WhatsApp.
