# Enquadramento automático no proxy de origem

A reprodução usa agora o proxy individual quando o plano de reenquadramento contém geometria de análise, dimensões de crop e keyframes válidos e compatíveis com a proporção de saída. A seleção do plano usa o relógio master para decisões delimitadas por trecho; a interpolação dos keyframes usa o relógio da fonte (`source_in_ms` mais o deslocamento na timeline). A posição e escala no navegador são calculadas sobre a geometria do plano, enquanto o player continua buscando a fonte com seus próprios timestamps.

O caminho conserva o fallback existente para planos antigos incompletos e emite um aviso uma vez por fonte no console do navegador, indicando o motivo. A preparação do projeto ainda pode criar o master de revisão e outros recursos como LUT de template não foram substituídos por uma implementação equivalente no navegador. Não é possível afirmar que a reprodução esteja inteiramente independente desse master nem que todos os efeitos tenham paridade com FFmpeg. Os cálculos CSS são aproximações, particularmente se a proporção do crop divergir da proporção final; planos incompatíveis não usam a nova rota.

## Verificações locais

`editor_auto_framing.browser.cjs` comparou uma imagem sintética assimétrica, usando a geometria do plano no Chrome, com a mesma fonte recortada e escalada por FFmpeg 9.0: erro médio de 0,009 por canal RGB para um crop e 0,070 para crop com zoom. Este é um teste estático com imagem, não um teste de todos os frames de um vídeo nem de LUT, áudio, fontes ou todos os formatos de transição.

No teste sintético de continuidade do Chrome, 61 callbacks ocorreram em 2.349,9 ms (25,53 callbacks/s); os contadores observados nos dois decodificadores ao fim indicaram zero frames descartados. Os excessos de intervalo entre callbacks nas três trocas foram 50, 133 e 117 ms. Isso não mede atraso físico de pixels, nem representa um benchmark antes/depois no mesmo projeto. A fixture de 100 B-rolls manteve pico de três vídeos com fonte atribuída e zero ao sair dos intervalos; não mede memória em bytes.

Duas baterias de 100 cortes/divisões passaram sem invocar o SDK Render ou enfileirar a tarefa Celery de proxy contínuo e sem solicitar geração do proxy de origem. As fronteiras de despacho foram substituídas por mocks; não foi executado workload pago.

Permanecem sem medição comparável: latência inicial e de seek, memória de sessão longa, sincronização física audiovisual, Safari iOS e Android físicos, rede S3, além de paridade com a renderização final em projetos com todas as camadas. Não há evidência suficiente para garantir ausência de travamentos ou equivalência visual geral.

O teste integrado anteriormente falhava porque a fixture não criava proxy READY e selecionava como visível um vídeo de câmera oculto. Após corrigir a fixture, o teste passou no Chrome para zoom, posição, persistência, recarga e desfazer/refazer com mídia sintética. Houve uma mensagem de savepoint SQLite no log durante a execução, apesar do teste terminar com OK; repetir em PostgreSQL para excluir efeitos de concorrência da fixture.

O benchmark sintético `docs/performance_audit/framing_source_switch_benchmark.cjs` compara a implementação HEAD com a atual em 100 trechos alternando decisões automáticas e manuais de uma fonte: antes foram selecionados 50 trechos do master e 99 mudanças de URL; depois, zero trechos do master e zero mudanças. É contagem lógica de seleção, sem medir decodificação, tempo de transição, rede ou experiência percebida.
