# Banco de Áudios no editor

Abra um projeto em edição e clique em **Adicionar música → Banco de Áudios**. Pesquise por texto ou use as categorias, teste a prévia e escolha **Adicionar à timeline**. A importação usa a posição do cursor no momento da confirmação e mostra as etapas em um overlay. O áudio fica disponível na Biblioteca.

## Configuração local

Use as variáveis do `.env.example`. `JAMENDO_CLIENT_ID` habilita o Jamendo e `FREESOUND_API_KEY` habilita o Freesound. O Openverse funciona anonimamente e usa OAuth2 de aplicação quando `OPENVERSE_CLIENT_ID` e `OPENVERSE_CLIENT_SECRET` estão preenchidos. Os seletores `JAMENDO_AUDIO_ENABLED`, `OPENVERSE_AUDIO_ENABLED` e `FREESOUND_AUDIO_ENABLED` controlam cada fornecedor.

O servidor e o worker devem receber o mesmo ambiente, a mesma base e o mesmo armazenamento. Se as chaves foram adicionadas depois da criação dos contêineres, carregue o novo ambiente ao recriá-los com as imagens atualizadas. A migration `0157_audiocatalogauthorization` cria a tabela de autorização OAuth do Freesound.

Para baixar os originais do Freesound, configure também `FREESOUND_CLIENT_ID`. A variável `FREESOUND_API_KEY` serve como segredo da aplicação. Cadastre no portal do Freesound o callback `https://freesound.org/home/app_permissions/permission_granted/` e execute, com terminal interativo:

```sh
docker compose exec web-project python manage.py authorize_freesound
```

Abra o link que o comando mostrar, autorize com a conta da equipe e cole o código no mesmo terminal. O fluxo usa PKCE e grava os tokens criptografados na base para renovação automática. Use o mesmo `AUDIO_CATALOG_TOKEN_KEY` no servidor e no worker. Se a variável estiver vazia, ambos usam o `SECRET_KEY` do Django. Se a chave mudar ou o acesso for revogado, execute a autorização novamente.

## Importação e disponibilidade

O catálogo usa as APIs oficiais e a fila de importação do banco de mídias. O worker valida a entrega HTTPS, duração e formato, preserva o formato quando compatível, grava na biblioteca de músicas e insere o clipe na revisão da InternalTimeline. O limite por arquivo é 100 MiB e uma hora. A waveform segue o caminho das faixas da biblioteca.

O Jamendo deve sinalizar permissão de download. O Freesound entrega o original somente com OAuth. O Openverse indexa arquivos de terceiros; este catálogo resolve originais de Jamendo e Freesound pelos respectivos provedores e baixa diretamente da Wikimedia quando reconhecida. As demais origens ficam disponíveis para consulta e prévia quando informada pelo provedor. Faixas com licença sem permissão para derivados ficam disponíveis para consulta e prévia. A autorização de sincronização e as condições específicas da faixa devem ser conferidas antes do uso.

O ambiente local usa o media-worker existente. Com Render Workflows habilitado, a mesma operação `stock-import` processa o áudio com o backend S3 já configurado. Custos seguem os planos e limites dos provedores, os minutos do workflow e o armazenamento e tráfego do S3.
