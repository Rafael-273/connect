from django import template

register = template.Library()


@register.filter
def brl(value):
    if value is None:
        return '—'
    return ('R$ {:,.2f}'.format(value / 100).replace(',', '_').replace('.', ',').replace('_', '.'))


@register.filter
def meta_label(value):
    return {
        'ACTIVE': 'Ativo', 'PAUSED': 'Pausado', 'CAMPAIGN_PAUSED': 'Campanha pausada',
        'ADSET_PAUSED': 'Grupo pausado', 'DISAPPROVED': 'Reprovado', 'PENDING_REVIEW': 'Em revisão',
        'WITH_ISSUES': 'Com pendências', 'IN_PROCESS': 'Em processamento', 'ARCHIVED': 'Arquivado',
        'DELETED': 'Excluído', 'PREAPPROVED': 'Pré-aprovado',
    }.get(value, 'Estado informado pela Meta' if value else 'Aguardando sincronização')


@register.filter
def operation_label(value):
    return {
        'publish': 'Envio à Meta', 'activate': 'Ativação', 'pause': 'Pausa da campanha',
        'pause_ad': 'Pausa de anúncio', 'budget': 'Alteração de investimento',
        'queued': 'Aguardando', 'running': 'Processando', 'done': 'Concluída',
        'failed': 'Falhou', 'uncertain': 'Aguardando reconciliação',
    }.get(value, value)
