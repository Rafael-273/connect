from django.core.management.base import BaseCommand, CommandError
from website.external_media.proxy_retention import inventory


class Command(BaseCommand):
    help = 'Inventário somente leitura de possíveis proxies compartilhados órfãos.'

    def add_arguments(self, parser):
        parser.add_argument('--grace-days', type=int, default=30)

    def handle(self, *args, **options):
        try:
            result = inventory(options['grace_days'])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write('Somente leitura: nenhum objeto será removido.')
        for key, value in result.items():
            self.stdout.write(f'{key}: {value}')
