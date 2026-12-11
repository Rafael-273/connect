import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from unittest import skipUnless

from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from django.utils import timezone

from website.services.media_publicity import local_input
from website.test_media_publicity import PublicityFixture


@skipUnless(os.environ.get('FILADELFIA_PLAYWRIGHT_MODULE'), 'Set FILADELFIA_PLAYWRIGHT_MODULE to run Chrome checks')
class MediaPublicityBrowserTests(PublicityFixture, StaticLiveServerTestCase):
    def test_calendar_and_planning_dialog_on_desktop_and_mobile(self):
        self.setUpTestData()
        self.client.force_login(self.secretary)
        schedule = local_input(timezone.now() + timedelta(days=1))
        self.create(scheduled_at=schedule)
        urls = {
            'secretariat': reverse('media_secretariat'),
            'planning': reverse('media_publicity_planning'),
            'demand': reverse('media_publicity_demand', args=[self.content.pk]),
            'calendar': reverse('media_publicity_calendar'),
        }
        result = subprocess.run(
            ['node', str(Path(settings.BASE_DIR) / 'static/tests/media_publicity.browser.cjs')],
            env={**os.environ, 'FILADELFIA_QA_URL': self.live_server_url, 'FILADELFIA_PUBLICITY_ROUTES': json.dumps(urls),
                 'FILADELFIA_QA_SCHEDULE': schedule, 'FILADELFIA_QA_RESPONSIBLE': str(self.secretary.pk),
                 'FILADELFIA_QA_SESSION': self.client.cookies[settings.SESSION_COOKIE_NAME].value},
            capture_output=True, text=True, timeout=135,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
