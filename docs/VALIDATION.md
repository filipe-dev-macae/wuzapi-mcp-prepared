# Validação

## Verificações locais

Execute com Python 3.12 e as dependências dos respectivos locks, conforme
[instalação](INSTALL.md).

```bash
.venv/bin/pytest -q
(cd attendance && .venv/bin/pytest -q)
git diff --check
```

O MCP usa backend simulado para autenticação, escopos, catálogo, redação,
CLI e manutenção. O atendimento cobre webhook, fila, deduplicação,
autorização da rota de ações, mídia e executores simulados. A CI declara dois
jobs independentes. Uma execução local das suítes não comprova a execução da CI.
O teste real de canários fica fora da suíte padrão. Para rodá-lo em um
host autorizado com Codex CLI e Bubblewrap, defina
`ATTENDANCE_TEST_HOST_ISOLATION=1` e selecione
`-k codex_isolation_canaries_pass` na suíte de atendimento. O teste abre
um listener temporário em loopback e não chama o modelo.

Na validação local desta cópia preparada, a suíte do adaptador passou 75
testes, com um aviso de depreciação; a suíte do atendimento passou 172 testes,
com um teste ignorado. `git diff --check` passou. O teste ignorado
(`tests/test_cli_executor.py:949` no pacote de atendimento) exige opt-in para
o sandbox Linux real e canários em loopback.

As suítes foram executadas com o Python 3.12 já disponível em
`/workspace/wuzapi-mcp/.venv/bin/python`, usando `PYTHONPATH` apontado para
esta cópia preparada. O `.venv` desta cópia ainda não está provisionado.
Após adicionar o teste de colisão do preflight, os 21 testes de
`tests/test_instance_db.py` e a suíte completa padrão do atendimento foram
reexecutados com sucesso. Nenhum canário real de isolamento foi executado.

## Evidência histórica agregada

Verificações anteriores exercitaram pareamento, operações administrativas,
recebimento de webhook autenticado, formatos de mensagens e consultas por
clientes MCP. Houve confirmações de apresentação de alguns tipos de botão e
GIF. Aceite da API, entrega e renderização são evidências distintas. Proxy e
S3 reais, rejeição de chamada com oferta real e apresentação de todos os
formatos não foram demonstrados.

## Validação pendente no destino

Continuam pendentes a CI hospedada da nova revisão e a validação operacional
em VPS ou host de destino, incluindo rede e egress, túnel, build Go e Docker,
catálogo, saúde autenticada, backup e restauração, concorrência entre
processos, failover e disponibilidade contínua. O isolamento real ainda
precisa ser validado com Bubblewrap e canários sob a conta de serviço, junto
com a autenticação de modelo para despacho via Codex. Antigravity real
permanece bloqueado. O scanner DeepSec não foi executado.
