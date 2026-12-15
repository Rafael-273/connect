"""Dispatcher argument meanings, not guesses based on numeric IDs.

The first positional argument follows the operation name in process_video_work.
Unrecognised operations are intentionally not assigned to a project.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Operation:
    stage: str
    primary: str
    secondary: str | None = None


OPERATIONS = {
    'project-preview': Operation('source_media', 'project_block_media'),
    'take-analysis': Operation('source_media', 'project_block_media'),
    'project-run': Operation('preprocessing', 'project'),
    'legacy-prepare': Operation('preprocessing', 'external_media_job'),
    'timeline-thumbnail': Operation('timeline', 'source_proxy', 'lease'),
    'preview-artifact': Operation('timeline', 'preview_artifact', 'lease'),
    'person-segmentation': Operation('timeline', 'segmentation_reservation'),
    'stock-import': Operation('source_media', 'stock_import'),
    'youtube-info': Operation('source_media', 'youtube_audio_import'),
    'youtube-import': Operation('source_media', 'youtube_audio_import'),
    'broll-preview': Operation('timeline', 'broll_asset'),
    'review-preview': Operation('timeline', 'subtitle_review_session'),
    'timeline-review-proxy': Operation('timeline', 'project', 'timeline_revision'),
    'version-reframe': Operation('timeline', 'project', 'timeline_revision'),
    'project-render': Operation('final_render', 'project'),
    'review-render': Operation('final_render', 'project', 'subtitle_review_session'),
    'legacy-render': Operation('final_render', 'external_media_job'),
    'mastering-analyze': Operation('preprocessing', 'mastering_job'),
    'mastering-render': Operation('final_render', 'mastering_job'),
    'premiere-export': Operation('export', 'project_export'),
}
