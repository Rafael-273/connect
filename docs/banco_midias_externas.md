# Banco de mídias externas no editor

Abra **Mídia**, selecione **Vídeo principal** ou **Nova camada visual** e escolha **Pesquisar mídias**. O mesmo seletor oferece upload e biblioteca interna. Vídeos principais entram ao final da faixa. Camadas entram no ponto do cursor registrado ao solicitar a importação. Uma imagem usada como mídia principal mantém o original no armazenamento e usa uma versão de cinco segundos na faixa de vídeo.

## Configuração

1. Aplique as migrações do Django, incluindo `website.0155_stock_media`.
2. Configure as chaves no backend web e no worker que executa as importações.
3. Em produção, use o S3 compartilhado da aplicação. Para execução remota, habilite o Render Workflows já configurado para o editor e publique o mesmo código no web e no worker. Em execução local, a tarefa usa a fila Celery existente.
4. Use Redis compartilhado entre os processos web para o cache e os cursores de pesquisa. Defina `STOCK_MEDIA_CACHE_URL` ou use o `REDIS_URL` existente. Se o Redis recusar a conexão ou exceder o tempo limite, a pesquisa usa temporariamente o cache em memória. Durante a falha, um cursor criado em um processo pode exigir uma nova pesquisa se a próxima página cair em outro processo.
5. Revise **Termos bloqueados na busca de mídia** na administração Django em `/admin/website/stockblockedterm/`. Alterações afetam a próxima leitura da pesquisa, inclusive de páginas no cache. SafeSearch e a filtragem textual reduzem a exposição a conteúdo inadequado e não garantem sua ausência.

| Variável | Uso |
| --- | --- |
| `PIXABAY_API_KEY`, `PIXABAY_ENABLED` | Chave do Pixabay e controle de ativação. |
| `COVERR_API_KEY`, `COVERR_ENABLED` | Chave da aplicação no Coverr e controle de ativação. |
| `PEXELS_API_KEY`, `PEXELS_ENABLED` | Chave e ativação opcional do Pexels. |
| `STOCK_MEDIA_CACHE_URL` | Redis de pesquisa. Usa `REDIS_URL` quando omitida. |
| `USE_S3`, `RENDER_WORKFLOW_ENABLED` | Configuração de infraestrutura do editor. |

Os sinalizadores aceitam `true` ou `false` e começam ativos. Um fornecedor só é consultado quando há chave e o sinalizador está ativo. Quando o fornecedor rejeita a chave, ele é retirado das opções e a rejeição é armazenada por 15 minutos. Trocar a chave invalida essa identificação do cache. Use o portal de cada fornecedor para criar e habilitar a aplicação.

## Diagnóstico de importação

O web pesquisa e reproduz a prévia com suas próprias credenciais. Depois que o
pedido entra na fila, o worker consulta o fornecedor novamente para obter a
versão de download e validar o item. Uma busca bem-sucedida confirma a
configuração do web. Confira o log da execução remota ou do worker Celery para
identificar o que aconteceu na importação.

- `stock_import_provider_error` com `reason=provider_not_configured` indica que
  o fornecedor não está configurado ou habilitado no worker. Copie a chave do
  fornecedor ativo para o ambiente do worker e verifique o sinalizador
  `*_ENABLED`.
- `reason=provider_credentials_rejected` indica rejeição pela API ou uma
  rejeição recente ainda em cache. Confirme a chave no ambiente do worker.
- `stock_media_cache_unavailable using_local_cache` indica que o processo usou
  o cache em memória. O worker pode consultar a API sem o Redis compartilhado,
  desde que tenha a chave do fornecedor.

Para listar os fornecedores ativos sem exibir as chaves, execute no ambiente
que deseja verificar:

```sh
python manage.py shell -c "from website.external_media.stock.providers import configured; print(', '.join(configured()) or 'Nenhum fornecedor ativo')"
```

Depois de corrigir o ambiente e carregar a nova configuração no worker, use
**Tentar novamente** na própria importação.

## APIs e licenças

- **Pixabay.** Vídeos e imagens, com `safesearch=true` e cache de páginas de pesquisa de 24 horas. Licença e atribuição seguem a origem do item. Os limites são informados nos cabeçalhos da API. [Documentação da API](https://pixabay.com/api/docs/) · [Licença](https://pixabay.com/service/license-summary/)
- **Coverr.** Vídeos pelo endpoint oficial e resultados gratuitos. A prévia usa uma consulta de detalhes quando solicitada. A interface exibe atribuição, e a importação registra a seleção no endpoint de downloads indicado na licença. O portal informa 50 chamadas por hora no plano gratuito. [Documentação da API](https://api.coverr.co/docs/videos/) · [Portal de desenvolvedores](https://coverr.co/developers/) · [Licença](https://coverr.co/license)
- **Pexels.** Imagens e vídeos quando ativado. A API documenta limites padrão de 200 chamadas por hora e 20 mil ao mês. A interface aponta para o fornecedor e para a página do conteúdo. [Documentação da API](https://www.pexels.com/api/documentation/) · [Licença](https://www.pexels.com/license/)

Orientação, duração e resolução usam os metadados que cada fornecedor retorna. Alguns filtros são aplicados após a resposta e podem produzir listas curtas. Cada carregamento mostra até 15 resultados únicos, intercalados. Conteúdo sem metadados confiáveis ou sem versão importável pode ficar indisponível. Arquivos de vídeo têm limite de 200 MiB, e imagens têm limite de 24 MiB. A escolha do vídeo prioriza versões de até Full HD quando disponíveis. A resolução exibida na busca descreve o conteúdo do catálogo.

## Arquitetura e custos

- `website/external_media/stock/providers.py` adapta as APIs oficiais. `search.py` centraliza filtros, moderação, cache e paginação. A integração pode ser chamada por outros fluxos autorizados sem passar pelo navegador.
- `website/external_media/stock/imports.py` valida e transfere o conteúdo, reutiliza o objeto privado por fornecedor, tipo e identificador e chama os mesmos serviços de proxy e inserção usados no editor. `StockImport` acompanha a execução. `StockMedia` guarda a origem, dimensões, autor e licença. A timeline usa os arquivos internos.
- O download usa HTTPS e uma lista de domínios oficiais por fornecedor. O trabalhador valida o DNS e o destino de cada redirecionamento, confere os bytes e inspeciona o formato antes de anexar a mídia.
- O custo incremental pode incluir armazenamento e requisições S3, transferência de dados, memória do cache, tempo de processamento de proxy e execução no Render. Importar a mesma origem reutiliza o arquivo e o proxy compatível. Planos de fornecedores têm limites próprios. Uma atualização de plano depende da carga real medida.
- A validação em ambiente publicado requer as chaves dos fornecedores, acesso ao S3, Redis e um worker com a migração aplicada. Como toda mídia interna, cada item usa os controles existentes da faixa escolhida. B-rolls têm controles de keyframes, opacidade e volume na mesma interface, inclusive os que foram adicionados manualmente. O áudio de uma camada de vídeo começa mudo e só entra na mixagem se o volume for ajustado.

## Arquivos desta entrega

| Área | Criados | Alterados |
| --- | --- | --- |
| Integração e administração | `website/external_media/stock/`, `website/views/stock_media.py`, `website/migrations/0155_stock_media.py` | `website/models/external_media.py`, `website/admin.py`, `website/urls.py`, `website/views/external_media.py` |
| Editor | `static/external_media_stock.js`, `static/external_media_stock.css`, `templates/member/external_media/stock_picker.html`, `website/external_media/broll_keyframes.py` | `static/external_media_editor_media.js`, `templates/member/external_media/preview.html`, `website/external_media/preview.py` |
| Worker e renderização | — | `render_workflow.py`, `website/external_media/render_workflow.py`, `website/external_media/tasks.py`, `website/external_media/broll.py`, `website/external_media/services.py`, `website/external_media/transitions.py`, `website/processing_costs/instrumentation.py`, `website/processing_costs/operations.py`, `website/processing_costs/registry.py` |
| Configuração e verificação | `docs/banco_midias_externas.md`, `website/test_stock_media.py`, `static/tests/editor_stock_media.browser.cjs` | `.env.example`, `connect/settings.py`, `website/test_editor_browser.py` |
