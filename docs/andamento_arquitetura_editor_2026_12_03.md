# Continuação da arquitetura do editor — 3/12/2026

## Resultado parcial

O compartilhamento de proxies ainda não foi implementado. O upload continua usando `create_project_preview`; `ProjectProxyService.prepare` gera arquivos de fonte próprios para o editor, pois os previews antigos não possuem comprovação de geometria/timing. Não existe ainda uma identidade comum de origem/versão/receita, nem bloqueio entre os dois fluxos ou política de referências compartilhadas no S3.

Uma medição local evidencia um problema adicional de geometria: uma fonte sintética 320×180 com SAR 2:1 e DAR 32:9 gera, na implementação atual, proxy 320×180 com SAR 1:1 e DAR 16:9. É necessário corrigir e testar conjuntamente SAR, rotação, duração, áudio e versões antes de reutilizar indiscriminadamente esses arquivos. Não tratar este resultado como representativo de todos os vídeos.

## Revisões e workflow

A busca por referências encontrou o despacho de `timeline-review-proxy` desabilitado no dispatcher, o método legado de enfileiramento inerte e o corpo da tarefa retornando SKIPPED. A tela e as respostas não selecionam os proxies contínuos legados. O teste de 100 divisões agora observa a fronteira do cliente SDK do Render e a tarefa Celery, substituídos por mocks, e não detectou despacho de proxy contínuo. Não é uma observação de produção e não permite cancelar processos iniciados antes da implantação.

A timeline usa proxies individuais em vários caminhos, mas o enquadramento automático pode recorrer ao master anterior (`framing_master_url`). Assim, reprodução exclusivamente a partir de proxies individuais e paridade completa permanecem pendentes.

## Comparação com o código anterior

Uma cópia temporária do commit HEAD foi testada com os mesmos binários locais usados na auditoria: FFmpeg 9.0 e ffprobe 4.4.1. As duas diferenças de áudio e a falha de seleção da seção `stream_side_data` ocorreram também nessa versão anterior. Isso demonstra que não foram introduzidas pela otimização local de checkpoints, mas não demonstra que áudio esteja correto. Uma repetição posterior também falhou no subcaso VFR, indicando que os resultados podem variar; a causa não foi isolada.

A seleção `stream_side_data` não existe no ffprobe 4.4. A consulta de geometria foi alterada para `-show_streams` em JSON, que mantém o display matrix. Com o ffprobe 4.4, uma amostra local com matriz de rotação 90° foi reconhecida como 180×320 a partir de 320×180; o erro original de seleção deixou de ocorrer. Isso não resolve o caso de SAR acima.

A imagem de build definida no Dockerfile usa `python:3.10-slim-bookworm` e instala FFmpeg por apt sem fixar a versão. Uma imagem local Bookworm construída agora instalou FFmpeg/ffprobe 5.1.9. Nessa imagem, os mesmos três testes passaram tanto no código anterior quanto no atual; a suíte ampliada de renderização e identidade passou no atual (18 testes). Isso delimita os problemas ao ambiente misto testado, mas não explica a divergência de áudio no FFmpeg 9 nem prova a versão da imagem atualmente implantada no Render. Nenhum workflow pago foi executado.

## Pendências e implantação

Concluir serviço de proxy com identidade de conteúdo/versão/configuração, controle de concorrência entre workers, retenção e referências S3, cobertura de todos os templates e projeto livre; corrigir e validar geometria/timing; resolver divergências de áudio e repetir testes com a versão efetiva do worker; concluir sincronização Render, custos por tentativa, métricas, permissões, alertas e conciliação; instrumentar fases de I/O e FFmpeg sem chamar tempo total de encoding. Não existem dados para quantificar custo ou garantir equivalência final nesta rodada.

Antes de implantar: identificar a imagem efetivamente publicada e versão binária; rodar testes em PostgreSQL e FFmpeg correspondentes; validar migrations e permissões; verificar referências ao excluir projetos; executar canário autorizado com vídeos sintéticos e fontes reais adequadamente autorizadas, incluindo vídeos anamórficos/rotacionados, VFR e áudio deslocado; comparar frames, timestamps, áudio e custo por tentativa; monitorar workers antigos e não iniciar benchmarks pagos sem autorização.
