"""Explicit, resumable Render history import; never infer a project from an ID."""
from urllib.parse import quote

import requests
from django.conf import settings
from django.utils import timezone

from website.models.processing_costs import ProcessingImportCheckpoint, ProcessingRun
from .reconcile import _time, apply_render_details


class HistoryImportError(Exception):
    pass


def import_history(*, checkpoint_name, workflow_id, max_pages=1, session=None):
    if not workflow_id or not checkpoint_name or not settings.RENDER_API_KEY:
        raise HistoryImportError('Workflow, checkpoint e credencial são obrigatórios.')
    checkpoint, _ = ProcessingImportCheckpoint.objects.get_or_create(name=checkpoint_name, defaults={'workflow_id': workflow_id})
    if checkpoint.workflow_id != workflow_id:
        raise HistoryImportError('O checkpoint pertence a outro workflow.')
    if checkpoint.completed:
        return {'pages': 0, 'completed': True}
    session = session or requests.Session()
    headers = {'Authorization': 'Bearer ' + settings.RENDER_API_KEY}
    pages = 0
    try:
        for _ in range(max(1, min(int(max_pages), 100))):
            params = {'workflowId': workflow_id, 'limit': 100}
            if checkpoint.cursor:
                params['cursor'] = checkpoint.cursor
            response = session.get('https://api.render.com/v1/task-runs', params=params, headers=headers, timeout=(5, 20))
            if response.status_code != 200:
                raise HistoryImportError(f'Render HTTP {response.status_code}')
            entries = response.json()
            if not isinstance(entries, list):
                raise HistoryImportError('Resposta de listagem inválida.')
            next_cursor = checkpoint.cursor
            for entry in entries:
                summary = entry.get('taskRun') if isinstance(entry, dict) else None
                cursor = entry.get('cursor') if isinstance(entry, dict) else None
                if not isinstance(summary, dict) or not summary.get('id') or not isinstance(cursor, str) or not cursor:
                    raise HistoryImportError('Item de paginação inválido.')
                remote_id = str(summary['id'])
                detail = session.get('https://api.render.com/v1/task-runs/' + quote(remote_id, safe=''),
                                     headers=headers, timeout=(5, 20))
                if detail.status_code != 200:
                    raise HistoryImportError(f'Render HTTP {detail.status_code}')
                payload = detail.json()
                # List/detail do not establish a trustworthy local project or
                # deployed task definition; retain the item as unidentified.
                # A start timestamp is not a request timestamp. The API can
                # omit queue time, so preserve unknown rather than inventing it.
                queue_times = [_time(attempt.get('enqueuedAt')) for attempt in payload.get('attempts', [])
                               if isinstance(attempt, dict)] if isinstance(payload, dict) else []
                requested = min((value for value in queue_times if value is not None), default=None)
                run, _ = ProcessingRun.objects.get_or_create(provider='render', external_id=remote_id,
                    defaults={'operation': 'unidentified', 'stage': 'unidentified', 'requested_at': requested})
                apply_render_details(run.pk, payload)
                next_cursor = cursor
            if len(entries) == 100 and next_cursor == checkpoint.cursor:
                raise HistoryImportError('Cursor da API não avançou.')
            completed = len(entries) < 100
            advanced = ProcessingImportCheckpoint.objects.filter(
                pk=checkpoint.pk, cursor=checkpoint.cursor, completed=False,
            ).update(cursor=next_cursor, completed=completed, last_error='', updated_at=timezone.now())
            if not advanced:
                raise HistoryImportError('Checkpoint alterado por outra importação.')
            checkpoint.cursor, checkpoint.completed = next_cursor, completed
            pages += 1
            if completed:
                break
    except (requests.RequestException, ValueError, TypeError, KeyError, HistoryImportError) as exc:
        checkpoint.last_error = str(exc)[:255] if isinstance(exc, HistoryImportError) else 'Falha de comunicação ou formato da API.'
        checkpoint.save(update_fields=['last_error', 'updated_at'])
        raise HistoryImportError(checkpoint.last_error) from None
    return {'pages': pages, 'completed': checkpoint.completed}
