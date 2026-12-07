# Auditoria E2E de Tráfego Pago

A auditoria usa banco de teste, armazenamento local descartável e respostas simuladas da Meta e da IA. A cobertura de contrato verifica o cliente e os formatos exercitados pelas fixtures. As permissões, os ativos, os campos disponíveis e a veiculação na conta da Meta exigem homologação externa autorizada.

## Inventário e cobertura

Os fluxos abaixo correspondem às seções 4 a 22 do roteiro. Os caminhos HTTP estão no [roteamento e views](../website/views/paid_traffic.py#L746). Os [formulários](../website/forms/paid_traffic.py), [modelos](../website/models/paid_traffic.py), [templates](../templates/member/paid_traffic), [serviços](../website/services/paid_traffic) e [comando de operação](../website/management/commands/sync_paid_traffic.py) compõem as etapas de interface, persistência e processamento. Os estados de campanha, pesquisa e operação aparecem nos respectivos modelos e os testes exercitam suas transições por HTTP e pela fila.

| Fluxo | Teste executado | Resultado | Problemas | Correção | Evidência |
|---|---|---|---|---|---|
| Integração Meta | Importação repetida, paginação, prévia e estimativa simuladas | Aprovado com ressalvas | Ativos, escopos e token real pendentes | — | Testes de integração |
| Criação manual | Formulário, rascunho, edição, evento e orçamento | Aprovado com ressalvas | Combinações de objetivos e destinos limitadas | — | Testes HTTP e jornada |
| Criação inteligente | Assistente, pesquisa e aplicação de estratégia | Aprovado com ressalvas | Qualidade de estratégias reais e compatibilidade criativa pendentes | — | Navegador e jornada |
| Grupos | Herança, regiões e quatro fases | Aprovado com ressalvas | Duplicação, pausa individual e métricas por grupo pendentes | — | Jornada e testes de integração |
| Anúncios | Arte PNG, entrada MP4 e resposta simulada de processamento | Aprovado com ressalvas | MP4 exercita assinatura, processamento real e publicação existente pendentes | — | Jornada e testes de integração |
| Planejamento financeiro | R$ 600 em quatro fases, alteração sem autorização e campanha externa em revisão | Aprovado com ressalvas | Modalidade diária real e limites da conta pendentes | — | Jornada e testes de integração |
| Publicação | Envio pausado, resposta perdida, reconciliação, clique repetido e anúncio remoto extra | Aprovado com ressalvas | Upload com resultado ambíguo exige conferência manual. Homologação de payloads pendente | — | Jornada e teste da fila |
| Gestão ativa | Ativação, encerramento e sincronização | Aprovado com ressalvas | Edição, duplicação e pausa por nível têm cobertura parcial | Sincronização reconhece pausa externa confirmada | Jornada |
| Métricas | Séries, alcance consolidado e relatório final com respostas simuladas | Aprovado com ressalvas | Disponibilidade por dimensão, ausência versus zero e escala de dados pendentes | — | Jornada e testes de integração |
| Gestor IA | Geração com amostra de impressões e resposta estruturada | Aprovado com ressalvas | Qualidade contextual, saturação e dados desatualizados pendentes | — | Jornada |
| Aplicação de recomendações | Aprovação e repetição da ação | Aprovado com ressalvas | Aplicação remota e falha parcial nessa ação ainda sem cobertura equivalente | — | Jornada |
| Inteligência de Mercado | Pesquisa rápida, fonte, relatório, aplicação, isolamento e cancelamento | Aprovado com ressalvas | Pesquisa profunda com mídia real e indisponibilidade externa pendentes | — | Jornada e testes de pesquisa |
| Mídia e Secretaria | Navegação, vínculo com evento e regressão de operações da Mídia | Reprovado | Quatro testes das operações de Mídia falharam | — | Navegador e suíte Mídia |
| Permissões | Acesso negado, isolamento de pesquisa e bloqueio financeiro | Aprovado com ressalvas | Matriz completa de papéis e ativos externos pendente | — | Testes HTTP |
| Sincronização e tarefas | Execução pelo comando, importação repetida, recuperação e bloqueio PostgreSQL | Aprovado com ressalvas | Todas as combinações de reinício, rate limit e falha de banco pendentes | — | Jornada e concorrência |
| Alterações externas | Campanha em revisão, campanha pausada e anúncio extra | Aprovado com ressalvas | Detecção contínua de mudança de criativo, datas e arquivamento pendente | Status de pausa atualizado no Connect | Jornada |
| Encerramento e aprendizado | Estado final, sincronização, relatório e memória estratégica | Aprovado com ressalvas | Pausa automática no horário do evento e comparação de criativos pendentes | — | Jornada |
| Interface | Chromium em 375, 768 e 1440 px, navegação e modais | Aprovado com ressalvas | Validação de submissão e acessibilidade de todos os modais pendente | — | Teste Playwright |
| Desempenho | Repetições locais dos principais GETs | Aprovado com ressalvas | Carga de produção e latência externa pendentes | — | Medições do cenário |
| Homologação externa | Aguarda conta institucional de teste e autorização | Bloqueado | Escopos, ativos, elegibilidade, status de revisão e payloads reais | — | Requisitos na documentação da integração |

Dos 20 fluxos da matriz, 19 foram exercitados ao menos parcialmente. São 18 aprovados com ressalvas, um reprovado e um bloqueado. Os subcenários pendentes de cada fluxo ficam descritos na própria matriz. O cenário simulado do Romper da Promessa passou no PostgreSQL com orçamento de 60.000 centavos, fases de R$ 120, R$ 180, R$ 100 e R$ 200 e segmentação em Maricá, Niterói e São Gonçalo. A IA e a Meta foram simuladas. A etapa de aprendizado demonstrou que uma campanha posterior consulta o histórico registrado.

## Defeitos e correções

| Prioridade | Reprodução | Resultado anterior e causa | Resultado após ajuste e evidência |
|---|---|---|---|
| P1 | Pausar uma campanha ativa diretamente na Meta e sincronizar | O estado configurado era salvo, mas o estado local podia continuar ativo. O detalhe usava o estado local para habilitar a reativação. | O estado local passa a pausado. A jornada confirma a pausa externa e o encerramento posterior. [Sincronização](../website/services/paid_traffic/metrics.py) · [Regressão](../website/test_paid_traffic_e2e.py) |
| P2 | Abrir o detalhe de campanha com quatro anúncios | O resumo fazia uma consulta de métricas para cada anúncio. | Uma consulta carrega as métricas dos anúncios e o resumo continua separado por anúncio. O total caiu de 25 para 22 consultas no cenário. [Detalhe](../website/views/paid_traffic.py) · [Regressão](../website/test_paid_traffic_e2e.py) |
| P1 | Editar uma demanda de evento e alterar responsáveis | A fixture esperava uma tarefa, mas nenhuma foi vinculada ao conteúdo ao executar o teste. A origem do desvio ainda precisa ser isolada. | Pendente. `test_member_can_edit_event_demand_assignments` em [Operações de Mídia](../website/test_media_operations.py). |
| P1 | Editar datas de uma demanda ou aplicar um template de tarefas | Divergência entre datas absolutas, deslocamento relativo e as expectativas das fixtures. Um teste recebeu deslocamento de -30 dias e outro recebeu uma data absoluta onde esperava ausência de data. | Pendente. `test_event_demand_edit_uses_absolute_task_dates` e `test_template_item_steps_apply_as_tasks_in_form_order` em [Operações de Mídia](../website/test_media_operations.py). |
| P1 | Abrir a edição de um evento com datas adicionais | O formulário renderizado não apresentou o valor de 16/10/2026 esperado pelo teste. A origem do desvio ainda precisa ser isolada. | Pendente. `test_event_edit_modal_shows_and_updates_additional_dates` em [Operações de Mídia](../website/test_media_operations.py). |

Os testes de segurança confirmaram a pausa no envio parcial, a rejeição de anúncio remoto extra, a retomada sem duplicação, a reserva financeira de campanha externa em revisão e a exclusão mútua do worker em PostgreSQL. Permanecem abertas as lacunas de homologação e os fluxos P1 parciais da [auditoria funcional](trafego_pago.md). A liberação para campanhas reais segue pendente.

A regressão focada de Tráfego Pago e Escalas passou em 62 testes no PostgreSQL. As quatro falhas de Operações de Mídia foram reproduzidas isoladamente no SQLite e também em uma cópia do commit-base, anterior às mudanças da auditoria.

## Desempenho local

Amostra de 25 requisições por tela, via cliente Django e PostgreSQL local, sem transporte HTTP ou latência externa. O cenário inclui duas campanhas e quatro anúncios. P99, carga elevada, volume histórico, tempo de processamento de mídia e latência dos provedores ficam fora desta medição.

| Tela | P50 antes / depois | P95 antes / depois | Consultas antes / depois |
|---|---:|---:|---:|
| Dashboard | 9,5 / 7,8 ms | 11,9 / 8,6 ms | 20 / 20 |
| Listagem | 10,0 / 10,0 ms | 13,1 / 12,4 ms | 9 / 9 |
| Detalhe e métricas | 12,9 / 12,2 ms | 13,7 / 14,0 ms | 25 / 22 |
| Assistente | 5,1 / 5,1 ms | 6,1 / 5,5 ms | 6 / 6 |
| Edição | 5,7 / 5,7 ms | 6,1 / 5,9 ms | 7 / 7 |

O ganho confirmado é a redução de consultas no detalhe. A latência medida no detalhe variou entre execuções.

## Gherkin dos fluxos críticos

```gherkin
Feature: Publicação recuperável e controle financeiro

  Scenario: A resposta de criação do anúncio se perde
    Given o Romper da Promessa com R$ 600 aprovados em quatro fases
    When a Meta simulada cria o anúncio e perde a resposta
    Then a campanha remota permanece pausada
    And a operação fica incerta
    When a reconciliação encontra o anúncio persistido
    Then o processamento termina com uma campanha e quatro anúncios

  Scenario: Um anúncio externo altera a estrutura aprovada
    Given uma campanha publicada e pausada com quatro anúncios aprovados
    When o operador pede a ativação após surgir um anúncio extra no grupo
    Then a operação falha e a campanha permanece pausada

  Scenario: Uma campanha externa em revisão compromete parte do limite
    Given uma campanha externa configurada como ativa e ainda em revisão
    When o orçamento proposto ultrapassa o limite após incluir essa campanha
    Then a aprovação deve ser bloqueada

  Scenario: Um membro sem permissão tenta alterar a verba
    Given um membro autorizado a visualizar e editar campanha
    When ele envia uma alteração de orçamento sem permissão financeira
    Then o acesso é negado e o orçamento permanece registrado

  Scenario: Dois workers tentam processar a fila
    Given um worker com bloqueio ativo no PostgreSQL
    When outro worker inicia ao mesmo tempo
    Then somente o primeiro recebe o bloqueio
    And o segundo pode executar depois que o bloqueio é liberado
```
