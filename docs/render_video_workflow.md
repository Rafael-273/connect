# Worker de vídeo sob demanda no Render

O site Django permanece na hospedagem principal. Quando
`RENDER_WORKFLOW_ENABLED=TRUE`, todos os jobs de Mídia Externa são enviados ao
Render Workflow: pipeline, renderização final, prévias, revisão de legendas,
masterização, exportação Premiere, proxies de revisão, formas de onda e miniaturas da timeline. Não é necessário iniciar um worker Celery
ou Celery Beat na hospedagem principal para esses fluxos.

## Serviço Render

Crie um **Workflow** no Dashboard, usando o repositório e a branch `production`:

- Runtime: `Docker`
- Dockerfile: padrão (`Dockerfile` na raiz do repositório)
- Start command: `python render_workflow.py`
- Plano da tarefa: definido no código como `4c-8g`
- Timeout: definido no código como 6 horas

O slug da tarefa registrada será exibido no Dashboard depois do primeiro deploy.
Use-o, normalmente no formato `connect-video/process_video_work`, como o
valor de `RENDER_WORKFLOW_TASK` na hospedagem principal.

## Variáveis no Workflow Render

Copie da hospedagem principal as variáveis de banco e mídia: `DB_NAME`,
`DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, `USE_S3=TRUE`,
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_STORAGE_BUCKET_NAME`,
`AWS_S3_REGION_NAME`, `OPENAI_API_KEY` e as configurações
`EXTERNAL_MEDIA_*` usadas em produção.

Para importar vídeos e imagens da biblioteca do editor, configure também no
Workflow as mesmas chaves dos fornecedores ativos no web. Use
`PIXABAY_API_KEY`, `COVERR_API_KEY` e `PEXELS_API_KEY` conforme os fornecedores
habilitados, com os respectivos sinalizadores `*_ENABLED` quando definidos.
Após atualizar o ambiente do Workflow, use **Tentar novamente** na importação
que falhou. Consulte o [diagnóstico da biblioteca](banco_midias_externas.md#diagnóstico-de-importação).

Para o modo de streaming, configure também:

```text
EXTERNAL_MEDIA_WORKSPACE_MIN_FREE_GB=0.25
EXTERNAL_MEDIA_STREAMING_WORKSPACE_ESTIMATE_MB=512
EXTERNAL_MEDIA_REMOTE_MATERIALIZE_MAX_MB=256
EXTERNAL_MEDIA_S3_URL_EXPIRATION_SECONDS=86400
```

A expiração da URL deve ser maior que a duração máxima de uma execução. O valor
de 24 horas cobre o timeout atual de 6 horas sem criar uma URL permanente.

Para remoção de voz baseada em locutor, acrescente `HUGGINGFACE_TOKEN` e
`EXTERNAL_MEDIA_DIARIZATION_ENABLED=TRUE`. O token precisa ter permissão de
leitura e a conta do Hugging Face deve ter aceitado os termos do modelo
`pyannote/speaker-diarization-community-1`. A imagem do Workflow instala as
dependências CPU de PyTorch/Pyannote para esse recurso.

O banco deve aceitar conexões do Render. Arquivos de mídia precisam estar no
S3, pois o filesystem do Workflow é temporário e não é compartilhado com a
hospedagem principal.

A credencial do Workflow precisa de `s3:GetObject` e `s3:PutObject` para as
mídias privadas. Conceda também `s3:DeleteObject` para
`private_media/external_media/tmp/*`, pois proxies e segmentos transitórios são
apagados assim que deixam de ser necessários. Não torne o bucket público.

## Variáveis na hospedagem principal

Após um deploy de teste bem-sucedido no Render, defina:

```text
RENDER_WORKFLOW_ENABLED=TRUE
RENDER_API_KEY=<API key do Render com permissão para executar workflows>
RENDER_WORKFLOW_TASK=<slug mostrado pelo Render>
USE_S3=TRUE
```

Com `RENDER_WORKFLOW_ENABLED` ausente ou `FALSE`, o sistema preserva o Celery
atual. Se o Render estiver ativado, uma falha ao iniciar o job não executa
silenciosamente o processamento pesado na hospedagem principal.

O `CELERY_BEAT_SCHEDULE` continua no código apenas para instalações que optem
por manter Celery. No Render, cada tarefa usa `JobWorkspace` temporário e o
remove ao terminar; por isso não há um processo contínuo de limpeza para subir.

## Monitoramento de custos

A aceitação do disparo e a leitura de status são operações distintas. Na
hospedagem principal, configure uma chave com **Workflows → Read** na variável
`RENDER_WORKFLOW_READ_API_KEY` e agende
`python manage.py sync_render_processing_costs` a cada dois minutos. O comando
reutiliza o agendador da hospedagem e consulta apenas os IDs existentes no
PostgreSQL. Uma chave de disparo com leitura também funciona como alternativa
quando a variável de leitura fica vazia. Consulte a
[auditoria e recuperação do histórico](custos_processamento_auditoria.md).

## Streaming e uso do disco

Com `USE_S3=TRUE`, os originais são entregues ao FFmpeg/FFprobe por URL S3
assinada. O S3 continua privado e suporta os HTTP Range Requests usados para
probe, seek e trim. O tamanho do original deixa de fazer parte da reserva do
`DiskCapacityGuard`.

Proxies e segmentos normalizados são criados um por vez, enviados imediatamente
para uma área temporária do S3 e removidos assim que a próxima etapa termina.
Renderizações intermediárias de áudio, cortes e overlays seguem a mesma regra.
Na composição multicâmera, o master de entrada e cada passagem anterior também
são enviados temporariamente ao S3 antes de iniciar a próxima passagem.
Cada saída ainda é gravada no disco local antes do envio: o worker precisa ter
espaço livre suficiente para ao menos um arquivo renderizado completo. A
estimativa de espaço é conservadora e o tamanho real depende da codificação.
O espaço disponível também depende dos demais artefatos e processos no worker.
URLs assinadas não são persistidas e os parâmetros de assinatura são removidos
de diagnósticos do FFmpeg.

O fallback que materializa um objeto S3 é explícito e limitado por
`EXTERNAL_MEDIA_REMOTE_MATERIALIZE_MAX_MB`. Atualmente ele é usado por ativos
pequenos (LUT e música) e pelo pacote portátil do Premiere. Esse pacote inclui
as mídias originais por definição e, portanto, não é adequado para originais de
15 GB no Workflow com disco pequeno.

Há ainda um limite físico: a maior saída individual que o FFmpeg estiver
gravando precisa caber no scratch disponível. Um original de 15 GB pode ser
processado porque não é baixado, mas o job ainda falhará se o proxy ou vídeo
final gerado isoladamente ultrapassar o espaço livre do Workflow.

## Validação em produção

Antes de liberar para todos os usuários, execute no Workflow um projeto pequeno,
um médio e um longo (incluindo um original maior que 2 GB). Compare nos logs os
eventos `ffmpeg_io`, que registram `input_mode`, tamanho estimado da fonte S3,
duração da leitura remota, seeks solicitados, bytes da saída, uso observado do
workspace e duração da etapa. Confirme no Dashboard também CPU, RAM, duração e
custo de cada execução.

O aceite operacional é: todos os jobs finalizam, `input_mode=S3_STREAM`, nenhuma
URL assinada aparece nos logs e `local_temp_peak_usage` permanece bem menor que
o tamanho dos originais. O teste real depende dos objetos e credenciais de
produção e não deve ser substituído apenas pelos testes automatizados.

## Aprimoramento de vídeo com IA

A aprovação no editor pode solicitar o aprimoramento em CPU na renderização
final. O controle começa desligado. Os níveis Suave, Natural e Moderado usam
15%, 30% e 50%. Em caso de falha, o projeto interrompe a exportação e oferece
uma nova tentativa sem IA.

A imagem do Workflow instala os pesos pré-treinados do
[FSRCNN x2, Apache 2.0](https://github.com/Saafke/FSRCNN_Tensorflow/tree/6a4812c4ef1c4f5947d79beafa32a05a6eb4a94d)
com código e pesos fixados. O
[Real-ESRGAN general x4v3](https://github.com/xinntao/Real-ESRGAN/blob/master/docs/model_zoo.md)
foi avaliado pela arquitetura. O custo esperado da rede RGB mais profunda e
da saída ×4 favoreceu testar primeiro a rede ×2 de luminância com OpenCV DNN.
Essa escolha ainda depende da avaliação visual e de desempenho no Render.
O modelo recebe uma imagem de até 480 pixels no lado maior e devolve uma
correção limitada de luminância. A mistura preserva as componentes de cor
e detalhes da imagem em resolução original. A correção é espacial, o que evita
introduzir rastros por média entre quadros em movimento ou em lados opostos
de um corte. Quadros de blocos marcados como «Manter intacto» passam pelo pipe
sem inferência.

O aprimoramento recebe o vídeo já montado e o áudio preparado. Em composições
com recorte de pessoa, ele roda antes de inserir as camadas de profundidade.
Nas demais, ele roda após a composição dos B-rolls e antes de textos, logotipos
e legendas. O FFmpeg entrega um quadro por vez pelo pipe e copia os pacotes de
áudio. Com S3, o pipeline usa MP4 fragmentado, upload multipart e cópia interna
do objeto para publicar. A montagem e alguns estágios existentes ainda usam
um arquivo temporário completo por passagem. A credencial do Workflow precisa
de `s3:AbortMultipartUpload` para descartar uploads interrompidos. Use a
regra de ciclo de vida `AbortIncompleteMultipartUpload` no prefixo temporário
para cobrir encerramentos forçados do container.

Aplique a migração de métricas no deploy. O recurso fica disponível por padrão
no app Django e no Workflow e pode ser desabilitado com
`EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_ENABLED=FALSE`.
O limite padrão é de duas fases de IA simultâneas por banco PostgreSQL,
configurável no Workflow por `EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_SLOTS`.
Se as vagas continuarem ocupadas após a espera, o projeto exibe o erro e pode
ser renderizado novamente. O painel de custos do projeto mostra modelo,
intensidade, quadros, quadros por segundo, duração de inferência, duração da
etapa, CPU e pico histórico do processo Python. Use a tentativa do Workflow
para obter o tempo total, os recursos da instância e o custo de cada execução.

### Medição local inicial

Amostras sintéticas comprimidas de 5 s a 30 fps, com FFmpeg, modelo real em CPU
e destino multipart simulado. A coluna de referência mede uma codificação
equivalente, isolada do restante do projeto.

| Resolução | Codificação de referência | Suave | Natural | Moderado |
| --- | ---: | ---: | ---: | ---: |
| 720p | 0,67 s | 8,97 s | 8,90 s | 8,88 s |
| 1080p | 1,40 s | 11,31 s | 14,12 s | 16,89 s |

As seis saídas preservaram os 150 quadros, as dimensões e os pacotes AAC.
O contêiner fragmentado pode reportar até cerca de um quadro a mais na
duração agregada devido ao preenchimento AAC. O teste também verifica que
a reprodução útil do áudio e a faixa de vídeo começam nos mesmos tempos
da origem. Os picos históricos observados no processo Python ficaram entre
381 e 523 MB. Os valores locais incluem variação de carga do host.

Antes de liberar o recurso, faça o mesmo comparativo no Workflow 4c-8g com
vídeos de 5 a 10 segundos de fala, pregação, louvor, pouca luz, compressão
e movimento. Compare 0%, 15%, 30% e 50% com as mesmas configurações de
exportação em 720p e 1080p. Verifique áudio, cor, movimento, cortes, textura
de pele e legibilidade dos gráficos, além de CPU, RAM, disco e custo por
minuto de vídeo. Aumente a duração progressivamente após essa validação.
