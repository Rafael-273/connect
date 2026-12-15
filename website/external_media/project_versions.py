"""Group independently persisted editor projects under their original public ID."""
from django.db.models import F, Q

from ..models.external_media import ExternalMediaProject


def versions_for(project):
    group_id = project.version_group_id
    return ExternalMediaProject.objects.filter(
        Q(pk=group_id) | Q(version_root_id=group_id),
    ).select_related('free_preset', 'template_version__preset', 'render_job__preset').only(
        'public_id', 'name', 'version_name', 'version_root_id', 'status',
        'free_preset__name', 'free_preset__width', 'free_preset__height',
        'render_job__preset__name', 'render_job__preset__width', 'render_job__preset__height',
        'template_version__preset__name', 'template_version__preset__width',
        'template_version__preset__height', 'created_at',
    ).order_by(F('version_root_id').asc(nulls_first=True), 'created_at', 'pk')


def lock_version(project):
    # Always lock the root first so sibling operations serialize without
    # deadlocks. Editor mutations themselves still lock only their own row.
    root = ExternalMediaProject.objects.select_for_update().get(pk=project.version_group_id)
    if project.pk == root.pk:
        return root
    return ExternalMediaProject.objects.select_for_update().get(pk=project.pk, version_root=root)
