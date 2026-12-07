from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from website.models import PaidOperation
from website.services.paid_traffic.campaigns import PERMISSIONS, reconcile_operation
from website.services.paid_traffic.jobs import runner_lock
from website.services.paid_traffic.meta import MetaError


class Command(BaseCommand):
    help = 'Confirma uma operação incerta por leitura do estado remoto. Informe o número da operação.'

    def add_arguments(self, parser):
        parser.add_argument('operation', type=int)

    def handle(self, *args, **options):
        with runner_lock() as acquired:
            if not acquired:
                raise CommandError('O processamento de tráfego pago está em andamento.')
            operation = (PaidOperation.objects.select_related('campaign')
                         .filter(pk=options['operation'], state='uncertain', kind__in=PERMISSIONS).first())
            if not operation:
                raise CommandError('Operação incerta não encontrada.')
            try:
                reconcile_operation(operation)
            except (ValidationError, MetaError) as exc:
                raise CommandError(' '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)) from None
            self.stdout.write(
                f'Operação {operation.pk} reagendada após conferência.'
                if operation.state == 'queued' else f'Operação {operation.pk} reconciliada.'
            )
