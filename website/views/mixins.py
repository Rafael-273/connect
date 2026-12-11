from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.db.models import Q
from django.shortcuts import redirect

from ..models.ministry_membership import MinistryMembership


def is_worship_member(member):
    return bool(member) and MinistryMembership.objects.filter(
        Q(ministry__code='louvor') | Q(ministry__name__iexact='Louvor'),
        member=member, ministry__is_active=True, ministry__deleted__isnull=True,
        is_active=True, deleted__isnull=True,
    ).exists()


class StaffRequiredMixin(UserPassesTestMixin):
    """Mixin that requires user to be staff or admin."""

    def test_func(self):
        return self.request.user.is_staff or getattr(self.request.user, 'user_type', None) == 'admin'

    def handle_no_permission(self):
        messages.error(self.request, 'Você não tem permissão para acessar esta página.')
        # Do not send an unauthorized user back to the protected dashboard,
        # otherwise `/admin-panel/` redirects to itself indefinitely.
        return redirect('redirect_after_login')


class MemberRequiredMixin(LoginRequiredMixin):
    """Mixin that requires user to have an associated Member profile."""
    login_url = 'member_login'
    member = None

    def dispatch(self, request, *args, **kwargs):
        # LoginRequiredMixin handles unauthenticated users first
        if not request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)

        if not hasattr(request.user, 'member'):
            if request.user.is_superuser:
                return redirect('admin_dashboard')
            from django.contrib.auth import logout
            messages.error(request, 'Você precisa estar cadastrado como membro para acessar esta área.')
            logout(request)
            return redirect('member_login')

        self.member = request.user.member
        return super().dispatch(request, *args, **kwargs)


class ProsperarRequiredMixin(LoginRequiredMixin):
    """Mixin that requires user to have an associated Prosperar company."""

    login_url = 'prosperar_login'
    company = None

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)

        company = getattr(request.user, 'prosperar_company', None)
        if company is None:
            if request.user.is_superuser:
                return redirect('admin_dashboard')
            from django.contrib.auth import logout
            messages.error(request, 'Voce precisa ter uma empresa cadastrada no Prosperar para acessar esta area.')
            logout(request)
            return redirect('prosperar_login')

        self.company = company
        return super().dispatch(request, *args, **kwargs)


class ApproverRequiredMixin(MemberRequiredMixin):
    """Mixin that requires user to be a word-of-knowledge approver or staff."""

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        if hasattr(self, 'member') and self.member:
            if not self.member.is_approver and not request.user.is_staff:
                messages.error(request, 'Você não tem permissão para aprovar palavras.')
                return redirect('admin_dashboard')
        return response


class AdminRequiredMixin(UserPassesTestMixin):
    """Mixin that requires user to have admin panel access (has_admin_access)."""

    def test_func(self):
        return self.request.user.has_admin_access()

    def handle_no_permission(self):
        messages.error(self.request, 'Você não tem permissão para acessar esta página.')
        # The admin dashboard uses this mixin too, so redirecting to it would
        # create a loop for authenticated users without admin access.
        return redirect('redirect_after_login')


class ModulePermissionMixin(UserPassesTestMixin):
    """Mixin that checks module-specific permissions via has_module_permission."""
    module_name = None

    def test_func(self):
        user = self.request.user
        return user.is_superuser or user.has_module_permission(self.module_name)

    def handle_no_permission(self):
        messages.error(self.request, 'Você não tem permissão para acessar este módulo.')
        return redirect('admin_dashboard')


class ConsolidationPermissionMixin(UserPassesTestMixin):
    """Mixin for consolidation admin/template/report views."""

    def test_func(self):
        user = self.request.user
        return user.is_superuser or getattr(user, 'user_type', None) in ('admin', 'consolidation')

    def handle_no_permission(self):
        messages.error(self.request, 'Você não tem permissão para acessar esta página.')
        return redirect('admin_dashboard')


class MinistrationContextMixin:
    """Mixin that adds ministration membership flag to context."""

    def get_ministration_status(self, member):
        return MinistryMembership.objects.filter(
            member=member,
            ministry__name__icontains='ministração',
            is_active=True,
        ).exists()

    def get_media_status(self, member):
        return MinistryMembership.objects.filter(
            member=member,
            ministry__name__iexact='Mídia Externa',
            is_active=True,
        ).exists()

    def get_media_leader_status(self, member):
        return MinistryMembership.objects.filter(
            member=member,
            ministry__code='midia_externa',
            ministry__is_active=True,
            is_active=True,
            role='leader',
        ).exists()

    def get_worship_status(self, member):
        return is_worship_member(member)


class WorshipMemberRequiredMixin(MemberRequiredMixin):
    """Restrict the repertoire to active members of the Louvor ministry."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)

        member = getattr(request.user, 'member', None)
        allowed = is_worship_member(member)
        if not allowed:
            messages.error(request, 'Acesso exclusivo ao Ministério de Louvor.')
            return redirect('member_dashboard')
        return super().dispatch(request, *args, **kwargs)
class ExternalMediaRequiredMixin(MemberRequiredMixin):
    """Restrict the media workspace to its ministry (and superusers)."""

    ministry_code = 'midia_externa'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)
        if not hasattr(request.user, 'member'):
            messages.error(request, 'Você precisa estar cadastrado como membro para acessar esta área.')
            return redirect('member_dashboard')
        self.member = request.user.member
        allowed = MinistryMembership.objects.filter(
            member=self.member,
            ministry__code=self.ministry_code,
            ministry__is_active=True,
            is_active=True,
        ).exists()
        if not allowed:
            messages.error(request, 'Acesso exclusivo ao Ministério de Mídia Externa.')
            return redirect('member_dashboard')
        return super(MemberRequiredMixin, self).dispatch(request, *args, **kwargs)
