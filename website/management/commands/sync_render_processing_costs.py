from django.core.management.base import BaseCommand, CommandError

from website.models.processing_costs import ProcessingRun
from website.processing_costs.sync import render_read_key, reprice_runs, sync_one, sync_pending


class Command(BaseCommand):
    help = 'Reconcile existing Render Task Runs using GET only, or reprice local attempts.'

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument('--run-id', help='Refresh one existing remote ID, including a prior 404.')
        mode.add_argument('--reprice', action='store_true', help='Recalculate attempts using local data only.')
        mode.add_argument('--verified-task-id', help='Apply a verified compute plan to this exact Render task ID.')
        parser.add_argument('--compute-plan', help='Deployed plan verified for --verified-task-id.')
        parser.add_argument('--limit', type=int, default=50, help='Maximum GETs per scheduled invocation (1–100).')

    def handle(self, *args, **options):
        task_id, plan = options['verified_task_id'], options['compute_plan']
        if bool(task_id) != bool(plan) or (plan and (len(plan) > 64 or len(task_id) > 160)):
            raise CommandError('Informe --verified-task-id e --compute-plan juntos.')
        if options['reprice'] or task_id:
            count, conflicts = reprice_runs(task_id=task_id, verified_plan=plan)
            self.stdout.write(f'Execuções recalculadas: {count}. Planos conflitantes preservados: {conflicts}.')
            return
        if not render_read_key():
            raise CommandError('Configure RENDER_WORKFLOW_READ_API_KEY com acesso de leitura ao workspace.')
        if options['run_id']:
            try:
                run = ProcessingRun.objects.get(provider='render', external_id=options['run_id'])
            except ProcessingRun.DoesNotExist:
                raise CommandError('ID remoto sem registro local.') from None
            result = sync_one(run, force=True)
            if result == 'skipped':
                self.stdout.write('O vínculo local mudou durante a consulta. Reexecute pelo mesmo ID remoto.')
                return
            run.refresh_from_db(fields=['sync_error', 'status', 'last_synced_at', 'provider_task_id'])
            self.stdout.write(f'{result} | {run.status} | tentativas: {run.attempts.count()} | '
                              f'tarefa: {run.provider_task_id or "desconhecida"} | '
                              f'última leitura: {run.last_synced_at} | {run.sync_error}')
            if result in {'error', 'unavailable'}:
                raise CommandError('Falha de sincronização. Consulte o diagnóstico acima.')
            return

        if not 1 <= options['limit'] <= 100:
            raise CommandError('--limit deve estar entre 1 e 100.')
        from website.processing_costs.currency import refresh_currency_quote
        refresh_currency_quote()
        result = sync_pending(limit=options['limit'])
        self.stdout.write(' '.join(f'{key}={count}' for key, count in result.items()))
