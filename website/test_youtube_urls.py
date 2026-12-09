from django.test import SimpleTestCase

from website.external_media.youtube_urls import InvalidYouTubeURL, canonical_video_url
from website.external_media.youtube_metadata import InvalidYouTubeMedia, validate_metadata


class YouTubeURLTests(SimpleTestCase):
    def test_supported_links_are_canonicalized(self):
        for link in (
            'https://www.youtube.com/watch?v=abcDEF123_-&t=10',
            'https://youtu.be/abcDEF123_-?si=example',
            'https://m.youtube.com/shorts/abcDEF123_-',
            'https://youtube.com/embed/abcDEF123_-',
        ):
            with self.subTest(link=link):
                self.assertEqual(canonical_video_url(link), ('abcDEF123_-', 'https://www.youtube.com/watch?v=abcDEF123_-'))

    def test_rejects_untrusted_and_playlist_urls(self):
        for link in (
            'https://youtube.com.evil.test/watch?v=abcDEF123_-',
            'https://youtube.com@evil.test/watch?v=abcDEF123_-',
            'http://youtube.com/watch?v=abcDEF123_-',
            'https://youtube.com:444/watch?v=abcDEF123_-',
            'https://youtu.be/abcDEF123_-?list=playlist',
            'https://youtube.com/watch?v=abcDEF123_-&v=abcDEF123_-',
            'https://youtube.com/playlist?list=playlist',
        ):
            with self.subTest(link=link), self.assertRaises(InvalidYouTubeURL):
                canonical_video_url(link)

    def test_metadata_rejects_live_playlists_and_limits(self):
        base = {'id': 'abcDEF123_-', 'duration': 90, 'title': 'Título'}
        for extra in ({'is_live': True}, {'_type': 'playlist'}, {'duration': 999},
                      {'duration': float('nan')}, {'availability': 'private'}):
            with self.subTest(extra=extra), self.assertRaises(InvalidYouTubeMedia):
                validate_metadata({**base, **extra}, 'abcDEF123_-', 300)
        result = validate_metadata({**base, 'thumbnail': 'https://untrusted.test/x'}, 'abcDEF123_-', 300)
        self.assertEqual(result['thumbnail'], 'https://i.ytimg.com/vi/abcDEF123_-/mqdefault.jpg')
