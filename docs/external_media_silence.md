# Corte de silêncio no Estúdio Filadélfia

Antes, o Estúdio extraía áudio PCM com FFmpeg e media a energia RMS em janelas de 30 ms. O limiar adaptativo de −48 a −30 dBFS servia como aproximação da atividade vocal. O início dependia de uma opção legada do template e o final começava pelo último timestamp da transcrição, com uma margem de cerca de 350 ms. Fonemas mais suaves podiam passar abaixo do limiar. Música, aplausos e ruído também podiam elevar a energia sem representar fala.

O corte de silêncio agora combina a transcrição, o VAD WebRTC e medidas independentes de energia RMS e pico. A análise em PCM estéreo considera os canais separadamente. Nas extremidades, a primeira e a última palavra precisam de confirmação acústica próxima. Quando a transcrição e o áudio divergem, o cálculo considera o início mais cedo e o término mais tarde. O intervalo proposto só pode ser removido se for verificado como quieto. Fala baixa, respirações, reverberação e sons relevantes podem bloquear um corte. Sem fala corroborada ou sem análise acústica válida, o áudio é preservado.

## Configuração no template

Ative **Corte de silêncio** em **Recursos de edição inteligente**. As opções de aparar o início, aparar o final e encurtar as pausas internas são independentes. Cada extremidade preserva 750 ms por padrão e aceita margens entre 500 e 1.000 ms. O Estúdio mantém o áudio disponível quando a fala está mais perto da extremidade do que a margem configurada. Os perfis de ritmo controlam as pausas internas. Finais de frase recebem tempo adicional, e pausas com reticências são preservadas.

## Pipeline e sincronização

A análise usa o áudio da montagem antes da inclusão da trilha configurada no template. O plano guarda os intervalos no relógio da montagem e alimenta as decisões que o Editor, a prévia e a renderização final compartilham. Os tempos das legendas e das faixas já posicionadas no relógio editado passam por esse mapeamento uma vez. Blocos marcados para serem mantidos intactos são protegidos. O reprocessamento parte das mídias carregadas e recalcula os cortes para a nova montagem.

## Implantação

Reconstrua as imagens que executam o processamento de vídeo para instalar `webrtcvad-wheels`, listado nas dependências do Connect. O detector é local e usa o áudio já extraído pelo FFmpeg. [Interface WebRTC VAD](https://pypi.org/project/webrtcvad-wheels/2.0.14/)
