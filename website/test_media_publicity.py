from datetime import date, timedelta
from io import BytesIO
from unittest.mock import Mock, PropertyMock, patch
import uuid

from django.core.files.storage import FileSystemStorage
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from website.models import (
    ContentFile, Event, MediaContent, MediaDeliveryRequirement, MediaEventType,
    MediaFormatRequest, MediaPlanningTemplate, MediaPlanningTemplateItem, MediaPlanningTemplateItemStep,
    MediaPublication, MediaSubTeam, MediaSubTeamMembership, MediaTask, Member, Ministry, MinistryMembership, User,
)
from website.services import content_deliveries, delivery_reviews
from website.services.demands_hub import get_demand_type_roles_map
from website.services.media_planning import apply_template_to_event
from website.services.media_publicity import local_input, publications
from website.services.paid_traffic.access import allowed


class PublicityFixture:
    @classmethod
    def setUpTestData(cls):
        cls.ministry = Ministry.objects.get(code='midia_externa')
        cls.team = MediaSubTeam.objects.get(ministry=cls.ministry, permission_group__isnull=False)
        cls.leader = cls.member('Liderança', role='leader')
        cls.secretary = cls.member('Secretaria')
        cls.producer = cls.member('Produção')
        cls.participation = MediaSubTeamMembership.objects.create(sub_team=cls.team, member=cls.secretary.member)
        production_team = MediaSubTeam.objects.create(ministry=cls.ministry, name='Design')
        MediaSubTeamMembership.objects.create(sub_team=production_team, member=cls.secretary.member)
        cls.event = Event.objects.create(
            title='Conferência da Igreja', event_date=date(2026, 12, 20),
            display_start=date(2026, 12, 10), display_end=date(2026, 12, 20),
        )
        cls.content = MediaContent.objects.create(
            event=cls.event, title='Arte da conferência', content_type='artwork',
            publication_date=timezone.now() + timedelta(days=1), due_date=timezone.now() + timedelta(days=2),
        )
        cls.task = MediaTask.objects.create(content=cls.content, title='Design', assigned_to=cls.producer)
        cls.second_task = MediaTask.objects.create(content=cls.content, title='Editor', assigned_to=cls.producer)
        cls.feed = MediaDeliveryRequirement.objects.create(task=cls.task, format='feed', label='Feed')
        cls.story = MediaDeliveryRequirement.objects.create(task=cls.second_task, format='story', label='Story')
        cls.asset = ContentFile.objects.create(
            file='contents/fixture.png', original_name='arte.png', size=40, mime_type='image/png', ready=True,
        )

    @classmethod
    def member(cls, name, role='member'):
        user = User.objects.create_user(uuid.uuid4().hex + '@example.test', password='test-password')
        member = Member.objects.create(name=name, user=user)
        MinistryMembership.objects.create(ministry=cls.ministry, member=member, role=role)
        return user

    def create(self, requirement=None, scheduled_at=None, request_id=None, **kwargs):
        response = self.client.post(reverse('media_publicity_publication_create'), {
            'requirement': (requirement or self.feed).pk,
            'scheduled_at': scheduled_at or local_input(timezone.now() + timedelta(days=1)),
            'channel': 'instagram', 'responsible_id': self.secretary.pk,
            'request_id': request_id or uuid.uuid4(), 'caption': 'Confira a programação!', **kwargs,
        })
        self.assertEqual(response.status_code, 200, response.content)
        return MediaPublication.objects.get(pk=response.json()['id'])

    def approve(self):
        delivery = content_deliveries.deliver(self.feed, self.asset, self.producer, uuid.uuid4())
        delivery_reviews.decide_review(
            self.task.pk, self.leader, self.feed.pk, 'approved', '', delivery_reviews.review_token(self.task),
        )
        return delivery


class MediaPublicityTests(PublicityFixture, TestCase):
    def setUp(self):
        self.client.force_login(self.secretary)
        self.planning_url = reverse('media_publicity_planning')
        self.demand_url = reverse('media_publicity_demand', args=[self.content.pk])

    def change(self, publication, action, **values):
        response = self.client.post(reverse('media_publicity_publication', args=[publication.pk]), {
            'action': action, 'revision': publication.revision, **values,
        })
        publication.refresh_from_db()
        return response

    def test_migrated_team_grants_access_without_leadership_and_by_permission(self):
        self.team.name = 'Coordenação de divulgação'
        self.team.save(update_fields=['name'])
        self.assertContains(self.client.get(reverse('member_dashboard')), reverse('media_secretariat'))
        self.assertContains(self.client.get(reverse('media_secretariat')), 'Calendário de Divulgação')
        self.assertEqual(self.client.get(reverse('media_schedule_list')).status_code, 200)
        self.assertFalse(allowed(self.secretary))
        self.assertRedirects(
            self.client.post(reverse('media_task_update', args=[self.task.pk]), {'status': 'completed'}),
            reverse('member_dashboard'), fetch_redirect_response=False,
        )
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, 'pending')
        self.assertRedirects(
            self.client.get(reverse('media_delivery_review', args=[self.task.pk])),
            reverse('member_dashboard'), fetch_redirect_response=False,
        )

        self.participation.is_active = False
        self.participation.save(update_fields=['is_active'])
        self.assertEqual(self.client.get(self.planning_url).status_code, 403)
        self.client.force_login(self.leader)
        self.assertEqual(self.client.get(self.planning_url).status_code, 200)

    def test_eligibility_filters_multiplicity_and_planning_exemptions(self):
        MediaContent.objects.create(title='Organização interna', content_type='coordination')
        internal = MediaTask.objects.create(content=self.content, title='Arquivo interno', publicity_delivery=False)
        MediaDeliveryRequirement.objects.create(task=internal, format='other', label='Referências internas')
        filters = {'q': 'conferência', 'event': self.event.pk, 'content_type': 'artwork',
                   'production': 'pending', 'planning': 'pending',
                   'period_from': '2020-01-01', 'period_to': '2099-12-31'}
        response = self.client.get(self.planning_url, filters)
        self.assertContains(response, self.content.title)
        self.assertNotContains(response, 'Organização interna')
        response = self.client.get(self.demand_url)
        self.assertContains(response, 'Story')
        self.assertNotContains(response, 'Referências internas')
        request_id = uuid.uuid4()
        first = self.create(request_id=request_id)
        self.assertEqual(self.create(request_id=request_id).pk, first.pk)
        second = self.create()
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(MediaPublication.objects.count(), 2)
        self.assertContains(self.client.get(self.planning_url, {'planning': 'partial'}), self.content.title)
        self.assertRedirects(
            self.client.post(self.demand_url, {'action': 'skip', 'requirement': self.story.pk}),
            self.demand_url,
        )
        self.assertContains(self.client.get(self.planning_url, {'planning': 'planned'}), self.content.title)
        self.client.post(self.demand_url, {'action': 'skip'})
        self.content.refresh_from_db()
        self.assertFalse(self.content.publicity_not_required)

    def test_content_without_formats_is_available_for_planning(self):
        content = MediaContent.objects.create(title='Arte sem formato', content_type='artwork')
        response = self.client.get(self.planning_url)
        self.assertContains(response, content.title)
        response = self.client.get(reverse('media_publicity_demand', args=[content.pk]))
        self.assertContains(response, 'Nenhuma entrega publicável configurada')
        self.assertFalse(MediaDeliveryRequirement.objects.filter(task__content=content).exists())

    def test_calendar_ranges_filters_and_conflict_alerts(self):
        scheduled_at = local_input(timezone.now() + timedelta(days=1))
        first = self.create(scheduled_at=scheduled_at)
        self.create(scheduled_at=scheduled_at, channel='whatsapp')
        api = reverse('media_publicity_calendar_data')
        response = self.client.get(api, {
            'start': scheduled_at[:10], 'end': (date.fromisoformat(scheduled_at[:10]) + timedelta(days=1)).isoformat(),
            'format': 'feed', 'channel': 'instagram', 'event': self.event.pk, 'responsible': self.secretary.pk,
            'status': 'waiting', 'metrics': '1',
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([event['id'] for event in response.json()['events']], [first.pk])
        self.assertEqual(response.json()['counts']['waiting'], 1)
        self.assertEqual(response.json()['counts']['pending'], 1)
        self.assertEqual(self.client.get(api, {'start': '2026-01-01', 'end': '2026-05-01'}).status_code, 400)
        warnings = self.client.get(reverse('media_publicity_warnings'), {
            'requirement': self.feed.pk, 'channel': 'instagram', 'scheduled_at': scheduled_at,
        }).json()['warnings']
        self.assertEqual(len(warnings), 2)
        self.assertIn('mesmo canal', warnings[1])
        self.assertContains(self.client.get(reverse('media_publicity_calendar')), 'Publicações atrasadas')

    def test_approval_reuse_withdrawal_and_manual_confirmation_history(self):
        first = self.create()
        overdue = self.create(scheduled_at=local_input(timezone.now() - timedelta(days=1)))
        story = self.create(requirement=self.story)
        file_url = reverse('media_publicity_file', args=[first.pk])
        self.assertEqual(publications().get(pk=overdue.pk).display_status, 'overdue')
        self.assertIsNone(publications().get(pk=overdue.pk).available_delivery_id)
        self.assertEqual(self.client.get(file_url).status_code, 404)
        self.assertEqual(self.change(first, 'confirmed').status_code, 400)
        delivery = self.approve()
        self.assertEqual(publications().get(pk=first.pk).display_status, 'scheduled')
        self.assertIsNone(publications().get(pk=story.pk).available_delivery_id)
        self.assertEqual(publications().get(pk=overdue.pk).available_delivery_id, delivery.pk)
        storage = Mock(spec=FileSystemStorage)
        storage.open.return_value = BytesIO(b'conteudo aprovado')
        with patch.object(ContentFile, 'storage', new_callable=PropertyMock, return_value=storage):
            download = self.client.get(file_url)
            self.assertEqual(download.status_code, 200)
            self.assertIn('attachment', download['Content-Disposition'])
            self.assertEqual(b''.join(download.streaming_content), b'conteudo aprovado')
        self.assertEqual(self.change(first, 'confirmed').status_code, 200)
        self.assertEqual(first.confirmed_by, self.secretary)
        self.assertEqual(first.confirmed_delivery, delivery)
        self.assertEqual(first.changes.get(action='confirmed').after['scheduled_at'], first.scheduled_at.isoformat())
        content_deliveries.withdraw_delivery(self.feed, self.producer, delivery.pk)
        self.assertEqual(publications().get(pk=first.pk).display_status, 'published')
        self.assertIsNone(publications().get(pk=overdue.pk).available_delivery_id)
        self.assertEqual(self.change(first, 'reopened').status_code, 403)
        self.client.force_login(self.leader)
        self.assertEqual(self.change(first, 'reopened').status_code, 200)
        self.assertEqual(first.changes.get(action='reopened').before['delivery'], delivery.pk)
        self.assertEqual(self.client.get(file_url).status_code, 404)

    def test_reschedule_edits_cancellation_and_revision(self):
        publication = self.create()
        initial = publication.scheduled_at
        values = {'channel': 'whatsapp', 'scheduled_at': local_input(initial + timedelta(days=3)),
                  'responsible_id': self.producer.pk, 'caption': 'Nova legenda', 'notes': 'Aviso interno'}
        stale = publication.revision
        self.assertEqual(self.change(publication, 'edited', **values).status_code, 200)
        self.assertEqual(publication.original_scheduled_at, initial)
        revision = publication.changes.get(action='rescheduled')
        self.assertEqual(revision.before['scheduled_at'], initial.isoformat())
        self.assertEqual(revision.before['responsible'], self.secretary.pk)
        self.assertEqual(revision.after['responsible'], self.producer.pk)
        url = reverse('media_publicity_publication', args=[publication.pk])
        self.assertContains(self.client.get(url), 'Horário anterior')
        self.assertEqual(self.client.post(url, {'action': 'cancelled', 'revision': stale}).status_code, 400)
        self.assertEqual(self.change(publication, 'cancelled').status_code, 200)
        self.assertEqual(publications().get(pk=publication.pk).display_status, 'cancelled')
        self.assertEqual(publication.changes.get(action='cancelled').actor, self.secretary)

    def test_request_additional_format_and_process_using_existing_delivery(self):
        self.client.post(self.demand_url, {'action': 'request_format', 'format': 'telao', 'notes': 'Entrada do evento'})
        entry = MediaFormatRequest.objects.get(content=self.content)
        action_url = reverse('media_publicity_format_review', args=[entry.pk])
        self.assertEqual(self.client.post(action_url, {'decision': 'accepted', 'task': self.task.pk}).status_code, 403)
        self.assertFalse(self.task.delivery_requirements.filter(format='telao').exists())
        self.client.force_login(self.leader)
        response = self.client.get(reverse('media_demand_detail_page', args=[self.content.pk]))
        self.assertContains(response, 'solicitação de formato')
        self.assertEqual(self.client.post(action_url, {'decision': 'accepted', 'task': self.task.pk}).status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.status, 'accepted')
        self.assertEqual(entry.requirement.task, self.task)
        self.assertTrue(entry.requirement.required)
        self.assertContains(self.client.get(self.demand_url), 'Telão')

    def test_preserves_legacy_steps_and_archive_without_losing_publications(self):
        legacy = MediaTask.objects.create(content=self.content, title='Publicador')
        roles = get_demand_type_roles_map()
        self.assertEqual(roles['artwork'], ['Designer'])
        self.assertEqual(roles['video'], ['Filmmaker', 'Editor'])
        self.assertTrue(MediaTask.objects.filter(pk=legacy.pk).exists())
        publication = self.create()
        self.content.delete()
        self.assertTrue(MediaPublication.objects.filter(pk=publication.pk).exists())
        self.assertIsNone(publications().get(pk=publication.pk).available_delivery_id)

    def test_template_suggests_publication_and_only_generates_production_steps(self):
        event_type = MediaEventType.objects.create(name='Mostra audiovisual')
        self.event.event_type = event_type
        self.event.save()
        template = MediaPlanningTemplate.objects.create(event_type=event_type, name='Mostra')
        item = MediaPlanningTemplateItem.objects.create(
            template=template, title='Chamada', content_type='video', publication_offset_days=-1,
        )
        for title in ('Gravação', 'Edição', 'Revisão', 'Publicador'):
            MediaPlanningTemplateItemStep.objects.create(template_item=item, title=title)
        content, = apply_template_to_event(self.event, [item])
        self.assertEqual(list(content.tasks.values_list('title', flat=True)), ['Gravação', 'Edição'])
        self.assertTrue(content.publication_date_auto)
        self.assertIsNotNone(content.publication_date)
        self.assertEqual(item.steps.count(), 4)

    def test_outsider_cannot_access_calendar_publications_or_files(self):
        publication = self.create()
        self.client.force_login(self.producer)
        for route, args in (
            ('media_publicity_calendar_data', []), ('media_publicity_publication', [publication.pk]),
            ('media_publicity_file', [publication.pk]),
        ):
            self.assertEqual(self.client.get(reverse(route, args=args)).status_code, 403)
        self.assertEqual(self.change(publication, 'cancelled').status_code, 403)
