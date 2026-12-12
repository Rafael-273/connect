"""Explicit, resumable Render history import; never infer a project from an ID."""
from urllib.parse import quote

import requests
from django.utils import timezone

from website.models.processing_costs import ProcessingImportCheckpoint, ProcessingRun, ProcessingSyncState
from .reconcile import _time
from .sync import TASK_RUNS_URL, observe_provider_limit, reconcile_snapshot, render_read_key, render_sync_lock


class HistoryImportError(Exception):
    pass


def import_history(*, checkpoint_name, workflow_id, max_pages=1, session=None):
    if not workflow_id or not checkpoint_name or not render_read_key():
        raise HistoryImportError('Workflow, checkpoint e credencial são obrigatórios.')
    with render_sync_lock() as acquired, requests.Session() as default_session:
        if not acquired:
            raise HistoryImportError('Outra sincronização do Render está em andamento.')
        return _import_history(checkpoint_name, workflow_id, max_pages, session or default_session)


def _import_history(checkpoint_name, workflow_id, max_pages, session):
    checkpoint, _ = ProcessingImportCheckpoint.objects.get_or_create(name=checkpoint_name, defaults={'workflow_id': workflow_id})
    if checkpoint.workflow_id != workflow_id:
        raise HistoryImportError('O checkpoint pertence a outro workflow.')
    if checkpoint.completed:
        return {'pages': 0, 'completed': True}
    headers = {'Authorization': 'Bearer ' + render_read_key(), 'Accept': 'application/json'}
    paused = ProcessingSyncState.objects.filter(provider='render', next_allowed_at__gt=timezone.now()).exists()

    def get_json(url, **kwargs):
        nonlocal paused
        if paused:
            raise HistoryImportError('Aguardando intervalo de consulta do Render.')
        response = session.get(url, headers=headers, timeout=(3, 8), allow_redirects=False, **kwargs)
        paused = observe_provider_limit(response)
        if response.status_code != 200:
            raise HistoryImportError(f'Render HTTP {response.status_code}')
        return response.json()

    pages = 0
    try:
        for _ in range(max(1, min(int(max_pages), 100))):
            params = {'workflowId': workflow_id, 'limit': 100}
            if checkpoint.cursor:
                params['cursor'] = checkpoint.cursor
            entries = get_json(TASK_RUNS_URL, params=params)
            if not isinstance(entries, list):
                raise HistoryImportError('Resposta de listagem inválida.')
            next_cursor = checkpoint.cursor
            for entry in entries:
                summary = entry.get('taskRun') if isinstance(entry, dict) else None
                cursor = entry.get('cursor') if isinstance(entry, dict) else None
                if not isinstance(summary, dict) or not summary.get('id') or not isinstance(cursor, str) or not cursor:
                    raise HistoryImportError('Item de paginação inválido.')
                remote_id = str(summary['id'])
                payload = get_json(TASK_RUNS_URL + '/' + quote(remote_id, safe=''))
                # List/detail do not establish a trustworthy local project or
                # deployed task definition; retain the item as unidentified.
                # A start timestamp is not a request timestamp. The API can
                # omit queue time, so preserve unknown rather than inventing it.
                queue_times = [_time(attempt.get('enqueuedAt')) for attempt in payload.get('attempts', [])
                               if isinstance(attempt, dict)] if isinstance(payload, dict) else []
                requested = min((value for value in queue_times if value is not None), default=None)
                run, _ = ProcessingRun.objects.get_or_create(provider='render', external_id=remote_id,
                    defaults={'operation': 'unidentified', 'stage': 'unidentified', 'requested_at': requested})
                reconcile_snapshot(run.pk, payload)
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
