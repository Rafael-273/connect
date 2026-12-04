# Preparação de vídeo: medições locais e alterações

## Ambiente e escopo

Bookworm arm64, Python 3.10.22, FFmpeg e ffprobe `5.1.9-0+deb12u1`; contêiner limitado a 4 CPUs e 4 GiB sobre Apple M2 (8 CPUs físicas, 16 GiB no host; Docker informa ~7,65 GiB disponíveis). A imagem local medida é `sha256:8c0c38d745daca28cd3707d9d788a53beff5c1e9ed44a002f4275336a8925ea9`. O Dockerfile do experimento está em `Dockerfile.bookworm`, com digest da base e versão FFmpeg usados na medição fixados. As dependências Python transitivas e os demais pacotes APT não estão fixados por lock; confira `ffmpeg -version` e `ffprobe -version` antes de comparar. Não se conhece a versão efetivamente implantada no Render. Não foram acessados Render, S3 ou recursos pagos.

Foram feitas três amostras por condição, sequencialmente, com cache de páginas aquecido. Cada fixture sintética usa testsrc2 e áudio senoidal AAC, a 30 fps: pequeno 5 s em 640×360; médio 15 s e grande 30 s em 1280×720. Esses nomes descrevem **fixtures pequenas**, não projetos de produção pequenos/médios/grandes. A fixture do master usa projeto de template e isola `ProjectProxyService.prepare`, com o proxy individual simulado; a fixture de origem usa uma fonte real e o proxy compartilhado já criado. Não houve rede ou S3, e nem montagem integral de template, edição livre, B-roll, múltiplos cortes, textos ou efeitos. A primeira geração do proxy compartilhado é feita antes da medição de cache quente e não é gratuita. A comparação não prova o tempo total de um projeto ou economia no Render.

Cada célula mostra mediana em segundos e intervalo mínimo–máximo de três medidas. O tempo de CPU é o incremento de CPU de subprocessos; depois não houve subprocesso de vídeo nas condições medidas, mas o Python ainda executou código, consultas e hash. O pico `ru_maxrss` é o máximo cumulativo dos processos filhos do teste, incluindo geração de fixtures e verificações prévias, **não** uma medição isolada por operação, logo não permite afirmar redução de memória. Variações pequenas em milissegundos não são uma economia de projeto por si mesmas.

| Operação / fixture | Antes: mediana (intervalo), s | Depois: mediana (intervalo), s | Redução local | Encodes de vídeo antes → depois | CPU filhos mediana antes → depois, s |
| --- | ---: | ---: | ---: | ---: | ---: |
| Master de conveniência, pequena | 0,3840 (0,3802–0,3989) | 0,0019 (0,0018–0,0054) | 99,5% | 1 → 0 | 0,523 → 0 |
| Master de conveniência, média | 0,8973 (0,8788–0,9069) | 0,0019 (0,0019–0,0027) | 99,8% | 1 → 0 | 2,533 → 0 |
| Master de conveniência, grande | 1,6815 (1,5800–1,7294) | 0,0019 (0,0018–0,0027) | 99,9% | 1 → 0 | 4,856 → 0 |
| Proxy de origem quente e compatível, pequena | 0,2053 (0,2024–0,2264) | 0,0038 (0,0034–0,0039) | 98,2% | 1 → 0 | 0,364 → 0 |
| Proxy de origem quente e compatível, média | 0,6604 (0,6563–0,6766) | 0,0102 (0,0098–0,0104) | 98,5% | 1 → 0 | 2,107 → 0 |
| Proxy de origem quente e compatível, grande | 1,3096 (1,2986–1,3223) | 0,0163 (0,0160–0,0164) | 98,8% | 1 → 0 | 4,185 → 0 |

No experimento do master, foram eliminados 1 FFmpeg e 5 ffprobes por preparação, além de um arquivo local de aproximadamente 0,95 / 6,18 / 12,42 MB. No experimento de origem, foram eliminados 1 FFmpeg e 1 ffprobe por fonte compatível, além da recriação do arquivo local. Em S3, o caminho reaproveitado não faz staging/upload de outro proxy temporário; teste com S3 é simulado e não mede tráfego nem custo. O pico cumulativo de filhos observado para a maior fixture foi 177.264 KiB antes e 163.140 KiB depois no teste do master, e 177.824 KiB antes e 178.736 KiB depois no teste de origem; ambos incluem outros processos e não são comparáveis como pico do job. Os JSONs `review_master_{before,after}.json` e `source_proxy_{before,after}.json` registram cada amostra.

A saída de origem reutilizada teve hashes iguais de todos os frames decodificados (framemd5) e do áudio decodificado nas três fixtures antes/depois. A qualidade não foi reduzida. Não houve comparação visual frame a frame do compositor no navegador com o master dispensado, e não há conclusão de fidelidade para todos os templates, dispositivos, fontes VFR/rotacionadas ou efeitos a partir desse benchmark. Os testes de planos completos e fallback legados cobrem as decisões de roteamento, mas não substituem essa comparação visual.

## Alterações e limites

1. A preparação não gera `__review-master__` adicional se não há decisão de enquadramento automático que o utilize ou se todos os planos ativos têm geometria e keyframes válidos para o compositor por fontes. Planos incompletos, inválidos ou legados conservam a geração anterior; proxies legados existentes não são apagados. O navegador prioriza planos válidos nos proxies de origem e usa o master apenas como fallback. Ainda é necessário validar a paridade visual com um navegador real para vários templates, sobretudo reabertura após renderização.
2. Na preparação com legendas, uma origem sem trim pode reutilizar o proxy compartilhado quando a identidade da fonte e receita (largura máxima, FPS, CRF e bitrate de áudio) coincidem exatamente com a receita anterior. Cache frio pode precisar gerar esse proxy; uma origem com trim ou receita diferente conserva a codificação anterior. Os defaults observados (`community-1` 960/CRF 27 versus configurações 854/CRF 30) **não** satisfazem essa condição; não se mudou qualidade para forçar hit. Em falha S3 da resolução segura, não há fallback para um input remoto mutável; em armazenamento local há fallback para o caminho anterior.

O master de análise `project_source.mp4` ainda é produzido em `ExternalMediaProjectPipeline.run`: ele alimenta transcrição/legendas, análise de ruído, multicâmera e persistência do job, além de manter uma base de tempo para decisões e enquadramentos. Eliminá-lo exige trocar essas dependências por análise de áudio/origens com mapeamento testado de timestamps. Não há evidência aqui para removê-lo globalmente. A renderização final continua usando originais e seus checkpoints; não houve stream copy adicional, mudança de encoder/CRF/FPS/GOP, nem alteração de plano. Alterar `services.py` invalida checkpoints cuja chave inclui seu hash, portanto a primeira renderização após implantação pode ser mais cara e lenta.

## Testes e regressão conhecida

Antes das mudanças, 30 testes de proxies compartilhados, geometria, VFR, áudio, enquadramento e identidade de checkpoint: **OK, um ignorado**. Depois, suíte ampliada com persistência do editor e novos testes: **73 OK, dois ignorados** em SQLite; casos de concorrência que exigem PostgreSQL não foram executados nessa rodada. Os testes JS de enquadramento e continuidade: **15 OK**. Os acessos S3 dos testes são simulados.

O teste `test_proxy_and_delivery_preserve_audio_content_at_the_same_cut_boundaries` falhou em 3,82 s: correlação -0,0014778 versus mínimo 0,98. No estado anterior a esta rodada, reconstruído em cópia temporária, o mesmo teste com a mesma imagem e limites falhou com **o mesmo valor**. Três outros testes direcionados de sincronização, concatenação e reutilização de normalização passaram. A falha preexistente impede declarar paridade geral de áudio ou ausência global de regressões; não foi corrigida nesta rodada. A imagem possui FFmpeg/ffprobe 5.1.9, mas isso não garante equivalência com o worker implantado.

## Reprodução local e próximos passos

Crie um checkout descartável com as alterações atuais. Aplique `prepare_optimization.patch` em reverso para reconstruir o comportamento anterior desta rodada (a implementação anterior de `_create_proxies` foi reconstruída semanticamente em uma cópia; o benchmark não exercita checkpoints). Os arquivos do usuário anteriores a esta rodada não fazem parte de um commit limpo e não devem ser revertidos no checkout de trabalho. Execute a suite de teste com `website.editor_browser_test_settings`, storage local e banco SQLite temporário. Em seguida, para cada estado, construa `Dockerfile.bookworm`, limite o contêiner a `--cpus=4 --memory=4g` e execute, isoladamente:

```
REVIEW_MASTER_BENCH_OUTPUT=/bench/master.json python manage.py test website.benchmark_review_master.ReviewMasterBenchmark --settings=website.editor_browser_test_settings --noinput
SOURCE_PROXY_BENCH_OUTPUT=/bench/source.json python manage.py test website.benchmark_source_proxy.SourceProxyBenchmark --settings=website.editor_browser_test_settings --noinput
```

Monte o checkout em `/workspace` e diretório local descartável em `/bench`; não monte credenciais ou buckets de produção. Os testes geram arquivos sintéticos e apagam seu diretório temporário.

Para a próxima rodada: esclarecer a divergência de áudio e validar antes/depois de correções; medir projetos reais representativos de template e edição livre, com cache frio/quente, legendas, B-roll, efeitos e durações maiores; medir transferências efetivas, CPU/RSS de subprocessos e o tempo completo por fase. Depois desenhar análise de áudio por origem e mapeamento temporal para eliminar o master inicial com testes de transcrição, ruído, multicâmera e enquadramento. Só então comparar planos de máquina por execução concluída e avaliar paralelismo, limites de memória, rede e retries. Não foi possível calcular preços ou custos reais, e nenhum plano foi alterado.
