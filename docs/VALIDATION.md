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

Nesta revisão, na cópia sanitizada, o adaptador passou 69 testes. O atendimento
passou 149 testes, com 1 teste ignorado. O canário de isolamento do host não foi
executado. Os wheels dos dois pacotes foram construídos com isolamento de build
e inspecionados quanto ao namespace e aos schemas empacotados. Esses resultados
são locais; não substituem a CI hospedada nem testes no destino.

## Evidência histórica agregada

Verificações anteriores exercitaram pareamento, operações administrativas,
recebimento de webhook autenticado, formatos de mensagens e consultas por
clientes MCP. Houve confirmações de apresentação de alguns tipos de botão e
GIF. Aceite da API, entrega e renderização são evidências distintas. Proxy e
S3 reais, rejeição de chamada com oferta real e apresentação de todos os
formatos não foram demonstrados.

## Validação pendente no destino

Antes de liberar para VPS ou exposição pública, resolva os achados pendentes de
autorização por efeito da operação, isolamento do atualizador, validação de
destinos de rede e redação de logs. Em ambiente autorizado, comece sem sessão
real e verifique build Go, catálogo, saúde autenticada, backup e restauração
num destino vazio. Confirme Bubblewrap, canários e autenticação de modelo sob a
conta de serviço antes de avaliar despacho via Codex. Antigravity real permanece
bloqueado. O scanner DeepSec não foi executado. CI hospedada, build Docker,
VPS, túnel, concorrência entre processos, failover e disponibilidade contínua
ficam pendentes. Nenhum teste ou mensagem de WhatsApp foi enviado nesta revisão.
