from django.core.management.base import BaseCommand, CommandError
from website.processing_costs.history import HistoryImportError, import_history


class Command(BaseCommand):
    help = 'Importa histórico Render em páginas; não inicia workflows.'

    def add_arguments(self, parser):
        parser.add_argument('--workflow-id', required=True)
        parser.add_argument('--checkpoint', required=True)
        parser.add_argument('--pages', type=int, default=1)

    def handle(self, *args, **options):
        try:
            result = import_history(checkpoint_name=options['checkpoint'], workflow_id=options['workflow_id'],
                                    max_pages=options['pages'])
        except HistoryImportError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(str(result))
