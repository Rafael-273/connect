"""Visibility of subtitle tracks in an editorial revision."""


def editorial_captions_enabled(editor_settings, timeline):
    return editor_settings.subtitles_enabled or bool((timeline or {}).get('manual_captions_enabled'))


def visible_caption_tracks(tracks, revision):
    hidden = {str(value) for value in ((revision.timeline if revision else {}) or {}).get('hidden_caption_track_ids', [])}
    return [track for track in tracks if str(track.pk) not in hidden]
