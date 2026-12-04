# Recorte Inteligente

A primeira versão em `connect/` está protegida por `PERSON_SEGMENTATION_ENABLED`, com valor padrão `true`. Ela cobre intervalos dentro de um clipe de vídeo enviado ao projeto. Textos, imagens, logos e B-roll usam o mesmo controle de profundidade e as mesmas máscaras.

## Integração

| Área | Implementação |
|---|---|
| Timeline | Coordenadas da fonte, intervalos semiabertos e referências persistentes na revisão. Trims e reordenação mudam a interseção exibida. A geração e o retorno do worker são independentes do histórico editorial. |
| Interface | Propriedades do vídeo com intervalo, duração, consulta de cobertura, confirmação explícita, progresso, inspeção da máscara em tons de cinza, ativação e desativação. Elementos gráficos e B-roll recebem o controle de profundidade. |
| Assets | `MediaSegmentationAsset` contém receita, intervalo, geometria, formato, qualidade, tamanho e referência ao processamento. `MediaSegmentationReservation` representa o trabalho autorizado e aponta para `ProcessingRun`. `MediaSegmentationRequest` mantém a cobertura composta e o vínculo entre projeto e máscaras. A migração é `0145_person_segmentation`. |
| Identidade e autorização | O cache inclui identidade e versão do objeto, proprietário do projeto e receita. Projetos do mesmo proprietário podem compartilhar uma máscara quando apontam para a mesma mídia. O acesso ao arquivo exige autorização de Mídia Externa e um vínculo registrado entre a máscara e o projeto solicitado. |
| Cobertura | Máscaras prontas e trabalhos em curso preenchem primeiro o intervalo. Um pedido com lacunas reserva apenas os trechos restantes. Cada pedido admite até 12 partes. A exportação limita a composição a 48 trechos. |
| Concorrência | PostgreSQL serializa admissão e orçamento por meio de bloqueio transacional e restringe intervalos idênticos ativos. A intenção do dispatcher nasce na mesma transação da reserva. O Celery existente acorda o dispatcher, e o agendamento periódico recupera intenções pendentes. |
| Execução | `process_person_segmentation` roda no plano existente de 4 vCPUs e 8 GB, com timeout de 300 s, duas threads de decodificação e inferência, resolução máxima de 720 px no maior lado, e zero retries automáticos de inferência. Um token de execução impede que outro executor publique o resultado. A publicação valida formato, quadros, duração e geometria. |
| Leitura de mídia | Um proxy compartilhado já existente pode ser usado se identidade, resolução, geometria, duração e grade de origem de 30 fps forem compatíveis. A alternativa é ler o original por HTTP Range com versão S3 e condição `If-Match`. O FFmpeg pode decodificar desde o keyframe anterior ao seek. O modelo recebe somente os quadros da seleção na grade de amostragem. |
| Preview | O WebGL combina o vídeo de preview e a máscara em uma única camada de pessoa. Há um decodificador da máscara em uso e, perto de uma transição, um decodificador de preparação. A rota protegida com Range mantém os recursos em mesma origem. O relógio e as transformações existentes continuam a comandar o vídeo e os elementos. |
| Exportação | O FFmpeg monta o vídeo com os originais, renderiza os elementos de trás, restaura a pessoa com `alphamerge` e compõe os elementos da frente. O áudio dessa etapa é copiado. O pipeline valida a presença das máscaras e a identidade da mídia. A exportação reutiliza a máscara e pode adicionar passes por grupo de camadas. |

A máscara é MP4/H.264 monocromática sem áudio, com luma em faixa limitada BT.709 e timebase de 90 kHz. Valores intermediários representam opacidade parcial. O FFmpeg normaliza a faixa de luma para alpha na exportação. O pipeline usa amostragem de 30 fps, mantém a orientação da fonte e usa até um quadro de preenchimento no fim para estabilizar a saída. Em quadros horizontais, o modelo também analisa duas regiões sobrepostas, combinadas ao resultado integral. O refinamento espacial usa um filtro guiado pela luminância, com níveis intermediários preservados. A mistura temporal se limita a pixels estáveis e é reiniciada a cada segmento e em mudanças bruscas de luminância.

O modelo é o MediaPipe Selfie Segmenter quadrado v1, com pesos FP16, entrada de 256 × 256 e saída de confiança por pixel. Ele foi preferido pela latência menor e por usar a mesma entrada para material horizontal e vertical. A mesma máscara pode incluir várias pessoas proeminentes. A imagem do worker incorpora o modelo com SHA-256 fixado e usa o interpretador LiteRT 1.4.0. Na imagem testada, NumPy 2.2.6 e OpenCV 4.10.0.84 vêm das dependências já usadas pelo worker. O modelo é Apache 2.0. [Documentação oficial do Image Segmenter](https://developers.google.com/edge/mediapipe/solutions/vision/image_segmenter) · [Ficha do modelo](https://storage.googleapis.com/mediapipe-assets/Model%20Card%20MediaPipe%20Selfie%20Segmentation.pdf)

## Teste local com Docker Compose

O Compose habilita `PERSON_SEGMENTATION_LOCAL_ENABLED` no web, no worker principal e no agendador. Com armazenamento local e Render desativado, a confirmação explícita cria uma reserva no PostgreSQL e encaminha o intervalo ao worker Celery existente. O worker usa o mesmo modelo e grava a máscara no volume de mídia compartilhado. O agendador recupera solicitações locais ainda na fila e a reserva impede que mensagens repetidas executem a mesma inferência duas vezes. Limites de duração e concorrência continuam ativos.

O estágio `local-segmentation-worker` instala o modelo e o LiteRT no worker usado pelo Compose. A imagem padrão do Render continua usando seu estágio próprio e o processamento de produção permanece no dispatcher Render. A habilitação local exige armazenamento local, Render desativado e a variável de opt-in. Uma mudança editorial ou abertura do editor não gera processamento.

## Custos, recuperação e retenção

- Limites iniciais de 15 s por pedido, um trabalho simultâneo por projeto e por solicitante, e dois globais. O padrão diário reserva 60 s por solicitante e 180 s globais. O padrão mensal reserva 1.800 s globais. As variáveis estão em `.env.example`.
- Com tarifa fixa cadastrada, a autorização reserva o custo da janela máxima de execução. O teto mensal inicial é US$ 10 estimados. Sem tarifa aplicável, o valor fica indisponível e vigora um teto mensal adicional de 60 s de trabalho sem preço conhecido. Intervalos reaproveitados acrescentam zero trabalho à reserva.
- O painel **Custos e processamento** agrega solicitações, reservas de duração, quadros, armazenamento, reaproveitamento, tempo médio, custos estimados e confirmados, falhas e bloqueios. A execução segue o registro e a reconciliação existentes. O custo estimado de admissão e o valor confirmado pelo provedor são métricas distintas.
- Perdas de resposta do Render usam a chave persistente do dispatcher. Uma lacuna com resultado incerto depois da janela segura aguarda reconciliação. Cancelar na interface cancela a solicitação local e preserva os recursos compartilháveis. Uma máscara pronta só muda a timeline após aplicação explícita.
- `python manage.py audit_person_masks --grace-days 30` faz o inventário dry-run e considera todas as revisões persistidas. `--storage` inclui objetos órfãos e uploads multipart incompletos no S3. O comando apenas relata.

## Resultados locais

Contêiner Linux ARM64 limitado a 4 vCPUs e 8 GB, FFmpeg 5.1.9. Os trechos foram derivados de imagens de demonstração do MediaPipe. O horizontal usa pose estática de corpo inteiro. O vertical usa retrato com zoom e variação sintética de luminosidade. Os tempos abaixo correspondem à receita anterior de 480 px e incluem leitura, inicialização, transformação, inferência, codificação e validação local, sem latência de fila ou S3. A receita anterior de 720 px processou um trecho real de 5 s em 2,60 s. A receita com regiões sobrepostas processou o mesmo trecho em 4,86 s e dez segundos em 7,60 s no worker local, com pico de RSS do processo Python de aproximadamente 172 MiB no teste de 5 s.

| Trecho | Máscara | Quadros | Tempo total | CPU somada | Tamanho |
|---|---:|---:|---:|---:|---:|
| Horizontal, 5 s | 480 × 270 | 150 | 1,338 s | 1,536 s | 26.232 B |
| Horizontal, 10 s | 480 × 270 | 300 | 2,035 s | 2,563 s | 52.700 B |
| Vertical, 5 s | 270 × 480 | 150 | 1,262 s | 1,665 s | 144.330 B |
| Vertical, 10 s | 270 × 480 | 300 | 2,080 s | 3,019 s | 269.917 B |

A inicialização local do modelo ficou entre 25 e 54 ms. O RSS máximo reportado para o processo Python ficou entre aproximadamente 155 e 156 MiB. O valor do processo e dos subprocessos foi consultado separadamente. A comparação de 40 inferências aquecidas mediu em média 2,43 ms para Selfie Segmenter e 64,42 ms para Selfie Multiclass, usando uma entrada sintética idêntica apenas para comparação de CPU. Os resultados descrevem o ambiente local.

Os quadros inspecionados conservaram tronco e contornos principais. Pontas de dedos e regiões perto do rosto ou do cabelo ficaram mais suaves. A qualidade em movimento de palco, múltiplas pessoas e fundos dinâmicos continua pendente. [Imagem horizontal de demonstração](https://storage.googleapis.com/mediapipe-assets/pose.jpg) · [Imagem vertical de demonstração](https://storage.googleapis.com/mediapipe-assets/portrait.jpg)

O teste de Chromium verificou por pixel o elemento posterior, a pessoa restaurada e o elemento frontal após um seek. O teste FFmpeg verificou por pixel o alpha e os limites do intervalo na saída. Em uma comparação sintética de 3 s, o Chromium reportou 83 quadros no cenário base e 90 com o compositor, com zero descartes em ambos. A fixture pequena e a diferença de inicialização limitam essa comparação. A suíte Node existente passou em 206 testes. A rodada integrada do Django com PostgreSQL passou em 77 testes. A rodada final específica de Recorte Inteligente passou em 17 testes, incluindo o inventário dry-run. A cobertura automatizada verifica cliques repetidos, concorrência, sobreposição, redução, ampliação, limites acumulados, expiração, autorização, isolamento de falhas, persistência, desfazer e ausência de disparos em 100 edições.

Uma fixture adicional com VFR, SAR 4:3 e rotação de 90° produziu 150 quadros em 5 s, com máscara de 480 × 360. Esse teste cobre a amostragem e a geometria da máscara. A comparação do enquadramento no preview e na exportação para esse material continua na homologação.

## Arquivos

| Área | Arquivos |
|---|---|
| Dados e retenção | `website/models/media_segmentation.py`, `website/models/__init__.py`, `website/migrations/0145_person_segmentation.py`, `website/management/commands/audit_person_masks.py` |
| Admissão, execução e custos | `website/external_media/segmentation.py`, `website/external_media/segmentation_worker.py`, `website/external_media/tasks.py`, `website/processing_costs/operations.py`, `render_workflow.py`, `Dockerfile`, `connect/settings.py`, `.env.example` |
| Editor e composição | `website/external_media/preview.py`, `website/external_media/person_composition.py`, `website/external_media/services.py`, `website/views/media_segmentation.py`, `website/views/external_media.py`, `website/urls.py`, `templates/member/external_media/preview.html`, `static/external_media_person_cutout*.{js,css}` |
| Painel e validação | `website/views/admin_panel/processing_costs.py`, `templates/admin_panel/external_media/processing_costs.html`, `website/test_person_segmentation.py`, `static/tests/person_cutout.browser.cjs` |

## Homologação e implantação

- [ ] Validar no ambiente de staging uma execução autorizada no Render com S3 versionado e leitura Range, além da recuperação de uma resposta de disparo perdida.
- [ ] Conferir coleta de estáticos, migração, configuração da tarifa, reserva, reconciliação e atualização do painel antes de ativar a flag para usuários.
- [ ] Comparar o preview com a exportação em vídeos reais de palco. Incluir retrato, VFR, rotação, SAR, enquadramento animado, mídias com velocidade alterada, B-roll animado e fronteiras entre máscaras reaproveitadas. A versão aplica remapeamento temporal e geométrico nas interseções, com verificações locais pontuais.
- [ ] Medir Chrome e Safari desktop/mobile com projetos representativos, medindo FPS, descarte, memória, scrubbing, transições de fonte, leitura Range e tempo de seek. As rotas de mesma origem podem aumentar tráfego no servidor da aplicação. Medir essa carga antes de liberar.
- [ ] Integrar profundidade de legendas nativas na renderização por idioma. Nesta versão elas continuam na frente porque são renderizadas por idioma após a composição do vídeo. A troca para uma câmera secundária suspende a aplicação da máscara da câmera principal.
- [ ] Revisar seleção de pessoa, cancelamento remoto e indicadores de continuidade entre segmentos antes de anunciar esses recursos. A primeira versão usa máscara conjunta e cancelamento lógico. Contabilizar somente custos confirmados pelo provedor como confirmados.
- [ ] Validar limites de scratch e memória do render de títulos e B-roll a 4K com grupos frontal e posterior. O benchmark local mediu o worker de máscara e a composição de uma fixture pequena.
