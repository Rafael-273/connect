# Proxies compartilhados de origem

`SharedSourceProxyService` identifica a origem e a receita e resolve um registro único `SharedSourceProxy`. A fonte local usa SHA-256 e nome do objeto; no S3 a identidade usa bucket, chave, ETag, tamanho e VersionId quando fornecido. A receita inclui versão explícita, dimensões máximas, FPS, CRF, bitrate, preset e GOP. Origem e receita diferentes não compartilham proxy. O serviço verifica a existência do objeto e, se necessário, gera e valida um novo arquivo. A identidade da origem é novamente verificada antes de publicar.

O upload de bloco e o de B-roll usam esse serviço; a preparação do editor consulta o mesmo registro e associa o mesmo arquivo aos objetos `ProjectBlockMedia` e `ProjectSourceProxy`. Proxies antigos não recebem uma migração em massa: quando a preparação da fonte for solicitada, o serviço produz ou reutiliza uma versão compatível. Alterações da timeline não fazem parte da chave. A renderização final continua consultando as referências do manifesto de origem.

O arquivo é escrito sob `external_media/shared-proxies/`, fora dos diretórios de projetos. A exclusão de projeto e a exclusão normal de B-roll não removem esse arquivo. O endpoint de reprodução continua verificando o acesso ao projeto que o referencia; a chave do objeto não é uma autorização. Não há aqui coletor de lixo ou política automática de expiração dos proxies compartilhados: eles podem acumular arquivos, inclusive órfãos após falha entre upload e commit. Definir retenção e coleta por referências antes de implantar em escala, sem apagar derivados ainda referenciados.

## Concorrência e limitações

O serviço usa atualizações condicionais de curta duração para reservar cada chave, com token aleatório, expiração e heartbeat. O processamento e o upload acontecem fora da transação; a publicação exige o token vigente e uma reserva não expirada. Uma publicação obsoleta é rejeitada e o arquivo do executor é removido quando possível. Uma falha de heartbeat impede publicação, mas não interrompe imediatamente o processo FFmpeg em andamento; após expiração é possível ocorrer trabalho duplicado sem dupla publicação.

Com versionamento S3, a URL de leitura inclui `VersionId`. Para objetos sem versão imutável, o serviço usa `GetObject` com `IfMatch`, copia uma única resposta para o workspace e confirma os metadados novamente antes de publicar. A cópia local está sujeita ao limite `EXTERNAL_MEDIA_SHARED_PROXY_SNAPSHOT_MAX_MB` (por padrão, `EXTERNAL_MEDIA_MAX_UPLOAD_MB`) e à capacidade de disco; fontes maiores falham em vez de usar leitura insegura. ETag é tratado como identificador condicional, não como MD5. Essa estratégia depende da semântica de consistência e das permissões do armazenamento compatível com S3 e ainda precisa ser validada no bucket real.

Ainda não há política periódica de remoção segura: as referências aos arquivos são campos de texto sem chave estrangeira e a resolução e a criação da referência do projeto são operações distintas. Excluir por ausência momentânea de referências pode competir com um consumidor que acabou de obter o proxy. Até existir uma reserva de uso ou referência transacional, não habilite exclusão automática; arquivos órfãos continuam acumulando. A ausência do arquivo de um registro READY é detectada e pode ser reconstruída sob demanda.

## Formato

A geometria de pixels quadrados usa o SAR da faixa de entrada antes de aplicar a rotação, preservando a proporção exibida. A normalização conserva H.264/AAC, yuv420p, FPS do perfil, áudio a 48 kHz e `faststart`; o GOP máximo é de dois segundos. Essa conversão temporal é CFR, de modo que fontes VFR têm amostragem temporal e tolerância de um frame, não correspondência de todos os frames originais.

## Validação

Foram usados PostgreSQL 16 em contêiner local, storage de filesystem, FFmpeg 9.0/ffprobe 4.4.1 locais e FFmpeg/ffprobe 5.1.9 em imagem Bookworm local. A identidade S3 foi simulada por mock; não foram realizados testes em S3/Render nem uso pago. O Dockerfile usa `python:3.10-slim-bookworm` e instala `ffmpeg` pelo apt sem fixar uma versão de pacote; a versão da imagem efetivamente implantada no Render não foi consultada.

## Implantação da reserva

A migration `0137` adiciona token e expiração; deve ser aplicada antes de executar o novo código, coordenando web e workers. Não foi aplicada em produção. Os defaults são lease de 120 segundos e heartbeat a cada 20 segundos; relógios dos hosts precisam estar sincronizados. Chamadores não devem envolver `resolve` em uma transação externa. A identidade de objetos S3 sem versionamento agora inclui metadados adicionais, portanto proxies desses objetos serão reconstruídos sob demanda; objetos versionados mantêm a identidade anterior. Uma leitura não versionada exige espaço local de até o tamanho da origem e permissão `s3:GetObject` com condição `If-Match`; a versionada exige permissão para ler a versão específica. Validar timeout, espaço, retenção e permissões em ambiente de staging antes de ativar.

O teste de falha de heartbeat simula a perda da reserva, sem derrubar a rede PostgreSQL real; falhas parciais durante commit/upload e limpeza de órfãos ainda precisam de teste integrado. A imagem de produção não foi inspecionada: a configuração local não contém credenciais do Render e o Dockerfile ainda não fixa FFmpeg/ffprobe. FFmpeg 5.1.9 no Bookworm testado não prova a versão de uma implantação anterior ou posterior.

## Inventário e diagnóstico local

`python manage.py audit_shared_proxies --grace-days 30` faz um inventário de registros antigos sem referências conhecidas nos campos de preview de blocos, B-roll e fontes de projeto. Consulta também registros soft-deleted, exclui status PROCESSING e informa bytes, objetos ausentes e erros de leitura. É somente leitura: os candidatos podem estar entre a resolução e o vínculo, e não devem ser considerados seguros para exclusão. Objetos órfãos sem registro no banco não são descobertos por este comando.

O início do processo Render registra as primeiras linhas de `ffmpeg -version` e `ffprobe -version`. A aba administrativa exibe a versão no servidor web, identificada como local ao servidor, que não comprova a versão do worker. Uma tentativa de build com imagem-base por digest e snapshot Debian foi interrompida por demora e não foi validada; o Dockerfile de produção continua sem pin de versões. Nenhuma versão foi presumida como implantada no Render.
