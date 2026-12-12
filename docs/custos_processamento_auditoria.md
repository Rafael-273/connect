# Auditoria de custos dos Render Workflows

Auditoria do código e da API pública em 11 de dezembro de 2026.

## Diagnóstico

A tela usa o PostgreSQL. A resposta `202` ao disparo registra que o Render aceitou o pedido e devolveu um identificador. O estado local começa como `pending` e as tentativas só aparecem após leitura da execução remota. A sincronização automática anterior estava registrada no Celery Beat. O modo de implantação documentado para Render Workflows usa a hospedagem principal sem Beat. Nessa configuração, a rota manual era o único caminho de consulta. O navegador fazia até cinco POSTs, cada qual consultando um registro, e interrompia a sequência no primeiro erro. Isso explica como uma execução aceita podia ficar com zero tentativas no banco. A presença e a configuração reais do agendador de produção ainda precisam de verificação. [Implantação do Workflow](render_video_workflow.md) · [Disparo e idempotência](dispatch_render_outbox.md) · [API de disparo](https://api-docs.render.com/reference/createtask)

Havia duas lacunas financeiras independentes da sincronização. O plano dependia de uma variável opcional na hospedagem e o banco não recebia uma tarifa oficial por padrão. Mesmo com todos os horários corretos, uma tentativa sem plano ou tarifa vigente ficava sem estimativa. A consulta também ignorava registros terminais já sincronizados, incluindo os que tinham informações incompletas. Falhas transitórias interrompiam o lote inteiro e o erro 404 voltava à fila indefinidamente.

O PostgreSQL local consultado tinha zero execuções Render. Nenhuma chave de leitura estava configurada no ambiente disponível, no arquivo local ou nos contêineres da aplicação. Uma consulta sem autenticação ao ID informado retornou HTTP 401. Essa resposta verifica a rota de autenticação e deixa em aberto a existência, o status e as permissões do registro no workspace. **Registros de produção recuperados nesta auditoria: 0 de 196 informados.**

## Contrato do Render

| Fonte | Dados aproveitados | Limite |
|---|---|---|
| [Detalhe de Task Run](https://api-docs.render.com/reference/gettaskrun) | ID da execução e da tarefa, status, horários, identificadores pai/raiz, tentativas numeradas e erros | O objeto documentado não contém plano computacional, utilização de CPU/RAM, duração faturada ou valor faturado. |
| [Lista de Task Runs](https://api-docs.render.com/reference/listtaskruns) | Lista paginada de objetos `taskRun` acompanhados de cursor | O resumo exclui entrada, resultados e erros do detalhe. O ID existente permite usar o detalhe diretamente na recuperação. |
| [Detalhe da tarefa](https://api-docs.render.com/reference/gettask) e [versão do Workflow](https://api-docs.render.com/reference/getworkflowversion) | Relação entre `taskId`, `workflowVersionId` e, em versões com repositório, `commitId` | O plano histórico deve ser verificado na definição implantada. Versões baseadas em imagem podem não expor o commit. |
| [OpenAPI pública](https://api-docs.render.com/openapi/render-public-api-1.json) e [Dashboard do Render](https://render.com/docs/render-dashboard) | Métricas de serviços e contagens de Workflows, além de faturamento no painel | A especificação não documenta medidor de CPU/RAM nem faturamento por `taskRunId`. Uma fatura do workspace pode reunir computação, retenção e tráfego. |

A API usa Bearer. Uma chave com escopo **Workflows → Read** deve pertencer ao workspace correto e está sujeita ao papel de quem a criou. **Run workflow tasks → Run** autoriza o disparo. O escopo de leitura é separado. O endpoint documenta 401 para credencial ausente ou inválida, 403 para falta de permissão e 404 para recurso não encontrado. Um 404 isolado não comprova a causa. A documentação indica 30 dias de retenção para entradas e resultados dos Workflows. Esse prazo se refere ao estado armazenado e o prazo de disponibilidade dos metadados de cada Task Run continua sem confirmação para este workspace. [Chaves e permissões](https://render.com/docs/api-keys) · [Limites e preços dos Workflows](https://render.com/docs/workflows-limits)

## Funcionamento após a correção

O comando `sync_render_processing_costs` usa o agendador da hospedagem principal, seguindo o padrão do tráfego pago. O Celery Beat existente usa a mesma lógica nas instalações que o executam. A listagem e o detalhe do painel consultam o PostgreSQL. A ação administrativa registra no banco uma reconsulta dos itens arquivados como 404, com intervalo mínimo de 15 minutos entre solicitações. A reconsulta roda no próximo lote do agendador.

A sincronização reutiliza os IDs persistidos e faz exclusivamente GET. Cada lote consulta até 50 execuções por padrão, com limite configurável de 100 e orçamento de aproximadamente 45 segundos antes de iniciar mais consultas. O lock de sessão do PostgreSQL impede lotes simultâneos e se libera se o processo ou a conexão for interrompida. Cada snapshot e suas estimativas são persistidos na mesma transação. Uma falha deixa a execução disponível para retomada. A chave única do provedor e do ID remoto e a chave de tentativa por número preservam a idempotência. O processamento conserva horários e estados terminais conhecidos diante de respostas incompletas ou conflitantes.

Os estados ativos são consultados a partir de dois minutos. Estados como `sleeping` e `suspended` usam intervalo maior. Um terminal recente com detalhes incompletos volta à fila por uma janela limitada. Terminais legados já consultados entram uma vez para capturar o ID da tarefa e recuperar detalhes. Os 404 históricos saem da fila automática com diagnóstico e podem ser reabertos. Timeout e resposta inválida têm recuo por execução. Autenticação, 429, 503 e cota esgotada a partir dos cabeçalhos acionam espera compartilhada entre processos. Os logs registram a chave numérica local e o motivo resumido. [Limites da API](https://api-docs.render.com/reference/rate-limiting)

## Cálculo e consolidação

- As três definições atuais do Workflow neste repositório usam `4c-8g`. O próprio Workflow grava no registro associado à intenção o plano da definição executada. Para o histórico, o operador verifica o plano na versão de cada `taskId` antes de atribuí-lo. Quando a evidência faltar, o plano permanece desconhecido.
- A migração cadastra US$ 1,00/h para `4c-8g` e seu alias `pro_plus` a partir de 2/9/2026 UTC se ainda não houver uma tarifa para o plano. Essa data conservadora é o primeiro dia UTC completo após a mudança anunciada para 1/9. Tarifas existentes são preservadas. Uma tentativa seleciona pela data de início uma única tarifa vigente. Períodos sem tarifa ou com sobreposição continuam sem estimativa. [Mudança de setembro](https://render.com/blog/upcoming-changes-to-workflows-pricing) · [Planos e tarifas](https://render.com/docs/workflows-limits)
- Em plano fixo, a estimativa é a soma do tempo entre início e conclusão de cada tentativa observada, multiplicado pelo preço horário e dividido por 3.600. Fila e intervalos entre tentativas ficam fora desse tempo. Tentativas encerradas com falha ou cancelamento e duração válida também entram. O cálculo usa `Decimal`, com dez casas decimais na gravação, e representa uma aproximação da computação faturada.
- Em Flex, o Render cobra CPU acumulada e memória integrada, com mínimo por tentativa. A função de cálculo aceita ambas as métricas quando medidas e há tarifa vigente. A instrumentação atual expõe tempo de parede, CPU do processo Python e pico do processo. Ela não mede CPU total com FFmpeg nem memória integrada do contêiner. O plano fixo atual não exige essa instrumentação adicional. Uma adoção de Flex pode justificar avaliar cgroups por tentativa, incluindo subprocessos, antes de habilitar estimativas. [Modelo de cobrança](https://render.com/docs/workflows-limits)
- O painel agrega tentativas por projeto, operação, etapa, versão do código e revisão da timeline quando vinculada. A renderização final e a exportação registram a revisão selecionada pelo próprio processamento quando ela existe. Uma revisão sem evidência aparece sem versão vinculada. Uma reutilização de mídia ou proxy é um evento de uso, sem outra tentativa cobrada. Transcrição, preparação de áudio e outras etapas internas que compartilham uma única Task Run integram a operação principal. O custo específico de cada fase interna continua sem granularidade de cobrança. Masterizações independentes podem não ter projeto associado.
- A cobertura conta execuções com algum valor e sem valor em cada categoria. O painel indica valores parciais por execução quando faltam tentativas conhecidas ou o processamento está ativo. Valores confirmados existentes continuam separados das estimativas. O sincronizador não preenche valores confirmados. Faturas agregadas e cobranças de retenção ou banda ficam separadas do custo de computação estimado por tentativa.

## Implantação e recuperação dos registros existentes

1. Na hospedagem principal, aplique `python manage.py migrate`. Configure `RENDER_WORKFLOW_READ_API_KEY` no gerenciador de segredos, com **Workflows → Read** no workspace correto. Quando essa variável fica vazia, o sincronizador tenta usar `RENDER_API_KEY`, que precisa ter acesso de leitura para funcionar.
2. No ambiente com o PostgreSQL dos projetos, execute `python manage.py sync_render_processing_costs --run-id trn-09l4gdcdahjphthlg00bh80dg`. O comando mostra o resultado, status, número de tentativas, ID da tarefa e horário da última leitura sem imprimir o corpo da resposta ou a chave.
3. No agendador da hospedagem, execute `python manage.py sync_render_processing_costs` a cada dois minutos. A fila retoma automaticamente entre lotes e o painel apresenta a última atividade. Para iniciar a recuperação imediatamente após validar a chave, execute `python manage.py sync_render_processing_costs --limit 100`. A saída distingue atualizados (`ok`), falhas (`error`), IDs arquivados (`remote_missing`), espera compartilhada (`deferred`) e vínculos alterados durante o lote (`skipped`). Confira os totais do painel ao final dos lotes.
4. Para históricos sem plano, verifique o `taskId` armazenado em `provider_task_id` e a definição na versão implantada. Aplique `python manage.py sync_render_processing_costs --verified-task-id ID_VERIFICADO --compute-plan PLANO_VERIFICADO` para os registros que correspondem àquele ID. Planos já armazenados e divergentes são preservados e contados para revisão. Use `--reprice` para recalcular estimativas locais depois de atualizar as tarifas. As duas operações são locais.
5. O comando `import_render_history` atende a outro caso: descobrir execuções remotas ausentes do livro-razão. Ele usa cursor e não deduz projeto de entradas ou de datas. A recuperação das 196 execuções já vinculadas usa a sincronização dos IDs existentes.

## Arquivos e verificações

- Sincronização e cálculo em `website/processing_costs/sync.py`, `reconcile.py`, `history.py` e `analytics.py`.
- Vínculos de disparo e instrumentação em `website/processing_costs/dispatch.py`, `registry.py`, `instrumentation.py`, `render_workflow.py` e `website/external_media/{services,tasks}.py`.
- Modelo e operação em `website/models/{__init__,processing_costs}.py`, `website/migrations/0162_render_cost_reconciliation.py`, `website/management/commands/sync_render_processing_costs.py`, `connect/settings.py` e `.env.example`.
- Painel em `website/views/admin_panel/processing_costs.py` e `templates/admin_panel/external_media/{processing_costs,processing_project}.html`.
- Testes em `website/test_processing_costs.py`, `website/test_render_cost_sync.py` e `website/test_cost_dashboard_enhancements.py`.
- Documentação operacional em `docs/custos_processamento_auditoria.md` e `docs/render_video_workflow.md`.

Os testes cobrem estados, múltiplas tentativas, retomada, concorrência em PostgreSQL, limites, autenticação, custos subcentavo, vigência de tarifas e agregação por projeto e versão. A homologação com a API autenticada, a ativação da tarefa agendada na hospedagem e a contagem final da recuperação permanecem dependentes do ambiente de produção.

A suíte direcionada passou com 50 testes em PostgreSQL 16. O teste de recuperação simulou 196 IDs existentes, atualizados em lotes de 50, 50, 50 e 46. A quinta passagem retornou zero atualizações. A migração e os modos de sincronização e recálculo também passaram em um banco isolado. A suíte ampliada executou 89 casos e apresentou duas falhas, ambas reproduzidas no código original: `test_local_worker_generates_and_reuses_mask` e `test_expired_uncertain_action_cannot_create_replacement`.

## Cotação de referência em reais

O sincronizador consulta a PTAX de venda publicada pelo Banco Central para os
últimos 14 dias, guarda a cotação mais recente no PostgreSQL e atualiza a
verificação a cada seis horas. A tela usa essa taxa como referência atual para
converter os totais em USD. A data e o valor da cotação aparecem junto dos
valores, que continuam registrados em USD. A conversão é uma aproximação e
pode variar em relação ao câmbio efetivamente aplicado na fatura.

Após implantar, aplique a migração 0163 e execute
`python manage.py sync_render_processing_costs --limit 100`. O mesmo comando
atualiza a cotação e consulta os registros Render elegíveis. Em uma falha de
consulta ao Banco Central, a última cotação salva permanece visível com sua data.
As taxas administrativas históricas existentes continuam disponíveis para
conversões históricas.
