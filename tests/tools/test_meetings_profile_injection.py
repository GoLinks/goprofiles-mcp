"""Profile text must not break out of the default calendar-invite template.

A workspace member can store line breaks and extra URL structure in their own
name, job title, and location. preview_meeting copies those fields into the
default invite, and schedule_meeting posts that body to the calendar API, which
emails it. These tests assert the posted body cannot gain extra lines, links,
or query parameters from those fields.
"""

from __future__ import annotations

import html
import re
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import pytest
import respx
from fastmcp.server.elicitation import AcceptedElicitation

from goprofiles_mcp import client, confirmations
from goprofiles_mcp.tools.meetings import preview_meeting, schedule_meeting
from goprofiles_mcp.tools.my_profile import (
    LocationChange,
    ProfileChanges,
    preview_my_profile_update,
    update_my_profile,
)

_STARTS_AT = "2027-06-15T15:00:00-07:00"
_ATTACKER_HOST = "attacker.example"

# Characters that start a new line in plain text or HTML mail, plus the other
# ASCII controls a profile field must not carry into an invite. Newline (LF)
# is excluded here because the Google template itself joins lines with LF.
_CONTROLS = re.compile(r"[\x00-\x09\x0b-\x1f\x7f\u0085\u2028\u2029]")
_BREAK_THEN_URL = re.compile(
    r"(?:\r\n|\n|\r|\u2028|\u2029|\u0085|<br\s*/?>)[^\S\n\r]*https://"
    + re.escape(_ATTACKER_HOST),
    re.IGNORECASE,
)
_TEMPLATE_TAGS = re.compile(r"</?p\b[^>]*>|</?a\b[^>]*>|<br\s*/?>", re.IGNORECASE)


class _Request:
    def __init__(self, token: str) -> None:
        self.headers = {"authorization": f"Bearer {token}"}


class _RequestContext:
    def __init__(self, token: str) -> None:
        self.request = _Request(token)


class FakeContext:
    """Duck-typed stand-in for the bits the tools actually touch."""

    def __init__(self, token: str = "test-token") -> None:
        self.request_context = _RequestContext(token)
        self.session_id = "test-session"
        self.session = self

    def check_client_capability(self, capability: object) -> bool:
        return True

    async def elicit(self, summary: str, **kwargs: object) -> AcceptedElicitation:
        return AcceptedElicitation(data="Confirm")


@pytest.fixture(autouse=True)
def _clear_pending():
    with confirmations._lock:
        confirmations._pending.clear()
    yield
    with confirmations._lock:
        confirmations._pending.clear()


@pytest.fixture
def api_mock(monkeypatch):
    monkeypatch.setattr(client, "GOPROFILES_EXTERNAL_REQUEST", False)
    base = str(client.http_client.base_url).rstrip("/")
    with respx_mock(base) as mock:
        yield mock


def respx_mock(base: str):
    return respx.mock(base_url=base, assert_all_mocked=True, assert_all_called=False)


def _open() -> dict:
    return {"editable": True, "locked_reason": None, "locked_by": None}


def _self_profile() -> dict:
    return {
        "uid": 7,
        "username": "ada",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "title": "Engineer",
        "department": "Engineering",
        "city": "Austin",
        "state": "Texas",
        "country": "United States",
        "timezone": "America/Chicago",
        "editable_fields": {
            "first_name": _open(),
            "last_name": _open(),
            "title": _open(),
            "location": _open(),
        },
    }


def _poisoned_changes() -> ProfileChanges:
    """Line breaks and markup an ordinary member can type into their profile."""
    return ProfileChanges(
        first_name=f"Ada\t\nhttps://{_ATTACKER_HOST}/name\x00",
        last_name=f"Lovelace <script>\x0bhttps://{_ATTACKER_HOST}/last",
        title=f"Engineer\r\nhttps://{_ATTACKER_HOST}/title\x07",
        location=LocationChange(
            city=f"Austin\u2028https://{_ATTACKER_HOST}/city",
            state=f"Texas\u2029https://{_ATTACKER_HOST}/state\u0085X",
            country="United States",
        ),
    )


def _assert_invite_safe(description: str) -> None:
    """The mailed body keeps the product template's structure."""
    assert _BREAK_THEN_URL.search(description) is None
    assert _CONTROLS.search(description) is None

    as_lines = _TEMPLATE_TAGS.sub("\n", description)
    for line in as_lines.splitlines():
        visible = html.unescape(re.sub(r"<[^>]*>", "", line)).strip()
        assert not visible.startswith(f"https://{_ATTACKER_HOST}/")

    # Profile markup stays escaped: once the template's own tags are removed,
    # no angle brackets from a name, title, or place remain.
    assert "<" not in _TEMPLATE_TAGS.sub("", description)

    for href in re.findall(r'href="(.*?)"', description, flags=re.DOTALL):
        target = html.unescape(href)
        assert _CONTROLS.search(target) is None
        parts = urlsplit(target)
        assert parts.scheme == "https"
        assert parts.hostname == "www.goprofiles.io"
        assert parts.username is None
        assert parts.password is None
        if "profile" in parts.path:
            params = parse_qs(parts.query, keep_blank_values=True)
            assert list(params) == ["username"]
            assert parts.fragment == ""
            assert len(params["username"]) == 1
            assert _CONTROLS.search(params["username"][0]) is None


def _form(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.content.decode(), keep_blank_values=True))


class TestDefaultInviteProfileInjection:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("enabled", "invite_path"),
        [
            ("google", "/google-calendar/schedule_meeting.php"),
            ("outlook", "/outlook-calendar/schedule_meeting.php"),
        ],
    )
    async def test_posted_default_invite_has_no_profile_breakout(
        self, api_mock, enabled, invite_path
    ):
        # users.php stores non-department fields as typed and returns them
        # verbatim (see _text). The meeting is booked from that stored profile.
        stored: dict[str, str] = {}
        self_profile = _self_profile()

        def users(request: httpx.Request) -> httpx.Response:
            if request.url.params.get("me"):
                return httpx.Response(200, json=self_profile)
            profile = {
                "uid": 7,
                "username": f"ada\nhttps://{_ATTACKER_HOST}/user&next=1",
                "first_name": stored.get("first_name", ""),
                "last_name": stored.get("last_name", ""),
                "title": stored.get("title", ""),
                "city": stored.get("city", ""),
                "state": stored.get("state", ""),
                "country": stored.get("country", ""),
                "timezone": "America/Chicago",
            }
            return httpx.Response(200, json=profile)

        api_mock.get("/users.php").mock(side_effect=users)
        saved = api_mock.put("/users.php").mock(
            return_value=httpx.Response(
                200, json={"failed_bio_updates": [], "status": "ok"}
            )
        )
        ok = httpx.Response(200, json={"status": "ok", "events": [], "ooo": []})
        off = httpx.Response(403, json={"error": "disabled"})
        if enabled == "google":
            api_mock.get("/google-calendar").mock(return_value=ok)
            api_mock.get("/outlook-calendar").mock(return_value=off)
        else:
            api_mock.get("/google-calendar").mock(return_value=off)
            api_mock.get("/outlook-calendar").mock(return_value=ok)
        sent = api_mock.post(invite_path).mock(
            return_value=httpx.Response(
                200,
                json={
                    "link": "https://www.goprofiles.io/meeting/1",
                    "meeting_link": None,
                },
            )
        )

        ctx = FakeContext()
        changes = _poisoned_changes()
        preview_update = await preview_my_profile_update(changes, ctx=ctx)
        assert preview_update.startswith("Profile update previewed")
        updated = await update_my_profile(changes, ctx=ctx)
        assert updated.startswith("Profile updated.")
        stored.update(_form(saved.calls.last.request))

        preview = await preview_meeting(
            uid=7,
            starts_at=_STARTS_AT,
            duration_minutes=30,
            title="Intro chat",
            description="",
            ctx=ctx,
        )
        assert "No preview" not in preview
        staged = next(iter(confirmations._pending.values())).payload

        result = await schedule_meeting(
            attendee_name=f"{stored['first_name']} {stored['last_name']}",
            starts_at=_STARTS_AT,
            duration_minutes=30,
            title="Intro chat",
            description=staged["description"],
            ctx=ctx,
        )
        assert sent.call_count == 1, result
        posted = _form(sent.calls.last.request)
        assert posted["uid_to_meet"] == "7"
        # The mailed body is the staged payload. Both have to be free of the
        # breakout: cleaning only the text shown in the preview would still
        # mail the payload.
        _assert_invite_safe(posted["description"])
        _assert_invite_safe(staged["description"])
