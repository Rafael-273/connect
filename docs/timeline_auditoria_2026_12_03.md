# Auditoria parcial da timeline — 3 de dezembro de 2026

## Escopo e achados

A revisão do código encontrou dois elementos de vídeo principais reciclados, pré-carregamento da próxima descontinuidade, relógio baseado em `requestVideoFrameCallback` com fallback, e tolerância de um frame para alinhamento ao mudar de fonte. O áudio musical é acompanhado pelo relógio de reprodução. Gestos usam estado temporário e coalescência por frame, com persistência após a operação; miniaturas são carregadas apenas na região visível. B-rolls ativos são preservados e, fora deles, são mantidos no máximo dois itens próximos.

A busca por intervalos utilizava máximo acumulado: uma sobreposição de longa duração podia obrigar a visitar todos os itens posteriores já expirados. O índice agora combina busca curta com uma árvore de máximos. A ordem original, os limites semiabertos e as referências aos objetos editoriais são preservados. Para 20.001 itens, a árvore ocupa 512 KiB de dados numéricos adicionais, além dos objetos e do índice anterior.

Na composição legada de B-roll, o FFmpeg limita a duração das transições à metade do clipe (e usa mínimo de 50 ms antes do limite). A interface não aplicava o mesmo limite. Para um clipe de 1 s com entrada e saída de 3 s, no meio do clipe a opacidade no navegador era 0,166667; depois passou a 1, coincidindo com a regra do renderizador. A alteração não muda transições modernas com especificação própria.

## Medições reproduzíveis

`timeline_index_benchmark.cjs` compara o arquivo no git com o arquivo de trabalho em Chrome headless. Em uma execução local no mesmo computador, com 5.000 consultas após aquecimento:

| Cenário sintético | Antes | Depois |
| --- | ---: | ---: |
| 20.000 intervalos curtos, um ativo | 0,9 ms | 1,1 ms |
| 20.001 intervalos, sobreposição longa e dois ativos | 126,4 ms | 5,6 ms |

A construção do índice levou respectivamente 2,3 e 2,9 ms no primeiro cenário e 1,6 e 1,7 ms no segundo. São tempos agregados de microbenchmark, não latência de interface, FPS ou comparação entre dispositivos; os números variam entre execuções.

Em um ensaio separado no Chrome headless, um vídeo VP8 sintético de 160×90 com áudio e três trocas preparadas apresentou 67 callbacks em 2.483,2 ms (26,58 callbacks/s), zero frames descartados nos contadores reportados pelos dois decodificadores ao final (21 e 22 frames totais, respectivamente) e intervalos excedentes entre callbacks de 33, 67 e 50 ms nas trocas. As métricas dos elementos são instantâneos após mudanças de fonte e não constituem contagem total de frames de toda a sessão nem medem um congelamento de pixels. Não há medição comparável anterior desta reprodução.

Na interface real com fixture isolada e 1.000 legendas, um teste de scrubbing registrou p95 de 0,3 ms entre o evento `pointermove` observado e o próximo callback de animação (36 amostras), preservando os nós existentes. Esse número não inclui o decode nem comprova latência de apresentação do frame. Os testes de toque em viewport móvel, corte, descarte e autosave passaram no Chrome emulado.

A fixture de recursos de B-roll visitou 50 e 100 itens sequenciais, com pico de três vídeos carregados e zero após sair dos intervalos. Ela usa uma mesma mídia sintética, sem representar uso real de rede ou memória em bytes.

## Limitações

A reprodução de enquadramentos automáticos ainda pode consultar trechos do master previamente produzido, e não reproduz todos os efeitos diretamente sobre proxies individuais. A tipografia do navegador e a do libass, LUTs, ganho de voz positivo, transições e demais efeitos ainda precisam de comparação visual e temporal com renders reais. A análise não estabelece paridade geral com o FFmpeg, nem cobre todas as combinações de templates, taxa de quadros variável, SAR/DAR e orientações.

Não foram medidos uso de memória em bytes, latência real de seek, latência de drag, uso prolongado, FPS antes/depois da interface inteira, dispositivo físico Android ou Safari no iPhone. O teste móvel em Chrome emulado não substitui esses ensaios. Também não foi validado S3 ou rede lenta real. Não há base para afirmar ausência de travamentos ou paridade visual em todos os dispositivos.

Para reproduzir os ensaios locais, informe `FILADELFIA_PLAYWRIGHT_MODULE` e `FILADELFIA_CHROME_PATH` e execute com Node o benchmark neste diretório, `static/tests/editor_preview_resources.browser.cjs` e `static/tests/editor_playback_continuity.browser.cjs`. Os scripts criam apenas mídias sintéticas locais.
