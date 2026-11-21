# Operação e recuperação

## Diretórios e serviços

Nos templates, o checkout de exemplo fica em `/opt/exemplo-wuzapi/mcp`. O
runtime `$HOME/wuzapi` contém `source/`, `releases/`, o symlink `current`,
`data/`, `secrets/`, `backups/` e `logs/`. Mantenha os diretórios de estado
privados e fora do Git, com permissões restritas à conta de serviço.

```bash
systemctl --user status wuzapi.service wuzapi-mcp.service
systemctl --user list-timers
tail -n 100 "$HOME/wuzapi/logs/wuzapi.log" "$HOME/wuzapi/logs/mcp.log"
```

Reiniciar o WuzAPI interrompe as conexões. Reiniciar somente o MCP não encerra
as sessões WhatsApp. Acompanhe o espaço dos logs gravados pelos templates e
configure rotação no destino.

## Publicação HTTPS opcional

Mantenha WuzAPI, MCP e webhook em loopback. Publique somente o MCP, se
autorizado, com HTTPS e chave Bearer para `/mcp`. Use um túnel dedicado,
`deploy/cloudflare-ingress.example.json` como modelo e um arquivo privado
`$HOME/wuzapi/secrets/cloudflared-token`. Informe o endereço público em
`MCP_PUBLIC_URL` para o FastMCP aceitar o host e a origem HTTPS configurados.
Para despublicar, desabilite a unidade de túnel e retire somente o DNS
associado a ela.

## Atualização automática

Habilite o timer somente após autorização e validação no destino. Configure
`WUZAPI_PROBE_KEY_FILE` com uma chave MCP privada de leitura para o teste pós-troca.
Em instalações existentes com outro nome de arquivo, aponte a variável para
a chave de monitoramento já provisionada. Sem a variável, a manutenção procura
`secrets/mcp-probe.key` no runtime. A mudança de caminho dispensa rotação.

`wuzapi-update.timer` consulta a branch `main` de `asternic/wuzapi` a cada
15 minutos, mais dispersão de até 60 segundos. É acompanhamento de commits,
não somente releases. O cronograma não inclui tempo de build/teste.

1. Confere origin oficial e preserva alterações locais não commitadas, bloqueando
   a atualização se o checkout estiver sujo.
2. Busca `main`; se o commit ativo já é o atual, termina sem reiniciar serviços.
3. Cria worktree temporária, executa os testes Go e compila sem C.
4. Extrai catálogo das rotas ativas e verifica endpoints necessários.
5. Executa os testes do MCP e testa uma instância temporária sem conta WhatsApp:
   saúde, rejeição de admin sem autenticação, criação e listagem autenticadas.
6. Para os dois serviços, copia dados e segredos e marca o backup completo.
7. Troca atomicamente o symlink da release, inicia os serviços e testa uma
   consulta autenticada pelo MCP real.
8. Se falhar depois da troca, recupera release, dados e segredos anteriores e
   tenta iniciar novamente. O estado da tentativa fica preservado para análise.

Há um bloqueio para impedir duas manutenções simultâneas. Uma falha de lock ou
de serviço aparece no journal; outras falhas também são registradas em
`last-update.json`. Não há notificações externas automáticas configuradas.

O adaptador não altera o próprio código automaticamente. A sincronização do
catálogo cobre endpoints novos sem adicionar ferramentas. Uma mudança
incompatível pode exigir ajuste de código e impedir a implantação. Os testes
automáticos não enviam WhatsApp e não garantem que o aplicativo ainda renderize
botões; o teste real deve ser repetido após mudanças relevantes.

Para executar/verificar manualmente:

```bash
systemctl --user start wuzapi-update.service
tail -n 100 "$HOME/wuzapi/logs/update.log"
cd /opt/exemplo-wuzapi/mcp
WUZAPI_MCP_ENV_FILE="$HOME/wuzapi/secrets/mcp.env" \
  .venv/bin/python -m wuzapi_mcp.maintenance status
```

Para desativar atualizações: `systemctl --user disable --now wuzapi-update.timer`.
Se uma execução já estiver ativa, parar o timer não cancela essa execução.
Não interrompa à força a implantação durante cópia/restauração de dados.

## Backups

Há backup diário às **03:20 UTC**, além do backup antes de cada implantação.
Os serviços são parados brevemente para uma cópia consistente de SQLite e
sessões. O backup contém dados e segredos, além do caminho da release anterior.
Os binários anteriores são mantidos em `releases` e devem acompanhar o backup
se for necessário recuperar em outra VPS.

```bash
systemctl --user start wuzapi-backup.service
tail -n 50 "$HOME/wuzapi/logs/backup.log"
```

Backups não são apagados automaticamente. Monitore espaço com
`du -sh "$HOME/wuzapi/backups" "$HOME/wuzapi/releases"` e planeje retenção e cópia
externa. Armazenar somente na mesma VPS não protege contra perda do disco.
Uma verificação de capacidade bloqueia o backup se não houver espaço para a
cópia e uma reserva de 512 MiB; isso não substitui uma política de retenção.

## Restaurar

Somente backups marcados `COMPLETE` e pertencentes à pasta de backups são aceitos.
Identifique o backup correto antes de executar. A operação interrompe os serviços
e reverte o estado lógico do banco para aquele momento:

```bash
cd /opt/exemplo-wuzapi/mcp
WUZAPI_MCP_ENV_FILE="$HOME/wuzapi/secrets/mcp.env" \
  .venv/bin/python -m wuzapi_mcp.maintenance restore \
  --backup "$HOME/wuzapi/backups/PASTA_DO_BACKUP"
```

O estado substituído é movido para `failed-state`, não apagado. Mensagens ou
alterações recebidas após o snapshot podem deixar de aparecer no banco ativo,
mesmo permanecendo no estado arquivado. Não existe mesclagem automática de bancos.
Se o snapshot não incluir a credencial do túnel, preserve também `cloudflared-token` do estado arquivado antes de
reiniciar o serviço de túnel.

Se o WhatsApp tiver revogado o dispositivo no lado remoto, restaurar um banco
não desfaz essa revogação; pode ser necessário parear novamente.

## Corrigir o código

Rode `.venv/bin/pytest -q` antes de reiniciar o serviço MCP. O Git local registra o código do adaptador. O checkout WuzAPI é
separado: edições nele não substituem o binário automaticamente. Compile/teste
uma release antes de trocar `current`; preserve o estado com backup.

O atualizador usa worktrees da versão oficial e não incorpora patches locais.
Se manter um fork, será necessário rever a política de atualização, em vez de
trocar o origin silenciosamente. Não coloque arquivos reais de sessão no Git.

## Atendimento via Codex CLI e Antigravity CLI: migração e rollback

- **Persistência e estados da fila**: o backend em `attendance/` grava cada webhook assinado na tabela `events` (`pending` → `running` → `submitted` com `answer` validado → `completed` / `failed` / `uncertain`).
- **Reconciliação controlada**: se o processo reiniciar durante a execução do CLI (`running`), o evento passa a `uncertain` na inicialização para impedir replay cego. Se nenhum envio externo foi iniciado na tabela `outgoing`, `bridge.reconcile()` recoloca o trabalho em `pending` com segurança. Se o reinício ocorrer após o CLI gravar `answer` (`submitted`), o próximo ciclo retoma `on_finished` preservando as ações já marcadas como `accepted` em `outgoing` sem reenviá-las.
- **Troca de executor (`engine`)**: para alternar entre `codex` e `antigravity`, drene a fila ou execute `bridge.reconcile(switch_engine=True)` após alterar `config.json`.
- **Snapshot e migração de estado**: pare o serviço `attendance.service`, execute `.venv/bin/python -m wuzapi_attendance.backup snapshot /var/lib/exemplo-atendimento /caminho/backup` e restaure no destino vazio com `restore`. Reconcilie recibos pendentes do conector antigo e envios incertos antes de apontar o webhook ativo do WuzAPI para o novo destino.
- **Rollback e prevenção de sessão duplicada**: nunca mantenha duas cópias de WuzAPI ou do consumidor de atendimento ativas sobre a mesma sessão WhatsApp. Em caso de rollback após novos envios, preserve os registros da tabela `outgoing` para evitar repetição de mensagens já enviadas.
