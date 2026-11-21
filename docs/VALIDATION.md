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

Na validação local desta revisão, usando Python 3.12 e versões exatamente
iguais aos dois arquivos `requirements.lock`, a suíte MCP passou 75 testes (um
aviso de depreciação do FastMCP) e a suíte de atendimento passou 175 testes,
com um teste ignorado. `pip check`, as instalações editáveis dos dois pacotes,
a validação dos JSONs, `bash -n`, `git diff --check` e a construção dos dois
wheels passaram; o wheel do MCP contém o catálogo e a skill empacotada. O teste
ignorado `codex_isolation_canaries_pass` exige opt-in e não foi executado.

O `.venv` principal desta cópia não tinha `pip`, então o lock do MCP foi
testado em um ambiente temporário; o lock do atendimento foi instalado em
`attendance/.venv` (ignorado pelo Git). A unidade do atendimento foi validada
estaticamente numa cópia temporária com `ExecStart` e `User` locais substituídos;
o serviço não foi iniciado.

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
