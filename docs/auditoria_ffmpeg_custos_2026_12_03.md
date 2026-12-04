# Auditoria parcial de processamento — 3/12/2026

## Escopo e limites de medição

O módulo administrativo de custos existente nesta árvore ainda não executa sincronização automática do Render nem coleta consumo, e não permite medir o custo por operação com dados reais. Não foram consultadas contas Render ou S3, nem executados workflows pagos. O logger FFmpeg existente mede tempo total do subprocesso; seu campo de duração de entrada remota não isola rede de decode, filtros ou encode, e sua estimativa de bytes não mede tráfego efetivo. Portanto download, upload, CPU/RAM por etapa, tempo ocioso, faturamento, e comparação entre planos não foram medidos.

O caminho atual já possui checkpoints versionados de normalização e concatenação, processamento de áudio com cópia de vídeo reduzida e concatenação em lotes com seeks precisos. O cache é opcional, validado, tem TTL e depende de limpeza agendada. A fonte S3 usa URL assinada e leituras HTTP Range, portanto várias referências não provam múltiplos downloads completos. A limpeza do workspace é responsabilidade de `JobWorkspace`.

A reutilização de proxies de upload e editor, estudada em tarefa anterior, ainda não foi implementada integralmente. Renderização automática da timeline foi desativada na árvore local, mas isso não demonstra o estado do deploy. Os dois handlers de workflow atualmente usam o plano `4c-8g`; não foi demonstrado que outro plano produza custo menor por conclusão. Não foram alterados plano, CRF, codec, filtros, resolução, FPS ou parâmetros do encoder.

## Mudança isolada: identidade repetida no mesmo grupo

Ao compor uma chave de checkpoint de concatenação, várias fatias do mesmo arquivo local calculavam repetidamente SHA-256. Agora referências locais com mesmo caminho e metadados de arquivo são identificadas uma vez por grupo. Antes de reutilizar, o arquivo é `stat`ado novamente; o cache temporário é descartado ao terminar o grupo. O grupo seguinte recalcula a identidade. Fontes S3 continuam fazendo sua verificação de identidade individual, pois as URLs atuais não estão necessariamente fixadas a uma versão imutável do objeto. Não há mudança no FFmpeg nem reutilização de novos intermediários.

Medido em computador local, cinco execuções por caso, mesmo arquivo binário temporário de 64 MiB e oito referências; a fonte já estava no cache de páginas:

| Operação | Antes | Depois | Melhoria | Custo | Memória | Qualidade |
| --- | ---: | ---: | ---: | --- | --- | --- |
| Identificação do grupo, tempo decorrido mediano | 0,25814 s | 0,03175 s | 87,7% | Não medido | pico acumulado do processo 79.462.400 bytes, não isolado por caso | Nenhuma alteração no encode |
| Identificação do grupo, CPU mediana | 0,25656 s | 0,03169 s | 87,6% | Não medido | idem | idem |

O ganho é somente na identificação repetida, não no tempo total do projeto. A leitura muda de aproximadamente 512 MiB para 64 MiB no caso sintético; o teste não usou vídeo, S3 nem entradas pequenas/médias/grandes reais. O pico de RSS foi consultado no mesmo processo e não permite comparar memória entre as duas fases. Como a chave do checkpoint inclui hashes do código, esta alteração invalida checkpoints anteriores de normalização e concatenação, causando cache frio na primeira execução após implantação.

Reproduzir: `PYTHONPATH=. python docs/performance_audit/checkpoint_identity_benchmark.py`, com dependências do projeto instaladas. Os dados são sintéticos e temporários.

## Testes e problemas observados

- Três testes de identidade em lote verificam reuso, alteração do arquivo durante/entre grupos e ausência de deduplicação de S3.
- Três testes direcionados com FFmpeg local verificaram reuso do checkpoint, invalidação da fonte e igualdade de frames e áudio em cortes tardios, passando.
- A rodada ampliada de 17 testes terminou com duas falhas e um erro: um `ffprobe` local não reconheceu `stream_side_data`; duas comparações de áudio de normalização não foram iguais no ambiente FFmpeg local. Essas falhas não foram isoladas ou resolvidas e impedem afirmar ausência geral de regressões. O resultado não demonstra que sejam causadas por esta mudança.
- FFmpeg e ffprobe locais vieram de pacotes distintos e não representam necessariamente a build do Render. Não foram medidos PSNR/SSIM, sincronização, custos e desempenho no ambiente de produção.

Permanecem necessários profiling por etapa, benchmarks reproduzíveis de projetos reais pequenos/médios/grandes, instrumentação e sincronização no painel, conciliação financeira e testes em Render/S3 com dados e recursos autorizados.
