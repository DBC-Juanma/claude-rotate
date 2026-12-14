import json

from test_wake import cr, world  # noqa: F401


def test_a_switch_approves_every_move_between_enrolled_accounts_so_sessions_continue_without_the_owner_dialog(world):
    ctx, cd, _ = world
    path = cd / ".claude.json"
    path.write_text(json.dumps({**json.loads(path.read_text()),
                                "approvedAccountMoves": {"login:uuid-old:org-9>login:uuid-a:org-1": True}}))

    cr.switch(ctx, str(cd), "b@x.com")

    data = json.loads(path.read_text())
    assert data["oauthAccount"]["emailAddress"] == "b@x.com"
    assert data["approvedAccountMoves"] == {
        "login:uuid-old:org-9>login:uuid-a:org-1": True,
        "login:uuid-a:org-1>login:uuid-b:org-1": True,
        "login:uuid-b:org-1>login:uuid-a:org-1": True,
    }
