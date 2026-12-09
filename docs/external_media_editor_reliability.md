# Confiabilidade do editor: primeira implementação

Continuação: [segunda etapa — fluidez (P1)](external_media_editor_fluency.md).

## Escopo

Implementa a etapa P0 da auditoria e o agendamento por frame de drag, resize e
scrubbing (P1). Não muda o framework, os formatos das timelines existentes nem o
processamento audiovisual do renderizador. Snapping e os demais refinamentos P2
continuam fora desta etapa.

## Fluxo de edição

- `static/external_media_editor_state.js` coordena uma requisição editorial por
  vez, debounces independentes do DOM, gestos ativos, retry e confirmação.
- A timeline local é atualizada ao concluir um movimento e ao editar propriedades.
  O movimento transitório continua no elemento capturado durante o gesto.
- Respostas são aplicadas quando não há gestos, timers ou operações pendentes.
  Enquanto isso, somente o snapshot confirmado mais recente é retido. Não há uma
  segunda cópia completa da timeline local para cada edição.
- Patches adjacentes do mesmo alvo, ainda não enviados, são agrupados. Nunca se
  modifica o payload de uma operação enviada, inclusive após erro de rede.
- Undo/redo e aprovação drenam os debounces e a fila antes de executar. Durante
  essa barreira, novas interações editoriais ficam temporariamente indisponíveis.
- O indicador no cabeçalho permite retry e exportação das pendências. Recarregar
  a versão salva exige descartar explicitamente as alterações locais. A página
  solicita confirmação de saída enquanto há trabalho pendente.

`frameLatest` limita os handlers de movimento a uma execução por frame e aplica
a última amostra antes de finalizar o gesto. A geometria da pista e o centro do
resize são fixados no início da interação.

Os inspetores de overlay/B-roll enviam somente os campos modificados. Objetos
como `position`, `transform` e `content` são mesclados no backend. A conversão de
minutos não arredonda mais os valores para múltiplos de 60 ms.

## Protocolo e persistência

O editor envia `X-Editor-Operation` (UUID) e `X-Editor-Version` em todas as mutações,
inclusive uploads. `PreviewMutationMixin` executa, em uma única transação:

1. Bloqueio do projeto com `select_for_update`.
2. Consulta do recibo da operação. Uma repetição idêntica retorna o resultado já
   confirmado, mesmo que sua versão base tenha ficado antiga.
3. Validação da versão esperada e do estado de edição do projeto.
4. Execução da view existente e gravação do recibo se a resposta for bem-sucedida.

`editorial_version` cresce ao criar revisão, navegar no histórico, reabrir ou
reprocessar. É independente da numeração editorial, que pode diminuir em um undo.
Uma operação obsoleta recebe HTTP 409 antes de modificar dados. A fila pausa e
preserva as alterações; não força automaticamente uma sobrescrita sobre outra
sessão.

`PreviewOperation` registra projeto, membro, UUID, hash da requisição e resposta.
Hashes de multipart consideram campos e conteúdo dos arquivos, não o boundary
HTTP. O recibo e a revisão são confirmados juntos. Uma resposta perdida após
commit pode ser recuperada sem duplicar revisão, corte ou elemento.

Clientes antigos sem esses headers mantêm compatibilidade com as rotas atuais;
eles não têm a garantia de comparação de versão do protocolo novo. Ambos os
caminhos recusam mutações do preview durante processamento/renderização. Os
bloqueios e patches existentes nos serviços continuam sendo utilizados.

## Ativação

Aplicar a migration `0118_editor_persistence` e publicar os arquivos estáticos
com o processo normal de deploy:

```sh
python manage.py migrate
python manage.py collectstatic --noinput
```

Nesta implementação, migrations foram aplicadas somente em PostgreSQL temporário
de teste. O banco configurado pelo projeto e o ambiente publicado não foram
modificados. O módulo novo precisa ser servido junto com o template atualizado.

## Testes reproduzíveis

```sh
node --test static/tests/external_media_editor_state.test.cjs
python manage.py test website.test_editor_persistence
```

O teste concorrente usa duas conexões reais e requer PostgreSQL. Verifica conflito
no mesmo elemento e em elementos diferentes. A suíte cobre também confirmação
sequencial, retry após commit, UUID reutilizado, rejeição sem efeitos parciais,
undo, aprovação e bloqueio durante render.

Os testes JavaScript cobrem agrupamento, ordenação, operações pendentes,
respostas antigas, gestos ativos, perda de resposta, retry, conflito, barreira de
aprovação e entrega da última posição no frame final. Executam também a função
`applyTimeline` extraída do template.

Validação realizada em 21/10/2026:

- 16 testes JavaScript aprovados.
- 11 testes Django novos aprovados em PostgreSQL isolado.
- 7 regressões direcionadas do editor aprovadas.
- Classe existente `ExternalMediaProjectTests`: 76 de 79 aprovados. As três falhas
  abaixo foram reproduzidas também no HEAD original, em checkout e banco de teste
  separados, sem estas alterações:
  - `test_finished_project_can_queue_editable_premiere_export`;
  - `test_finished_project_has_no_remaining_estimate_or_pending_eta_copy`;
  - `test_review_link_is_hashed_and_public_page_exposes_only_allowed_tracks`.
- `manage.py check` e `makemigrations --check --dry-run` sem problemas.

QA no Chrome com uma fixture descartável e respostas atrasadas entre 500 ms e
2 s confirmou: duas legendas redimensionadas consecutivamente, alterações
repetidas na mesma legenda, propriedades e movimento de overlay com salvamento
pendente, resposta perdida depois do commit, retry e undo. Os valores foram
conferidos após reload; não houve exceções JavaScript. Foram observadas oito
tentativas HTTP para sete operações confirmadas, com máximo de uma mutação em voo.

## Métricas e limites

O evento `connect:editor-save` emite `operationId`, `queueMs`, `requestMs`,
`totalMs` e `attempts`. Permite separar espera na fila de latência HTTP e contar
tentativas por operação.

Na sessão sintética acima, o maior tempo HTTP foi 2066 ms, o maior tempo total
foi 2879 ms e o p95 entre pointermove e o próximo callback de animation frame
foi 28,9 ms. Este último é uma aproximação de agendamento visual, não uma medida
da pintura ou decodificação de vídeo. A fixture não valida playback nem render
FFmpeg; não representa um benchmark de um projeto grande.

Pendências permanecem em memória enquanto a aba está aberta; exportá-las gera
JSON para recuperação manual. Não foi implementado um journal durável nem
importação automática. No caso de upload, esse JSON contém metadados do arquivo,
não seus bytes. Um conflito entre sessões exige reconciliação explícita, sem
sobrescrita automática. Recibos são mantidos pelo projeto e removidos com ele;
uma política de retenção pode ser acrescentada se o volume justificar.

## Sincronização durável e operações otimistas

### Diagnóstico

| Fluxo | Comportamento observado | Mudança |
| --- | --- | --- |
| Vídeo principal | A lâmina já movia o indicador localmente. Remoção e reordenação tinham caminhos distintos quando havia áudio original. Mover aguardava a fila antes de atualizar os takes. | Projeção dos cortes, movimentação e ajuste de uma borda no relógio editado. As coordenadas de origem continuam estáveis para as operações seguintes. |
| Legendas | Alterar texto ou arrastar já mudava o estado local. Cortar, colar e excluir dependiam do retorno. Mover uma seleção fazia um POST por legenda, com risco de sobreposição temporária e alteração parcial. | Operações estruturais imediatas, incluindo pares bilíngues. O movimento em grupo usa um POST, uma validação do conjunto e uma revisão. |
| B-rolls e textos | Arraste e parte das propriedades já tinham resposta local. Cortes, cópias e remoções dependiam da confirmação. O comando gráfico esperava a fila antes e depois do POST. | Projeções imediatas para operações estruturais de camadas simples, com ajustes de transições, tempo de origem e keyframes. O texto novo aparece como texto local enquanto o raster da revisão é gerado. |
| Áudio, narração e transições | Volume, efeitos e controle do preview já tinham tratamento local em parte dos inspetores. Cortar a trilha e editar vínculos, intervalos ou narrações existentes tinham caminhos que aguardavam a revisão. | Corte de trilha, propriedades, vínculo e desvínculo do áudio original, além de edições comuns de áudio e narração, usam projeções locais. Os controles contínuos existentes mantêm a persistência no fim do gesto ou após o debounce. |
| Enquadramento, cor, propriedades e keyframes | O editor já usava mudanças locais e debounce para os sliders e gestos, com sincronização posterior. | A fila mantém a ordem desses patches em relação aos comandos estruturais. A compactação preserva campos que representam substituições integrais, como transições. |
| Biblioteca, câmeras, agrupamento e mídia remota | Uploads, conversão de mídia, importações, alguns ajustes de câmera e o cálculo dos limites de um grupo de textos exigem dados do servidor. | Continuam a confirmar o resultado individualmente. Inserções de biblioteca e uploads comuns entram na fila depois dos debounces locais, sem esperar que ela fique vazia. |
| Histórico, aprovação e exportação | Desfazer, refazer e aprovar desativavam a edição durante toda a drenagem. Premiere podia usar a revisão aprovada anterior quando reabriam o editor e faziam mudanças. | Desfazer e refazer são imediatos para operações com projeção local disponível. A aprovação aguarda a fila com a linha do tempo disponível e usa uma barreira curta na submissão. O Premiere exige a revisão atual aprovada, verifica o diário local e revalida a revisão no processamento. |

A fila anterior já tinha UUIDs e recibos atômicos. A perda de conexão deixava o usuário dependente do retry manual. Fechar a aba descartava a fila em memória. Uma rejeição HTTP 400 removia o comando e deixava os seguintes prosseguirem, mesmo quando poderiam depender de um elemento ou relógio que o comando criaria. Respostas intermediárias traziam a timeline inteira e repetiam consultas de hidratação, serialização e gravação do JSON no recibo. O reconciliador de DOM já mantinha a identidade das pistas e clips, e a atualização do preview já usava preservação da reprodução contínua.

### Implementação e recuperação

- `static/external_media_editor_state.js` controla a ordem da fila, o UUID, a versão base e as retentativas. A tentativa automática usa até cinco esperas entre 750 ms e 12 s. Uma falha de validação ou conflito mantém a fila, apresenta a mensagem no cabeçalho e protege as operações dependentes. A fila agrupa apenas patches adjacentes ainda sem tentativa.
- `static/external_media_editor_journal.js` persiste os comandos e arquivos multipart no IndexedDB. O diário é isolado por conta e UUID do projeto, que identifica a versão quando um projeto é duplicado. As abas usam fluxos próprios e podem recuperar um fluxo sem aba ativa com Web Locks. Recibos tornam seguro repetir o UUID e a base quando a resposta se perde após o commit.
- `static/external_media_editor_timeline.js`, `static/external_media_text_graphics.js` e `templates/member/external_media/preview.html` atualizam o estado usado pela timeline e pelo preview. A reconciliação aplica a revisão mais recente depois das operações e gestos pendentes. Fragmentos temporários de legenda são endereçáveis por aliases do recibo. Os IDs de camadas e clips de áudio criados localmente também permanecem estáveis ao confirmar.
- `website/external_media/editor_persistence.py`, `website/external_media/preview.py`, `website/external_media/text_composition.py`, `website/external_media/source_audio.py`, `website/external_media/narration.py`, `website/views/external_media.py`, `website/views/narration.py` e `website/urls.py` mantêm a confirmação dentro do protocolo de revisão existente. Legendas cortadas e realocadas usam operações em lote quando aplicável. Com um sucessor já enfileirado, operações de legenda, B-roll e texto elegíveis recebem uma confirmação compacta. O último comando reconcilia com a resposta canônica.
- `templates/member/external_media/project_detail.html` e `website/external_media/tasks.py` verificam a versão para exportação e publicação do pacote. A edição continua usando a InternalTimeline persistida para a aprovação e, a partir dela, para o render.
- `website/test_editor_persistence.py`, `website/test_video_move.py`, `website/test_editor_browser.py` e os testes em `static/tests` cobrem o protocolo e a interface. Nenhuma migração nova foi necessária. A publicação usa os estáticos do deploy normal.

### Limites observados

- O conflito entre revisões mantém o rascunho e permite baixar as pendências ou voltar explicitamente à revisão salva. A resolução de conflitos entre edições independentes continua manual. O JSON contém os metadados do upload, enquanto os bytes ficam no IndexedDB.
- A recuperação após fechar a aba depende de IndexedDB e Web Locks. Sem armazenamento disponível, a sessão mantém as alterações em memória e avisa antes de sair. Os comandos entram no diário ao serem enfileirados ou quando os debounces são drenados na navegação normal. Uma interrupção do navegador antes da transação local pode perder essa janela recente.
- A inserção que depende de upload, transcrição ou processamento de mídia e o agrupamento com rasterização continuam aguardando seus resultados específicos. Ajustes de duas bordas de vídeo enviam uma operação atômica ao servidor. A duplicação direta de takes da faixa principal não existe no editor atual.
- A espera de sincronização para aprovação permite editar. Durante o POST de aprovação, há uma barreira para fixar a revisão que será renderizada. Alterações offline em outros dispositivos ficam fora do diário deste navegador.

### Medições e testes de 09/12/2026

O benchmark `test_caption_cut_latency_benchmark` executou nove cortes em Chrome
headless por versão, três para cada atraso de resposta de 500 ms, 2 s e 5 s.
A medição visual vai do clique ao primeiro frame agendado depois da alteração na
pista. O tempo da API vai da requisição local à resposta do Django antes da
latência artificial. A amostra inclui o primeiro corte com a interface fria.

| Métrica | Código original | Refatoração |
| --- | ---: | ---: |
| Visual P50 | 2.230 ms | 32 ms |
| Visual P95 / P99 | 5.181 ms / 5.181 ms | 127 ms / 127 ms |
| P95 visual sem a primeira interação | 5.181 ms | 32 ms |
| API local P50 / P95 / P99 | 139 / 287 / 287 ms | 146 / 291 / 291 ms |
| POSTs dos nove cortes isolados | 9 | 9 |
| JSON médio das respostas de cortes isolados | 3.899 bytes | 3.977 bytes |
| Alteração de nós por corte | 1 inserção, 0 remoções | 1 inserção, 0 remoções |
| Heap JavaScript no início e no fim | 13,5 → 17,8 MB | 13,7 → 19,9 MB |

O primeiro corte de 127 ms ficou acima da meta visual de 100 ms. O heap foi
amostrado sem coleta de lixo forçada e inclui alocações do navegador, da
instrumentação e da interface. Esses valores não caracterizam retenção de
memória nem custos de um projeto em produção. Os cortes isolados pedem
resposta completa. Ela ganhou os metadados de identidade de legenda usados
na recuperação de edições dependentes.

Na fixture PostgreSQL, uma resposta completa de corte usou 69 consultas e
3.982 bytes de JSON. A confirmação compacta de um corte na mesma sequência
usou 54 consultas e 91 bytes. Ao mover legendas juntas, uma requisição atende à
seleção inteira, mesmo quando o intervalo novo de uma delas ocupa a posição
anterior de outra. A rejeição de um destino inválido mantém a revisão e os
intervalos anteriores.

- A suíte Django passou em 78 testes com PostgreSQL. A seleção executada incluiu persistência idempotente, concorrência com conexões distintas, edição de legendas, realocação de takes, texto, narração e exportação de legendas.
- Os cenários direcionados passaram no Chrome desktop e mobile. Incluíram cortes consecutivos e novos ajustes durante um salvamento, corte e exclusão dependentes, undo/redo pendente, recuperação após fechar a aba, offline/online, conflito entre abas, aprovação só depois dos últimos ACKs e perda de resposta após commit. No projeto sintético com 1.000 legendas e transcrição visível, seleção e zoom preservaram os nós e o playhead. O P95 entre movimento do ponteiro e o callback de frame foi de 0,9 ms nessa execução.
- A suíte JavaScript passou em 222 de 223 testes. A falha do relógio da trilha após retomar a reprodução também ocorreu no checkout original. As verificações amplas de rolagem touch, de carregamento da biblioteca no cenário de reordenação livre e de RMS no teste FFmpeg de efeitos de áudio falharam igualmente no código original. Os testes de serviço da movimentação e os cenários mobile direcionados passaram.
- As medições usaram fixtures locais. A troca de versões em produção e o render FFmpeg/Premiere de ponta a ponta para cada operação da matriz ficaram fora da validação.

Para reproduzir a medição, execute o caso `website.test_editor_browser.EditorBrowserTests.test_caption_cut_latency_benchmark`
com as variáveis de Chrome/Playwright usadas nos testes deste documento e
`--settings=website.editor_browser_test_settings`. Para o teste de concorrência,
use um banco PostgreSQL de teste isolado.
