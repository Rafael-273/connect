PAID_PERMISSIONS = (
    'view_paidcampaign', 'view_paid_metrics', 'add_paidcampaign', 'change_paidcampaign',
    'publish_paid_campaign', 'pause_paid_campaign', 'change_paid_budget', 'approve_paid_budget',
    'apply_paid_recommendation', 'research_paid_market', 'manage_paid_integration',
)


def allowed(user, permission='view_paidcampaign'):
    if user is None or not user.is_authenticated or not user.is_active:
        return False
    if user.has_perm(f'website.{permission}'):
        return True
    if permission not in PAID_PERMISSIONS:
        return False
    from website.services.ministry_organization import media_ministry
    from website.services.schedule_visibility import can_manage_media_schedules

    ministry = media_ministry()
    return bool(ministry and can_manage_media_schedules(user, ministry))


def any_paid_access(user):
    return any(allowed(user, permission) for permission in (
        'view_paidcampaign', 'research_paid_market', 'manage_paid_integration',
    ))
