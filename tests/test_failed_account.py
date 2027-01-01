import datetime as dt

from test_wake import NOW, cr, session, world, write_turns  # noqa: F401

ORG_REFUSED = {"type": "assistant", "isApiErrorMessage": True, "error": "oauth_org_not_allowed", "apiErrorStatus": 403,
               "apiErrorCode": "oauth_not_allowed_for_organization", "apiErrorType": "permission_error", "uuid": "u2",
               "timestamp": dt.datetime.fromtimestamp(NOW - 10, dt.timezone.utc).isoformat(),
               "message": {"model": "<synthetic>", "content": [{"type": "text", "text": (
                   "Your organization has disabled Claude subscription access for Claude Code · Use an Anthropic API "
                   "key instead, or ask your admin to enable access")}]}}


def test_an_account_its_organization_refuses_is_left_at_once_and_the_stopped_session_continues(world):
    ctx, cd, panes = world
    session(cd, 1, "s1")
    r = cr.Rotator(ctx)
    r.tick()
    write_turns(cd, "s1", ORG_REFUSED)

    r.tick()

    assert cr.current_email(str(cd)) == "b@x.com"
    assert cr.load_state(ctx)["dead"]["a@x.com"]["reason"].startswith("Your organization has disabled")
    assert "login" not in cr.load_state(ctx)["dead"]["a@x.com"]
    assert cr.load_state(ctx)["dead"]["a@x.com"]["by"] == "probe"
    assert panes.submitted == [("%1", cr.CONTINUE_TEXT)]


def test_a_session_whose_login_expired_marks_the_account_with_its_login_expired(world):
    ctx, cd, _ = world
    session(cd, 1, "s1")
    r = cr.Rotator(ctx)
    r.tick()
    write_turns(cd, "s1", {**ORG_REFUSED, "error": cr.AUTH_ERROR, "apiErrorStatus": 401, "apiErrorCode": None,
                           "apiErrorType": "authentication_error"})

    r.tick()

    assert cr.current_email(str(cd)) == "b@x.com"
    assert cr.load_state(ctx)["dead"]["a@x.com"]["login"] is True


def test_a_failed_account_stays_in_the_rotation_and_is_tried_again_once_a_renewal_works(world):
    ctx, cd, _ = world
    cr.switch(ctx, str(cd), "b@x.com")
    cr._mark_dead(ctx, "a@x.com", "Your organization has disabled Claude subscription access for Claude Code")

    assert cr.renew_due(ctx) == {}
    assert cr.next_available(ctx, "b@x.com") is None

    ctx.now = lambda: NOW + cr.RENEW_EVERY

    assert cr.renew_due(ctx) == {"a@x.com": "ok"}
    assert cr.load_config(ctx)["order"] == ["a@x.com", "b@x.com"]
    assert cr.next_available(ctx, "b@x.com") == "a@x.com"
