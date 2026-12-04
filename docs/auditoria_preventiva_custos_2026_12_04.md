# Auditoria preventiva de custos — 4 de dezembro de 2026

## Escopo e parecer

**Reprovada para implantação como validação final**: não foi executada a sessão integrada completa exigida com FFmpeg/ffprobe, S3 e Render simulados. Não há confirmação do deployment nem do bucket real. A presença de dependências Python Celery não comprova um broker operacional; os disparos examinados usam o dispatcher e as funções de tarefa executam `.run()` dentro do Workflow. Isso não prova todos os caminhos, em especial integrações e falhas intermediárias. Nenhum serviço externo ou workload pago foi acionado.

Ambiente: macOS, Python 3.13.5, Django 4.2.16, PostgreSQL 14.18 descartável, Node 25.1.0; SQLite nos testes não concorrentes. FFmpeg/ffprobe não disponíveis no host; Docker daemon indisponível. O container Bookworm 5.1.9 usado anteriormente não foi executado nesta rodada. S3 é filesystem ou mock nos testes e a API Render é simulada; transcrição e os serviços reais não foram usados.

## Operações e custos conhecidos

As tarefas em `render_workflow.py` estão configuradas em código para `4c-8g`: `process_video_work` 21600 s e zero retries; `process_take_analysis` 6900 s e até dois retries; `process_person_segmentation` 300 s e zero retries. A configuração efetivamente implantada não foi verificada. Uma execução pode conter vários FFmpeg, transferências ou chamadas de IA, que não equivalem a execuções Render separadas. As intenções são registradas em `ProcessingRun`, tentativas do provedor em `ProcessingAttempt`; o plano e a versão só são conhecidos se configurados. Custos reais de serviços externos, armazenamento e rede não estão cobertos integralmente pelo ledger.

| Operação | Gatilho e reutilização | Risco/controle |
|---|---|---|
| `project-preview` / `broll-preview` | Upload do vídeo; proxy compartilhado por identidade e receita | Lease e fencing evitam publicação obsoleta; falha de heartbeat pode causar processamento duplo antes de vencer, sem dupla publicação. |
| `take-analysis` | Upload quando habilitada e elegível; cache de análise | Até dois retries no Render, pode usar transcrição externa paga; possível execução enquanto outro processamento usa CPU. |
| `project-run` | Preparação autorizada; cria master de análise necessário, legendas e timeline | Uma intenção, mas diversas passagens de áudio/vídeo e possível IA; master não é proxy de revisão. |
| `project-render` / `review-render` | Aprovação/renderização solicitada ou atualização de legendas aprovada | Pode executar diversas etapas e FFmpeg sobre originais; bloqueio por projeto e chave por operação, revisão de legenda agora diferenciada. |
| `premiere-export` | Ação explícita do usuário | Exportação tem intenção própria; a admissão agora bloqueia a linha do projeto e verifica exportações ativas na mesma transação. Teste concorrente em PostgreSQL criou um único objeto e uma intenção. |
| `preview-artifact` | Solicitação de waveform, miniatura B-roll ou comparação; cache por fonte, versão e opções | Cache frio pode criar intenção durante navegação no editor. É auxiliar, mas contradiz uma garantia absoluta de zero intenções ao abrir tela. |
| `timeline-thumbnail` | Proxy do editor preparado/miniatura solicitada | Cache por versão/token. Cache frio pode criar workflow auxiliar; não é renderização contínua. |
| `person-segmentation` | Confirmação explícita de intervalo; máscaras e cobertura reutilizáveis | Limites de duração, concorrência e reserva; em ausência de tarifa aplica limite conservador. CPU é cobrada no Render apesar de modelo local. |
| `review-preview`, `legacy-prepare`, `legacy-render`, `mastering-analyze`, `mastering-render` | Pedidos das telas de revisão e legadas | Têm intenção registrada quando mapeamento reconhecido; jobs legados/mastering podem não ter projeto no ledger. Verificar uso no produto. |
| `timeline-review-proxy` | Desabilitada no dispatcher | Não inicia render automático; os testes de 100 alterações cobrem um tipo de edição, não todos os elementos. |

## Riscos que permanecem

- **Alto mitigado localmente — duplicidade de Premiere:** a consulta e criação não eram atômicas. `ExternalMediaProjectPremiereExportView.post` agora bloqueia a linha do projeto dentro de uma transação; teste com duas requisições simultâneas em PostgreSQL produziu uma exportação e uma intenção. Falta validar o fluxo completo de exportação em staging.
- **Alto — proxy repetido por heartbeat:** `SharedSourceProxyService._heartbeat` falha fechado na publicação, mas FFmpeg já iniciado pode continuar até o fim enquanto outra reserva é adquirida. Frequência depende de falha de conexão PostgreSQL e duração do trabalho; custo não quantificado.
- **Alto — invalidação ampla dos checkpoints:** `RenderCheckpointCache.key()` inclui hashes de `services.py`, `auto_reframe.py` e `render_cache.py`. Alterações acumuladas nesses arquivos geram cache frio na primeira renderização. Isso é esperado por segurança, mas pode multiplicar codificações no rollout; não foi medido em projetos reais.
- **Médio — artefatos durante navegação:** `cached_preview_response` e `TimelineThumbnailService.request` geram uma intenção quando não há cache válido. A criação é limitada por chave/token; não se comprovou zero intenções na abertura de todas as telas.
- **Médio — armazenamento:** originais, proxies, masters, checkpoints, máscaras, recibos e exportações podem acumular. `JobWorkspace` limpa sucesso/falhas normais; morte abrupta e multipart abandonados requerem inspeção. O inventário de proxies é leitura, sem coleta destrutiva automática. Políticas e referências reais do bucket não foram auditadas.
- **Médio — finanças incompletas:** planos e versões dependem de configuração, tarefas legadas podem não ter projeto, IA, S3 e transferência não estão necessariamente no painel. Alertas são informativos; apenas os limites explícitos de segmentação são limites de admissão. Reserva incerta não é liberada por timeout.
- **Médio — recuperação sob demanda:** intenção incerta além da janela segura não é reenviada. Sem acesso, intenções e indicadores podem ficar desatualizados. Resultados de alguns fluxos podem exigir intervenção manual.
- **Médio — S3 e regiões:** múltiplas requisições Range não provam downloads completos. Regiões do bucket e do Render, versionamento, políticas e tráfego não foram verificados; não estimar custo sem métricas do provedor.

## Testes realizados

PostgreSQL: 29 testes mais um teste concorrente de exportação com Render simulado, incluindo concorrência de intenção, distinção de revisões, falhas e limites de máscara. SQLite: 83 testes de persistência, dispatcher, custos e preparação, dois ignorados. O teste de 100 divisões não chamou o dispatcher nem o proxy contínuo, mas não é sessão de 100 alterações variadas com reprodução e rede. Não foi executado o ciclo completo de upload, transcrição, renderização e exportação com FFmpeg, nem uma execução real de segmentação. Os testes locais não comprovam ausência de chamadas pagas em todas as ações do editor.

## Implantação futura

Antes de implantar: validar em staging a admissão simultânea de Premiere; executar o ciclo integrado exigido com PostgreSQL, FFmpeg/ffprobe, S3 e Render simulados e Celery proibido; revisar ordem de migrations `0135` a `0145` e quaisquer posteriores; implantar primeiro worker que aceita `intent_id`, depois web; configurar `USE_S3`, região e bucket, credenciais, `RENDER_WORKFLOW_ENABLED`, `RENDER_WORKFLOW_TASK`, `RENDER_API_KEY` e segredo estável `RENDER_DISPATCH_ENCRYPTION_KEY`; validar flags e orçamento de segmentação; testar cache frio e permissões; revisar intenções e tarefas antigas e plano de rollback. Sem autorização, nenhum deploy, migration ou workload pago foi executado.
