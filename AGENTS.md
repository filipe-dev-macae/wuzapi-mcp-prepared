# Instruções para manutenção

Responda em pt-BR. Preserve credenciais. Não envie mensagens a clientes,
publique serviços ou faça push sem autorização explícita do proprietário.
Atualização automática e publicação exigem autorização nesta instalação.
Rotacione API Keys MCP somente por pedido explícito do titular. Consulte
`docs/ROTATION.md` para o procedimento.

Este repositório contém o adaptador MCP, o pacote opcional de atendimento,
testes e documentação. Instale o WuzAPI e mantenha seus dados fora do Git.

- Use `.venv/bin/pytest -q`; os testes não devem enviar WhatsApp nem depender de números reais.
- Reutilize a API WuzAPI e o FastMCP; não implemente protocolo MCP ou OAuth manualmente.
- Preserve escopos, restrições por instância, redação de segredos e ausência de retry de envios.
- Mudanças em ferramentas alcançam schemas, testes e documentação de conexão.
- Nunca apague dados/sessões para resolver uma falha. Backup vem antes de migração.
- A conta de serviço definida na instalação opera os serviços com `systemctl --user`, sem sudo.
- O catálogo deriva das rotas ativas oficiais; não exponha shell ou destinos HTTP arbitrários.
- `confirmed=true` é declaração do chamador, não aprovação humana verificável.
- Confira `docs/OPERATIONS.md` antes de mexer na implantação ou nos timers.

Mantenha a menor mudança completa. Ao responder, informe o que não foi verificado
e riscos relevantes.
