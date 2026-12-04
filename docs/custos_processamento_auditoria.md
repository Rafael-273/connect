# Custos e processamento: investigação inicial

Esta implementação contém o esquema inicial, primitivas de cálculo, um mapa de operações e uma função para aplicar respostas já obtidas da API. Registra de forma best-effort o ID retornado pelo dispatcher do Render; inclui uma listagem administrativa inicial, mas não consulta a API automaticamente. Não deve ser usada como contabilidade completa.

## Fontes oficiais consultadas em 3/12/2026

- [Limites e preços de Workflows](https://render.com/docs/workflows-limits): planos fixos são cobrados por duração, proporcional ao segundo; Flex usa tempo acumulado de CPU e consumo de memória, com valor mínimo por execução. A retenção de estado e a banda de saída são cobranças separadas.
- [Iniciar execução](https://api-docs.render.com/reference/createtask): aceita `task`, `input` e chave opcional de idempotência válida por 24 horas no workflow.
- [Consultar execução](https://api-docs.render.com/reference/gettaskrun): status, entrada, resultados, erro, identificadores de tarefa/pai/raiz, retries e tentativas com horários; não confundir CPU com tempo corrido.
- [Listar execuções](https://api-docs.render.com/reference/listtaskruns): paginação por cursor e filtros; `taskSlug` sem versão filtra a versão mais recente, portanto importar histórico requer cuidado.
- [Eventos SSE](https://api-docs.render.com/reference/streamtaskrunsevents): evento de conclusão para IDs informados; a conexão pode terminar após 30 minutos sem eventos, sendo necessário polling.
- [Especificação OpenAPI](https://api-docs.render.com/openapi/render-public-api-1.json): os detalhes documentados da execução não incluem plano, custo, métricas de CPU ou memória. O detalhe da tarefa inclui `workflowVersionId`, mas o esquema documentado não inclui o plano. Não assumir que métricas vistas no dashboard estão disponíveis nessas respostas.

A página de preços informa em dezembro de 2026 o plano 4c-8g a US$ 1 por hora e o Flex a US$ 0,20 por CPU-hora e US$ 0,05 por GB-hora, com mínimo equivalente a 1 segundo usando 0,1 CPU e 0,1 GB. A mudança de preços anunciada para 1/9/2026 impede aplicar essas tarifas cegamente a execuções antigas. Nenhuma tarifa é cadastrada automaticamente.

## Primitivas adicionadas

`website.processing_costs.pricing` aceita tarifas explícitas e versão temporal, calcula por tentativa em `Decimal`, exige duração para plano fixo e tanto CPU acumulada quanto memória integrada para Flex. Retorna indisponível se faltar qualquer dado necessário; sobreposição de tarifas é erro. Sem arredondamento por tentativa, para permitir agregação posterior. Valores confirmados, conversão de moeda, faturamento de estado e transferência não são estimados por esse código.

Os modelos `ProcessingRun`, `ProcessingAttempt` e `ProcessingRate` fornecem restrições de unicidade por execução e tentativa. `apply_render_details` atualiza uma execução existente a partir de uma resposta de detalhes, sem buscar credenciais ou invocar a API.

`website.processing_costs.operations` descreve os argumentos das operações existentes, incluindo tarefas legadas. IDs numéricos de classes diferentes não são intercambiáveis e o mapa sozinho não comprova a associação histórica de um run a um projeto.

## Trabalho necessário antes da entrega

Recuperação durável de registros perdidos entre a aceitação remota e a gravação local; cobertura de Celery e tarefas que contornem o dispatcher; captura de contexto do autor e projeto; sincronização assíncrona, paginação, backoff e reconciliação; importação histórica com identificação conservadora; tarifas e câmbio versionados em banco; dashboard completo, filtros adicionais, alertas e testes de acesso ampliados; testes integrados de retries e conciliação com dados reais autorizados. Uma chamada remota pode ser aceita e a resposta se perder antes de persistir o ID, portanto um desenho durável deve usar chave de idempotência apropriada e tratar esse intervalo explicitamente. Não presumir que uma tentativa cancelada nunca seja faturada nem que a ausência de horários signifique custo zero.

## Sincronização inicial implementada

A task Celery `external_media.sync_processing_costs` consulta até 50 execuções pendentes a cada dois minutos, usando `GET /v1/task-runs/{id}` com timeout. Erros registram apenas status HTTP ou uma mensagem genérica; 429 respeita Retry-After numérico, com recuo exponencial limitado a uma hora. O endpoint manual apenas agenda a task. É necessário executar Celery Beat e um worker da fila `celery`. Execuções terminais já sincronizadas não são consultadas novamente automaticamente; uma conciliação posterior ou dados tardios exigem mecanismo adicional.

A configuração opcional `RENDER_WORKFLOW_COMPUTE_PLAN` e `RENDER_WORKFLOW_CODE_VERSION` registra esses valores no momento do disparo. Configure-os somente se corresponderem ao workflow implantado e a todas as tarefas despachadas; a API de detalhes consultada não documenta plano. Tarifas devem ser cadastradas manualmente em `ProcessingRate` com período e fonte válidos. Cada tentativa concluída é estimada pela tarifa vigente; tarifas sobrepostas, plano desconhecido, horários ausentes ou métricas Flex ausentes mantêm o valor indisponível. Não há tarifa ou câmbio presumido. Retenção de estado e banda não fazem parte dos cálculos.

A implementação continua parcial: não cobre chamadas que contornem o dispatcher, falhas entre aceitação remota e gravação local, importação histórica paginada, cache hits de proxies, métricas internas, conversão cambial operacional, alertas, sincronização de filhos e conciliação de faturas. Portanto a listagem não deve ser tratada como total financeiro completo. Antes de implantar, aplique as migrations em staging, configure o worker e teste permissões de leitura do token e tarifas, sem expor o segredo ao navegador.

## Importação histórica incremental

`python manage.py import_render_history --workflow-id ID --checkpoint NOME --pages 1` lê a API oficial de task runs por cursor, limitada a 100 resultados por página, e consulta o detalhe de cada ID. O cursor é persistido apenas após a página completa; uma interrupção ou HTTP 429 deixa a página elegível para repetição. Reexecuções fazem upsert pelo ID remoto e pelas tentativas; não lançam novos workflows. O checkpoint fica associado ao workflow indicado. A API pode aplicar limites ou reter apenas parte do histórico; a importação precisa ser repetida até concluir e não prova cobertura total. Não foi executada com credenciais reais.

A associação histórica a um projeto permanece intencionalmente ausente quando não há prova confiável. A interface informa pendências e lacunas, sem inferir uma porcentagem de cobertura. O dispatcher ainda não registra uma intenção durável anterior ao envio nem aplica a chave de idempotência no POST; portanto aceitação seguida de falha de resposta ou falha do banco continua podendo produzir um processamento desconhecido. A importação pode encontrá-lo se a API ainda o listar, mas não garante atribuição ou recuperação completa. Não reenvie automaticamente um disparo de resultado incerto.

Faturas agregadas podem ser registradas manualmente por administradores na aba de custos, com período, referência única, origem e autor. Elas não são atribuídas automaticamente a projetos nem somadas às estimativas. Como podem incluir retenção de estado e tráfego, a diferença entre um valor agregado e as estimativas computacionais não equivale automaticamente a erro de conciliação; o detalhamento e a reconciliação formal continuam pendentes.

Na importação histórica, a data de solicitação agora permanece desconhecida quando a API não fornece `enqueuedAt` das tentativas; quando existe, usa o primeiro instante informado. Não se usa a data local de importação como se fosse data de disparo. Registros já importados pela versão anterior não são alterados automaticamente: podem conter datas artificiais e exigem reconciliação antes de serem usados em indicadores financeiros por período.
