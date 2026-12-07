# Tráfego Pago e Inteligência de Mercado

O módulo fica em **Mídia → Secretaria → Tráfego Pago**. O ambiente usa a mesma
aplicação Django, o mesmo PostgreSQL e os mesmos arquivos privados das entregas.
O processamento usa comandos Django acionados pelo agendador da hospedagem.

## Instalação

1. Aplique as migrações com `python manage.py migrate`.
2. Atribua permissões de Tráfego Pago aos grupos de usuários no admin do Django.
   As permissões de Escalas conservam seu próprio controle de acesso.
3. Configure os segredos e ativos da igreja conforme o `.env.example`.
   Use a conta de anúncios em BRL e um usuário de sistema autorizado nos ativos.
4. Para a primeira leitura, execute
   `python manage.py sync_paid_traffic --force --jobs 0 --no-analysis`.
5. Agende `python manage.py sync_paid_traffic --jobs 2` a cada minuto no
   agendador da hospedagem. O comando precisa acessar o banco e o storage
   compartilhados com o servidor web, além das mesmas configurações secretas.
   As rotinas de Meta e IA verificam seus próprios intervalos.
6. Para um ambiente apenas de pesquisa, use
   `python manage.py sync_paid_traffic --no-meta --jobs 2` e mantenha
   `PAID_META_WRITES_ENABLED=false`.
7. Valide as operações e combinações de objetivo, criativo e posicionamento com
   os ativos de homologação. Depois, configure `PAID_ACCOUNT_LIMIT_CENTS` e
   habilite `PAID_META_WRITES_ENABLED` no ambiente autorizado.

As permissões ficam no app `website`. Use `view_paidcampaign` para campanhas,
`view_paid_metrics` para relatórios e métricas, `add_paidcampaign` e
`change_paidcampaign` para rascunhos, `publish_paid_campaign` e
`pause_paid_campaign` para veiculação, `change_paid_budget` e
`approve_paid_budget` para investimento, `apply_paid_recommendation` para
revisão de propostas, `research_paid_market` para pesquisa e
`manage_paid_integration` para configurações.

## Operação

- Os intervalos iniciais são 60 minutos para métricas, 10 minutos para status
  e 360 minutos para análise de desempenho. A opção `--days` controla a
  extensão histórica das métricas diárias. A prévia oficial e a estimativa de
  público são consultas sob demanda e dependem dos dados e permissões da Meta.
- O alcance total vem de intervalos consolidados da Meta. A soma das pessoas
  distintas de várias campanhas ou datas é omitida. Para a campanha finalizada,
  o comando consulta seu período de veiculação durante a janela de atualização.
- O orçamento de cada fase é um orçamento vitalício do grupo. A ativação
  confere os grupos e valores remotos. A mudança de orçamento acima do valor
  aprovado exige confirmação explícita de um usuário com permissão de aprovar.
  O limite controla as aprovações locais e considera campanhas externas ativas
  com orçamento verificável. Uma conta usada por outros operadores fora do
  Connect também precisa dos controles financeiros próprios da Meta.
- `PAID_PREVENTIVE_PAUSE_PERCENT` habilita pausa preventiva dos anúncios locais
  quando o valor observado ultrapassa o percentual ou o orçamento remoto diverge.
  O prazo da sincronização e o atraso do Insights afetam a detecção.
- Em caso de resposta ambígua de gravação, consulte o número da operação no
  histórico e execute `python manage.py reconcile_paid_traffic ID`. O comando
  confirma o estado remoto por leitura. Se algum objeto ainda estiver ausente
  ou ambíguo, a operação fica pendente de conferência no Gerenciador de Anúncios.
- A Inteligência de Mercado usa a pesquisa web da OpenAI, fontes enviadas,
  histórico autorizado e imagens ou quadros de vídeo. A análise de vídeo usa
  quadros em instantes marcados. Aplicar uma estratégia cria ou atualiza
  rascunhos locais, e os grupos gerados exigem localidades confirmadas pela Meta.
- A busca, a estratégia e a análise criativa permitem modelos configurados
  separadamente. O consumo mostra tokens e chamadas e usa estimativas em USD
  baseadas no modelo padrão. Para cobrança efetiva, use a fatura do provedor.
  Configure o limite diário e mensal para o volume da equipe.
- A biblioteca pública da Meta, quando acessada pelo usuário, pode ser citada
  como referência. A pesquisa automática usa fontes acessíveis pela web e
  materiais autorizados enviados aos relatórios.

## Validação local

```sh
python manage.py test website.test_paid_traffic website.test_schedule_assistant
FILADELFIA_PLAYWRIGHT_MODULE=/caminho/para/playwright \
  python manage.py test website.test_paid_traffic_browser
```

Os testes da integração usam respostas simuladas. O teste de interface compara
a Secretaria com as novas telas e exercita o assistente em três larguras.

## Auditoria funcional — 7 de dezembro de 2026

A avaliação cobre o fluxo da Secretaria até as chamadas externas, incluindo persistência, permissões, formulários, modais, fila, conciliação, pesquisa e relatórios. A versão padrão é `v27.0`, configurável por ambiente e usada no caminho das requisições. A Meta publica uma referência v27.0 da Marketing API e mantém calendários separados para Graph e Marketing API. A tabela pública de versões consultada lista v26.0 como entrada mais recente da Marketing API. A versão efetivamente roteada, os campos aceitos e a disponibilidade por ativo ainda precisam ser verificados em homologação. O payload já usa `special_ad_categories` e objetivos ODAX, em lugar do campo singular e dos objetivos legados de criação. [Referência v27.0][api] · [Calendário de versões][versions] · [Versionamento][versioning] · [Campanha e objetivos][campaign]

A configuração local consultada não contém conta, token, Página, Instagram, portfólio ou segredo da aplicação. A escrita está desabilitada. Assim, a evidência de integração vem da documentação e de respostas simuladas. Moeda e titularidade reais, fuso, situação de cobrança, limites, acesso do app e vínculos dos ativos dependem da conta de homologação. O modelo é operar os ativos institucionais com usuário de sistema, com ações atribuídas internamente aos usuários do Connect. Confirmar `ads_read`, `ads_management`, acesso do app e tarefas da conta e dos ativos. A leitura de publicações pode exigir permissões específicas da Página ou do Instagram. [Autorização][auth] · [Usuários de sistema][system] · [Tokens e revogação][tokens]

### Riscos críticos

1. **Envio parcial sem retomada segura.** Após persistir o ID da campanha remota, a fila pode marcar como `failed` uma recusa definitiva no grupo ou criativo. A tela e o serviço bloqueiam um novo envio pelo ID já existente. A conciliação atual só confirma uma estrutura completa, sem retomar etapas comprovadamente ausentes. Uma resposta ambígua durante o upload também requer tratamento próprio, pois o arquivo pode ter sido registrado antes da perda da resposta. [Publicação](../website/services/paid_traffic/campaigns.py#L117) · [Fila](../website/services/paid_traffic/jobs.py#L83) · [Conciliação](../website/services/paid_traffic/campaigns.py#L431) · [Hierarquia da Meta][api]
2. **Ativação com verificação incompleta.** O envio cria o pai pausado e os filhos configurados como ativos. A ativação verifica os IDs locais dos filhos, a lista remota de grupos e os orçamentos. Ela não exige correspondência dos anúncios e criativos remotos, nem das datas, públicos e estados configurados. Um anúncio extra já habilitado ou uma alteração externa pode entrar em veiculação com a ativação do pai. [Envio e ativação](../website/services/paid_traffic/campaigns.py#L166) · [Sincronização](../website/services/paid_traffic/metrics.py#L109) · [Referência de grupos][adset]
3. **Limite local incompleto em conta compartilhada.** O cálculo considera externas com estado efetivo exatamente `ACTIVE`. Uma externa programada ou em revisão pode entrar em veiculação sem ter sido considerada. O teto também não impede gravações concorrentes feitas fora do Connect, e a pausa preventiva usa gasto observado com atraso. Se uma alteração de orçamento aumentar a reserva local e a Meta recusar a escrita, falta uma regra de liberação confirmada dessa reserva. [Limite](../website/services/paid_traffic/campaigns.py#L104) · [Alteração e pausa](../website/services/paid_traffic/campaigns.py#L315) · [Campanha][campaign] · [Insights][insights]

### Matriz de paridade funcional

“Validada” indica cobertura local automatizada. As prioridades vão de P0, crítica para criação, publicação ou investimento, a P3, evolução futura. As estimativas são relativas ao código atual. As dependências e o aceite aparecem na última coluna.

| Funcionalidade | Situação atual | Suporte da Meta | Lacuna identificada e impacto | Prioridade | Solução proposta, dependência e critério de aceite |
|---|---|---|---|---|---|
| Campanha, grupo e anúncio. Herança inicial | Implementada e validada localmente para o preenchimento. | Três níveis, com responsabilidades distintas. [Referência][api] | Região, período e saldo são copiados no grupo. Alterações posteriores exigem revisão dos grupos. [Modelos](../website/models/paid_traffic.py#L8) · [Formulários](../website/forms/paid_traffic.py#L62) | P1 | Média. Exibir valores herdados e alterações específicas. Se a campanha mudar, mostrar grupos afetados antes de atualizar. Aceite com dados antigos e dois grupos de fases distintas. |
| Revisão, envio pausado e confirmação de ativação | Implementada parcialmente. | Status configurado dos objetos e status efetivo de entrega. [Campanha][campaign] · [Grupo][adset] | A ativação confia nos anúncios locais e a interface não revisa a estrutura remota completa. [Serviço](../website/services/paid_traffic/campaigns.py#L166) | P0 | Alta. Comparar inventário remoto, criativos, estados, datas, orçamento e configuração relevante antes de ativar. Validar a sequência de ativação com o pai pausado em homologação. Aceite com filho extra, removido, trocado ou divergente bloqueando a ativação. |
| Falha parcial, repetição e deduplicação | Implementada incorretamente na retomada após falha definitiva. | Leitura e gravação dos objetos. Use os IDs conhecidos e confira os retornos de cada endpoint. [Referência][api] · [Limites][limits] | O ID do pai bloqueia o reenvio, e a conciliação exige todos os objetos. [Fila](../website/services/paid_traffic/jobs.py#L83) · [Conciliação](../website/services/paid_traffic/campaigns.py#L379) | P0 | Alta. Registrar etapas e IDs, separar falha confirmada de resultado ambíguo e retomar apenas etapas verificadas, sob bloqueio. Aceite com erro ou timeout em campanha, grupo, upload, criativo e anúncio, sem duplicar objetos ou ativar o pai. |
| Limites, aprovação, conversão monetária e mudança de verba | Implementada parcialmente. | Valores inteiros em unidade menor para escrita de orçamento. Insights retorna gasto na moeda da conta. [Grupo][adset] · [Insights][insights] | Aprovação por revisão e aumento explícito existem. Externas programadas ou em revisão ficam fora do cálculo. Divergências e falhas podem reter reserva ou expor mais verba que o planejado. [Limite](../website/services/paid_traffic/campaigns.py#L104) · [Conversão](../website/services/paid_traffic/meta.py#L114) | P0 | Alta. Prever compromisso financeiro por status configurado, bloquear valor desconhecido, revisar orçamento no momento da escrita e reconciliar reservas. Depende de BRL e governança da conta. Aceite com duas aprovações concorrentes, divergência externa, reativação e R$ 600 enviados como 60.000 centavos. |
| Orçamento diário real, vitalício, por grupo ou campanha | Implementada parcialmente. | Orçamento diário/vitalício por grupo ou campanha conforme configuração. [Campanha][campaign] · [Grupo][adset] | O diário no formulário é calculadora local de total por datas inclusivas. Somente grupos com `lifetime_budget` são enviados. Fases podem usar grupos com datas e valores próprios. [Formulário](../website/forms/paid_traffic.py#L38) · [Payload](../website/services/paid_traffic/campaigns.py#L252) | P1 para clareza e fases. P2 para diário real. P3 para orçamento de campanha e lances avançados. | Média para clareza, alta para modalidades novas. Exibir o total calculado antes da aprovação e a modalidade enviada. Antes de habilitar diário real, definir exposição projetada, controle de término e combinações elegíveis. |
| Agenda, fuso e encerramento por evento | Implementada parcialmente. | Datas do grupo, fuso da conta e agendamento condicionado a orçamento e configuração. [Grupo][adset] | Período obrigatório, com início retroativo ajustado no envio. O evento é local e não limita as datas. O relatório final usa São Paulo mesmo quando o Insights diário usa o fuso da conta. [Validação](../website/services/paid_traffic/campaigns.py#L64) · [Relatório final](../website/services/paid_traffic/metrics.py#L184) | P1 | Média. Avisar se uma fase ultrapassa o evento, confirmar o corte aplicável com data/hora conhecidas e usar o fuso da conta nas janelas de sincronização. Aceite com evento de dia inteiro, com hora, recorrente e sem vínculo, além de conta em outro fuso. Agenda por hora e prazo aberto ficam para P3. |
| Intenções, destinos e metas de desempenho | Implementada parcialmente. | ODAX combina objetivo, otimização, destino e objeto promovido. [Grupo][adset] · [Destinos][destination] · [Cadastro][leads] | Reconhecimento usa `REACH`, site usa `LINK_CLICKS` e engajamento usa `POST_ENGAGEMENT`. O evento interno não é um evento do Facebook. Vídeo específico, visitas ao perfil, mensagens e inscrições não têm fluxo próprio. [Mapeamento](../website/services/paid_traffic/campaigns.py#L15) | P1 para evento, vídeo e mensagens. P2 para perfil e inscrições. | Alta. Mapear combinações por intenção e validar criativo, destino e ativos antes de aprovar. Aceite com registro do mapeamento e rejeição de combinações inválidas. Cadastro em formulário Meta depende de aprovação de privacidade. Visitas a páginas públicas podem ser medidas separadamente. |
| Pesquisa de localizações, faixa etária e público amplo | Implementada parcialmente. | Segmentação geográfica, idade, idiomas e outras opções conforme elegibilidade. [Segmentação][targeting] | A pesquisa real limita-se a cidades/estados brasileiros. O texto escolhido perde o ID antes de o grupo consultar novamente pelo nome. Homônimos podem bloquear a escolha. Ausência de raio, exclusão, mapa e alerta de sobreposição. [Busca](../website/services/paid_traffic/meta.py#L104) · [Formulário](../website/forms/paid_traffic.py#L97) | P1 para ID e multisseleção. P2 para raio, exclusão e visualização. | Média. Persistir ID, tipo e rótulo confirmados pela Meta, preservar regiões legadas e mostrar sobreposição verificável. Aceite com homônimos, resposta vazia, resultado inválido e alteração de região herdada. |
| Estimativa, idiomas, públicos personalizados, semelhantes e Advantage+ Audience | Dependente de permissões ou configuração. | Estimativa pode estar indisponível. Outras opções dependem de objetivo, conta e política. [Estimativa][estimate] · [Segmentação][targeting] | Estimativa consulta somente grupo remoto. Idiomas e outros públicos estão ausentes. Listas de membros e perfis por crença ou participação são inadequados para este uso. [Serviço](../website/services/paid_traffic/previews.py#L41) | P2 para estimativa antecipada e idiomas. P3 para públicos avançados permitidos. | Média a alta. Confirmar campos no ativo de homologação, mostrar faixa e indisponibilidade e restringir atributos elegíveis. Aceite com estimativa pendente e sem tratar tamanho de público como promessa de alcance. [Padrões de anúncios][standards] · [LGPD][lgpd] |
| Posicionamentos e formatos | Implementada parcialmente. | Opções variam por destino, objetivo, plataforma e criativo. [Grupo][adset] · [Criativo][creative] | Feed, Stories e Reels recebem opções em comum por plataforma. O modo automático mantém Facebook/Instagram escolhidos. Falta validar proporção, CTA e combinações por posicionamento. [Mapeamento](../website/services/paid_traffic/campaigns.py#L19) · [Payload](../website/services/paid_traffic/campaigns.py#L246) | P1 | Média. Separar automático dentro das plataformas selecionadas e seleção manual por plataforma. Validar formatos e mostrar incompatibilidades antes de aprovar. Messenger e Audience Network entram conforme casos aprovados e compatibilidade. |
| Criativos individuais, identidade e reutilização de materiais | Implementada parcialmente. | Imagem, vídeo, criativos com link e identidades vinculadas. [Criativo][creative] · [Referência][api] | Arquivos da Mídia e uploads são aceitos. O envio reaproveita IDs por anúncio, sem cache de mídia por arquivo e conta. Falta validar dimensões, duração, legenda, miniatura e texto conforme formato. Campos como título e CTA podem ser ignorados em fotos sem link. [Formulário](../website/forms/paid_traffic.py#L144) · [Envio](../website/services/paid_traffic/campaigns.py#L269) | P1 | Alta. Validar conteúdo e formato, indicar campos usados, separar processamento de vídeo de falha permanente e reaproveitar mídias registradas. Aceite com imagem, vídeo vertical, vídeo em processamento e duas peças usando o mesmo arquivo. |
| Publicações existentes | Não implementada. | Criativo com referência de publicação suportada conforme ativo, formato e acesso. [Criativo][creative] · [Usuário de sistema][system] | O fluxo atual cria um `object_story_spec` novo. Faltam listagem de posts elegíveis e reaproveitamento da publicação e interações quando suportado. [Envio](../website/services/paid_traffic/campaigns.py#L287) | P1 | Alta. Selecionar publicação da Página ou Instagram vinculados, validar elegibilidade e apontar o criativo para o post original. Aceite com post aprovado, post incompatível e acesso insuficiente. |
| Carrossel, variações e otimização criativa | Não implementada. | Campos de criativo e combinações sujeitos à conta, objetivo e formato. [Criativo][creative] | Cada anúncio usa um arquivo e um conjunto de textos. [Modelo](../website/models/paid_traffic.py#L88) | P2 para carrossel. P3 para variantes automatizadas. | Alta. Começar com carrossel quando houver caso aprovado, validar links e proporções por cartão. Aceite com revisão do conjunto e rejeição de combinações incompatíveis. |
| Prévia local e oficial | Implementada parcialmente. | Prévia por anúncio, criativo ou especificação compatível. A referência pede token de usuário, em vez de token de Página. Validar o token institucional no endpoint. [Prévias][preview] | Há prévia de material local e Feeds oficiais após envio. Stories, Reels, texto final, CTA, corte e áreas seguras continuam descobertos. [Tela](../templates/member/paid_traffic/campaign_detail.html#L68) · [Serviço](../website/services/paid_traffic/previews.py#L30) | P1 | Média. Rotular a simulação local, oferecer formatos oficiais suportados e tratar prévia indisponível. Aceite com Feed, Stories e Reels disponíveis ou estado explícito de inelegibilidade, com iframe permitido. |
| Estado operacional, revisão e diagnóstico | Implementada parcialmente. | Status efetivo e configurado, dados de conta e problemas por objeto quando fornecidos. [Campanha][campaign] · [Grupo][adset] · [Referência][api] | Estado local reduzido. A consulta busca `account_status` sem persistir diagnóstico. Reprovação tem texto genérico. Falta contextualizar cobrança, permissões, token, fase de aprendizado e campanha ativa sem impressões. [Modelos](../website/models/paid_traffic.py#L13) · [Sincronização](../website/services/paid_traffic/metrics.py#L62) | P1 | Alta. Exibir estados separados, horário da leitura e ação sugerida. Aceite com revisão, programação, reprovação, restrição, pagamento, token revogado, falta de impressões e indisponibilidade de diagnóstico. |
| Edição publicada, pausas, cópias e arquivamento | Implementada parcialmente. | Mudanças por nível com restrições por objeto, estado e criativo. [Marketing API][api] | Edição geral restrita ao rascunho. Pausa e retomada da campanha, orçamento vitalício do grupo e pausa de anúncio via recomendação têm trilhas específicas. Faltam pausa manual por grupo/anúncio, duplicação dos três níveis, substituição segura de criativo, arquivamento e ações em lote. [Serviço](../website/services/paid_traffic/campaigns.py#L44) | P1 para pausa e duplicação. P2 para substituição, arquivamento e lote. | Alta. Duplicar localmente sem IDs ou aprovação. Tratar troca incompatível como anúncio novo, com revisão e histórico. Aceite com cópia independente, pausa por nível e preservação das métricas anteriores. |
| Métricas, atribuição e tempo de atualização | Implementada parcialmente. | Insights por conta, campanha, grupo e anúncio, sujeito à atribuição. [Insights][insights] | Há gasto, alcance consolidado, frequência, impressões, totais de cliques, CTR, CPC, CPM e resultados por objetivo. Cliques no link são coletados sem métricas próprias na tela. Ausência converge para zero em parte dos totais. [Agregação](../website/services/paid_traffic/metrics.py#L34) | P1 | Média. Distinguir ausência de zero, cliques gerais de cliques no link, ação atribuída de conversão observada e janela usada. Aceite com casos sem série, série com zero, alcance não aditivo e ação atrasada. |
| Engajamento, vídeo e distribuição | Implementada parcialmente. | Campos de ações e vídeo e combinações específicas de detalhamentos. Métricas externas por região têm limitações. [Insights][insights] · [Detalhamentos][breakdowns] | Coleta reproduções e quartis até 95%, mas exibe principalmente reprodução e proporção de 50%. Faltam 100%, tempo médio, ThruPlay, visualização de três segundos quando disponível, reações, comentários, compartilhamentos, salvamentos, mensagens iniciadas e relatórios por grupo e posicionamento. Região e plataforma estão limitadas ao relatório final. [Campos e consultas](../website/services/paid_traffic/metrics.py#L13) | P1 para cliques, mensagens quando habilitadas e vídeo. P2 para detalhamentos. | Alta. Consultar conjuntos compatíveis por nível e dimensão, guardar janela e cobertura e apresentar os dados efetivamente disponíveis. Aceite com ausência seletiva de métricas, resposta sem detalhamento e comparações do mesmo período. |
| UTM, inscrições, Pixel e CAPI | Não implementada. | Tags e eventos conforme destino e política. [Criativo][creative] · [Conversions API][capi] | URL simples. Ausência de UTM configurável e vínculo com resultados internos. Visita digital, inscrição e comparecimento são coisas distintas. [Modelo](../website/models/paid_traffic.py#L88) | P1 para UTM. P2 para mensuração própria. | Média para UTM. Avaliar páginas públicas e mensuração agregada sem identificar crença ou participação. Pixel/CAPI exigem análise de finalidade, consentimento aplicável e política antes de ativar qualquer evento. Aceite com URLs preservadas e sem envio de dados sensíveis à Meta. [LGPD][lgpd] · [Padrões de anúncios][standards] |
| Inteligência de Mercado, memória e recomendações | Implementada parcialmente. | IA é local ao Connect e usa os dados permitidos da integração. [Insights][insights] | Pesquisa tem fontes e histórico, analisa material e gera rascunho. O diagnóstico periódico usa janela curta e limiar de amostra, com proposta de plano ou pausa sob aprovação. Falta cruzar aprendizado, fontes, duração, gasto restante, mudanças recentes, atribuição, regiões e atualidade. [Pesquisa](../website/services/paid_traffic/research.py#L58) · [Diagnóstico](../website/services/paid_traffic/diagnosis.py#L23) | P1 para qualidade e atualidade da evidência. P2 para projeções e estratégia. | Alta. Incluir contexto autorizado e referência temporal, registrar hipótese e propor manutenção explícita quando adequado. Aceite com poucos dados, dados antigos, alteração recente e aprovações auditáveis. |
| Comparações e experimentos | Não implementada como fluxo. | Há `ad_studies`, condicionado a elegibilidade, objetivo e acesso. [Estudos][studies] | Métricas por anúncio e memória existem, sem hipótese, definição de células ou painel de comparação. [Diagnóstico](../website/services/paid_traffic/diagnosis.py#L44) · [Memória](../website/models/paid_traffic.py#L156) | P2 para comparação observacional. P3 para teste oficial. | Média para comparação v1. Comparar mesma janela e objetivo, registrar hipótese e aprendizado, identificar comparação observacional. Aceite com textos, materiais ou regiões e aviso de amostra baixa. |
| Importação, sincronização e trabalho sem Celery | Implementada parcialmente. | Paginação e limites por aplicação e negócio. [Limites][limits] · [Referência][api] | Importação idempotente simulada, bloqueio do runner no PostgreSQL, timeout, backoff de fila e proteção contra replay incerto. Importa estrutura, estados e gastos, mas sincroniza poucos dados de criativo e divergências. Mudança de conta e abrangência das operações pedem teste. [Cliente](../website/services/paid_traffic/meta.py#L37) · [Fila](../website/services/paid_traffic/jobs.py#L21) · [Importação](../website/services/paid_traffic/metrics.py#L62) | P0 para recuperação e vínculo de operações à conta. P1 para importação operacional. | Alta. Manter Django e agendador. Vincular operação à conta e revisão, deixar importação idempotente e conciliar pelo ID. Aceite com dois workers em PostgreSQL, limite de requisição, timeout, troca de configuração e rascunho preservado. |
| Segurança, acesso, revogação e segredo | Implementada parcialmente. | Escopos, atribuições nos ativos, expiração e revogação. [Autorização][auth] · [Tokens][tokens] | Segredo no servidor, checagem de permissões no backend, escrita desabilitada por padrão, trilha e revalidação de autorização no worker. Falta confirmar o alcance de cada papel de liderança, revogação, rotação e ativos reais. [Acesso](../website/services/paid_traffic/access.py#L8) · [Worker](../website/services/paid_traffic/campaigns.py#L166) | P1 | Média. Conferir papéis da Mídia, permissões concedidas separadamente e revogação com operações pendentes. Aceite com líder, membro, acesso restrito, usuário inativo e token inválido sem vazamento. |
| UX e gestão cotidiana | Implementada parcialmente. | Interface própria e nomes da API tratados na integração. [Marketing API][api] | Listagem, modais, formulário inteligente padrão e histórico existem. A continuidade após rascunho e as ações habilitadas dependem do estado, da aprovação e do preenchimento. Falta revisão final e orientação quando algo bloqueia envio. [Detalhe da campanha](../templates/member/paid_traffic/campaign_detail.html) | P1 | Média. Manter componentes da Mídia, mostrar a próxima ação executável, valores herdados e motivo dos bloqueios. Aceite em desktop e mobile, com modal, erros e ações acessíveis. |

### Fonte de verdade e critérios de homologação

- **Connect** mantém rascunhos, vínculo com evento, estratégia, valores planejados e aprovados, revisões, operações e atribuição interna.
- **Meta** mantém configuração e estado efetivos, referências remotas, dados de entrega, consumo e atribuição. O refinamento deve fazer a sincronização registrar diferenças relevantes e exigir revisão quando a mudança puder afetar veiculação ou gasto. Testar permissões, versão e ativos em leitura antes de homologar payloads. As escritas de validação, quando autorizadas, usam ativos de teste e mantêm a campanha pausada.
- Configurar conta de anúncios de homologação em BRL, portfólio, Página, Instagram profissional e, para mensagens, o destino institucional elegível. Verificar fuso, acesso do app, tarefas do usuário de sistema, cobrança e restrições. O histórico de execução deve registrar referências técnicas sem credenciais. [Autorização][auth] · [Usuários de sistema][system] · [Limites][limits]

### Cenários do roteiro

| Cenário | Cobertura encontrada | Aceite para a próxima etapa |
|---|---|---|
| A. Culto especial, R$ 600 em quatro semanas | Evento opcional, grupos por fase, arte e vídeo, regiões e publicação pausada cobertos por partes na camada local. Há teste de herança e saldo do segundo grupo. Falta controle de término pelo evento e validação de veiculação. | Confirmar duas ou mais fases com soma de 60.000 centavos, Instagram e Facebook, alerta de período, aprovação, envio pausado e recomendação rastreável. |
| B. Impulsionar publicação existente | Sem fluxo selecionável. | Selecionar post elegível, usar referência à publicação original, manter orçamento e prazo aprovados e acompanhar o resultado, quando o ativo permitir. |
| C. Mensagens | Sem destino dedicado nem métrica própria. | Configurar destino institucional compatível, validar CTA e registrar conversas atribuídas, custo por resultado e indisponibilidade. |
| D. Institucional em vídeo | Reconhecimento sem evento e vídeo estão modelados. Alcance e frequência consolidados e proporção de 50% têm suporte parcial. | Verificar imagem de capa, processamento pendente, alcance sem soma, frequência e métricas de vídeo disponíveis no mesmo período. |
| E. Falhas e divergências | Timeout e importação idempotente têm testes. A auditoria simula bloqueios e inconsistências adicionais. | Confirmar falha em cada etapa, conciliação segura, reprovação, token revogado, pagamento, alteração externa de orçamento e erro de sincronização com dados anteriores preservados. |

### Validação executada

- Django descobriu 59 testes de Tráfego Pago e Escalas. Passaram 57 e dois foram ignorados. A execução usou o banco de teste local, com cobertura de concorrência específica de PostgreSQL pendente.
- Um teste de navegador passou em 375, 768 e 1440 px, cobrindo páginas da Secretaria e Tráfego Pago, seleção do modo inteligente, previsão do orçamento e acesso às ações dos modais. [Teste de navegador](../static/tests/paid_traffic.browser.cjs)
- Quatro verificações adicionais com Meta simulada reproduziram os comportamentos atuais. Um envio parcial bloqueia nova tentativa, a ativação não confere os anúncios da Meta, a reserva ignora uma campanha externa em revisão e a agregação vazia retorna zeros. Esses casos compõem os critérios de regressão da implementação.

### Sequência proposta para aprovação

1. **P0 — Segurança de publicação e investimento.** Revisão do estado remoto antes de ativar, retomada segura de envio parcial, vínculo de operação com conta e revisão, tratamento de orçamento concorrente e alarmes operacionais. Aceite com cenário E, testes em PostgreSQL e simulações de falha sem gasto.
2. **P1 — Operação diária na Secretaria.** Clareza de diário planejado e vitalício enviado, fase/encerramento do evento, região por ID, diagnóstico, prévias e métricas. Habilitar destinos, publicações existentes e ações operacionais por nível à medida que cada combinação passar em homologação.
3. **P2/P3 — Inteligência e evolução.** Memória e comparações com contexto de desempenho, métricas adicionais e recursos avançados conforme volume e elegibilidade. Considerar orçamento diário real, Advantage+, estudos e novos formatos após validar cobertura financeira e política.

A decisão pendente é aprovar a etapa P0. A auditoria preserva a base da aplicação, a arquitetura por comandos Django e o padrão visual da Mídia.

[api]: https://developers.facebook.com/docs/marketing-api/reference/v27.0/
[versions]: https://developers.facebook.com/docs/graph-api/changelog/versions/
[versioning]: https://developers.facebook.com/docs/graph-api/guides/versioning/
[campaign]: https://developers.facebook.com/docs/marketing-api/reference/adcampaigngroup/
[adset]: https://developers.facebook.com/docs/graph-api/reference/ad-campaign/
[destination]: https://developers.facebook.com/docs/marketing-api/adset/destination_type/
[leads]: https://developers.facebook.com/docs/marketing-api/guides/lead-ads/create/
[auth]: https://developers.facebook.com/documentation/ads-commerce/marketing-api/get-started/authorization
[system]: https://developers.facebook.com/docs/business-management-apis/system-users/
[tokens]: https://developers.facebook.com/docs/business-management-apis/system-users/install-apps-and-generate-tokens/
[targeting]: https://developers.facebook.com/docs/marketing-api/reference/targeting/
[estimate]: https://developers.facebook.com/docs/graph-api/reference/ad-campaign/delivery_estimate/
[creative]: https://developers.facebook.com/docs/marketing-api/reference/adcreative/
[preview]: https://developers.facebook.com/documentation/ads-commerce/marketing-api/generatepreview
[insights]: https://developers.facebook.com/documentation/ads-commerce/marketing-api/insights
[breakdowns]: https://developers.facebook.com/documentation/ads-commerce/marketing-api/insights/breakdowns
[limits]: https://developers.facebook.com/docs/graph-api/overview/rate-limiting/
[capi]: https://developers.facebook.com/documentation/ads-commerce/conversions-api
[studies]: https://developers.facebook.com/docs/graph-api/reference/business/ad_studies/
[standards]: https://business-auth.facebook.com/business/learn/lessons/advertising-standards-best-practices
[lgpd]: https://www.planalto.gov.br/ccivil_03/_ato2015-2018/2018/lei/l13709.htm
