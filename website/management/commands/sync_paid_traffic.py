from django.core.management.base import BaseCommand, CommandError

from website.services.paid_traffic.diagnosis import analyze_due
from website.services.paid_traffic.jobs import process_jobs, run_sync, runner_lock
from website.services.paid_traffic.meta import MetaError


class Command(BaseCommand):
    help = 'Sincroniza anúncios e executa os trabalhos de Tráfego Pago em uma passagem.'

    def add_arguments(self, parser):
        parser.add_argument('--force', action='store_true')
        parser.add_argument('--days', type=int, default=30, choices=range(1, 91))
        parser.add_argument('--jobs', type=int, default=5)
        parser.add_argument('--no-analysis', action='store_true')
        parser.add_argument('--no-meta', action='store_true', help='Processa somente pesquisas, sem chamadas à Meta.')

    def handle(self, *args, **options):
        with runner_lock() as acquired:
            if not acquired:
                self.stdout.write('Já existe uma execução em andamento.')
                return
            processed = process_jobs(max(0, min(options['jobs'], 20)), research_only=options['no_meta'])
            try:
                synced = not options['no_meta'] and run_sync(options['force'], options['days'])
            except MetaError as exc:
                raise CommandError(str(exc)) from None
            analyzed = 0 if options['no_analysis'] or options['no_meta'] else analyze_due()
            self.stdout.write(f'Análises registradas: {analyzed}.')
            self.stdout.write(f'Trabalhos processados: {processed}. Sincronização Meta: {"sim" if synced else "não"}.')
