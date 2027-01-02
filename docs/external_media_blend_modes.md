# Modos de mesclagem no Estúdio Filadélfia

## Fluxo existente

O template guarda as mídias padrão de cada bloco em `TemplateBrollAsset`. A importação cria um `ProjectBrollAsset` e copia suas configurações para o projeto. O posicionamento manual ou semântico gera eventos na revisão da timeline, com intervalo, trilha, transformação e transições. O vídeo-base, os B-rolls, os gráficos e as legendas já têm ordem definida nos respectivos estágios de composição. Gráficos de texto já oferecem opacidade na posição e em keyframes.

O editor compunha as fontes com elementos HTML e CSS. Na exportação, `BrollRenderService` e `OverlayRenderService` preparavam as camadas com FFmpeg e usavam sobreposição normal. Os dois serviços continuam determinando enquadramento, duração e ordem. A renderização aplica os ajustes de mesclagem à imagem, e a mixagem de áudio permanece no fluxo existente.

## Configuração

Selecione um elemento na timeline e abra suas propriedades para escolher o modo e ajustar a opacidade. O editor aplica o ajuste durante a interação e salva na revisão do projeto. Textos individuais usam o controle de opacidade de texto existente. Um grupo de gráficos aplica o modo à composição do grupo, e seus membros continuam com seus próprios controles de texto e opacidade.

Nos B-rolls padrão de um bloco do template, configure as duas propriedades ao lado da mídia e da descrição. Por exemplo, use Tela a 80% para um vídeo de fogos com fundo preto e informe na descrição em que momentos ele deve aparecer. As View Rows geradas a partir dessa mídia herdam as propriedades da cópia no projeto. Revisões e templates anteriores usam Normal e 100% na ausência de configuração.

## Composição

O preview usa `mix-blend-mode` no palco isolado, com as camadas visuais expostas ao mesmo contexto de composição. Isso permite que o navegador use seu compositor com as imagens, vídeos e transições já existentes. Canvas 2D e WebGL exigiriam redesenhar esses elementos a cada quadro e gerir decodificação, sincronização e texturas separadamente. A aceleração da prévia depende do navegador e do dispositivo.

O FFmpeg posiciona a camada transformada antes de mesclá-la com o resultado acumulado. O alfa do arquivo, das máscaras, das transições e da opacidade limita a contribuição por pixel. A operação usa RGB e trata Adicionar como soma saturada da cor já multiplicada pelo alfa. Luz suave, Superexposição e Subexposição usam tabelas de consulta de 8 bits para evitar avaliar expressões por pixel. O modo Normal mantém o caminho direto por `overlay`. Os B-rolls com outros modos usam a renderização em trechos, com os intervalos ativos de cada fonte. O contrato persistido contém apenas um identificador de modo e uma opacidade de 0 a 1, permitindo a implementação por outros renderizadores.

O worker usa WebM com VP9 e alfa para o proxy de B-rolls transparentes. Proxies MP4 existentes de fontes transparentes precisam ser gerados novamente para recuperar o alfa na prévia. A reprodução do proxy depende do suporte do navegador a VP9 com alfa. O render final usa o arquivo original. Conversões do formato de entrega e diferenças de decodificação podem alterar pixels nas bordas e em gradientes.

## Validação

```sh
python manage.py test website.test_blend_modes website.test_template_brolls website.test_text_graphics
FILADELFIA_PLAYWRIGHT_MODULE=/caminho/para/playwright-core \
FILADELFIA_CHROME_PATH=/caminho/para/chrome \
node static/tests/editor_blend_modes.browser.cjs
```

O teste em Chromium compara pixels com o FFmpeg nos 12 modos em uma composição com duas camadas, deslocamento, transparência e opacidades diferentes. Os testes Python verificam os valores esperados dos pixels, a aplicação de Tela sobre vídeo com canal alfa, o empilhamento com Adicionar e a herança no template.

Na medição local do grafo FFmpeg, 90 quadros sintéticos de 1280 × 720 a 30 fps, com duas camadas de 640 × 360 e quatro threads de filtro, levaram 0,11 s com duas camadas em Normal e 0,86 s com Tela e Luz suave. Os valores são medianas de três execuções, com saída descartada e sem codificação final. A versão com a fórmula de Luz suave avaliada por pixel levou 5,53 s no mesmo cenário. A medição cobre o custo de composição isolado. A fluidez com projetos reais e outros navegadores ainda precisa de medição.

A implantação requer a migração `0169_templatebrollasset_blend`, a coleta de arquivos estáticos e o código atualizado nos workers de mídia.
