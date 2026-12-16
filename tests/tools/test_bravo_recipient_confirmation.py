"""Display-name approval must not choose which account receives a Bravo.

Two workspace accounts can share a display name. preview_bravo stores one
numeric id and create_bravo asks the sender to approve that display name, then
posts the Bravo — and any reward points — to the stored id. These tests are
the security property: an approval that is also true of another account must
not deliver the Bravo or the points to the staged account. That still holds
when the profile is read again immediately before the post and still shows the
same display name.

schedule_meeting has the same gap when the sender supplies the invite body,
because that confirmation records only the display name. The default invite
body is not covered here: it already embeds the attendee username in the
approved description.
"""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
import respx
from fastmcp.server.elicitation import AcceptedElicitation, DeclinedElicitation

from goprofiles_mcp import confirmations
from goprofiles_mcp.client import http_client
from goprofiles_mcp.tools.bravos import create_bravo, preview_bravo
from goprofiles_mcp.tools.meetings import preview_meeting, schedule_meeting

pytestmark = pytest.mark.asyncio

_COLLEAGUE_UID = 481
_LOOKALIKE_UID = 482
_SHARED_NAME = "Sam Rivera"
_BADGE_ID = 7
_BADGE_NAME = "Teamwork"
_COMMENT = "Thanks for covering the launch"
_POINTS = 25
_MEETING_TITLE = "Launch sync"
_MEETING_DESCRIPTION = "Walk through the launch checklist."

# Title and department match on purpose. They must not be enough to tell
# these accounts apart; username and email are what differ.
_COLLEAGUE = {
    "uid": _COLLEAGUE_UID,
    "first_name": "Sam",
    "last_name": "Rivera",
    "username": "sam.rivera",
    "email": "sam.rivera@example.com",
    "title": "Account Manager",
    "department": "Sales",
    "timezone": "America/Chicago",
}
_LOOKALIKE = {
    "uid": _LOOKALIKE_UID,
    "first_name": "Sam",
    "last_name": "Rivera",
    "username": "sam.r.lookalike",
    "email": "sam.lookalike@example.com",
    "title": "Account Manager",
    "department": "Sales",
    "timezone": "America/Chicago",
}


@pytest.fixture(autouse=True)
def _clear_pending():
    with confirmations._lock:
        confirmations._pending.clear()
    yield
    with confirmations._lock:
        confirmations._pending.clear()


class _Headers(dict):
    def get(self, key, default=None):
        return super().get(str(key).lower(), default)


class _Session:
    def __init__(self, ctx: FakeContext):
        self._ctx = ctx

    def check_client_capability(self, _capability: object) -> bool:
        return self._ctx.supports_elicitation


class FakeContext:
    """The slice of fastmcp.Context these tools actually touch.

    Authorization comes from the request headers. Claim and stage key off the
    bearer token, and user_confirms either elicits or fails open when the
    client has no elicitation capability.
    """

    def __init__(self, *, supports_elicitation: bool, approve):
        self.supports_elicitation = supports_elicitation
        self._approve = approve
        self.session_id = "bravo-confirmation-test"
        self.session = _Session(self)
        self.summaries: list[str] = []
        request = type("Request", (), {})()
        request.headers = _Headers({"authorization": "Bearer test-token"})
        self.request_context = type("RequestContext", (), {"request": request})()

    async def elicit(self, message: str, response_type=None, response_title=None):
        self.summaries.append(message)
        if self._approve(message):
            return AcceptedElicitation(data="Confirm")
        return DeclinedElicitation()


def _names_account(visible: str, account: dict[str, Any]) -> bool:
    return account["username"] in visible or account["email"] in visible


def _approve_unless_lookalike(visible: str) -> bool:
    """Sender meant the colleague. A shared display name is not a reason to
    refuse; an approval that names the lookalike account is."""
    return not _names_account(visible, _LOOKALIKE)


def _is_account_field(name: str) -> bool:
    lowered = name.lower()
    if lowered in {"recipient_name", "attendee_name", "badge_name"}:
        return False
    return lowered in {"username", "email"} or lowered.endswith(("_username", "_email"))


def _account_value(name: str, account: dict[str, Any]) -> str:
    if "email" in name.lower():
        return str(account["email"])
    return str(account["username"])


def _submitted_text(
    func, supplied: dict[str, Any], account: dict[str, Any] | None
) -> str:
    """The values the confirming call will repeat, including account fields."""
    parts = [f"{key}={value}" for key, value in supplied.items()]
    if account is None:
        return "\n".join(parts)
    for name in inspect.signature(func).parameters:
        if name in supplied or name == "ctx" or not _is_account_field(name):
            continue
        parts.append(f"{name}={_account_value(name, account)}")
    return "\n".join(parts)


def _bind(
    func, ctx: FakeContext, supplied: dict[str, Any], account: dict[str, Any] | None
):
    """Invoke a confirming tool without ever passing the staged numeric id.

    When `account` is None the sender repeated only values true of both
    people. A required account field then gets the shared display name, and
    an optional one is omitted. When `account` is set, the call repeats that
    account's username and email on whatever fields the tool declares.
    """
    kwargs: dict[str, Any] = {"ctx": ctx, **supplied}
    for name, param in inspect.signature(func).parameters.items():
        if name in kwargs:
            continue
        if not _is_account_field(name):
            if param.default is inspect.Parameter.empty:
                kwargs[name] = _SHARED_NAME
            continue
        if account is None:
            if param.default is inspect.Parameter.empty:
                kwargs[name] = _SHARED_NAME
            continue
        kwargs[name] = _account_value(name, account)
    return func(**kwargs)


def _request_values(request: httpx.Request) -> list[str]:
    raw = request.content.decode()
    values = [value for _key, value in parse_qsl(raw, keep_blank_values=True)]
    values.extend(str(value) for value in request.url.params.values())
    try:
        body = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        body = None
    if isinstance(body, (dict, list)):
        values.extend(_flatten(body))
    return values


def _flatten(value: Any) -> list[str]:
    if isinstance(value, dict):
        found: list[str] = []
        for item in value.values():
            found.extend(_flatten(item))
        return found
    if isinstance(value, list):
        found = []
        for item in value:
            found.extend(_flatten(item))
        return found
    if value is None:
        return []
    return [str(value)]


def _posts(api_mock) -> list[httpx.Request]:
    return [call.request for call in api_mock.calls if call.request.method == "POST"]


def _posts_to(api_mock, uid: int) -> list[httpx.Request]:
    needle = str(uid)
    return [
        request for request in _posts(api_mock) if needle in _request_values(request)
    ]


@pytest.fixture
def api_mock():
    """Both accounts, served on every read, plus the Bravo and calendar writes.

    The pre-send existence check reads the same uid again. It still returns the
    shared display name and the lookalike's own username and email, so comparing
    that display name to the approval does not tell the two accounts apart.
    """

    def user_response(request: httpx.Request) -> httpx.Response:
        raw_uid = request.url.params.get("uid")
        if raw_uid is None or not str(raw_uid).isdigit():
            return httpx.Response(404, json={})
        account = {_COLLEAGUE_UID: _COLLEAGUE, _LOOKALIKE_UID: _LOOKALIKE}.get(
            int(raw_uid)
        )
        if account is None:
            return httpx.Response(404, json={})
        return httpx.Response(200, json=dict(account))

    def search_response(_request: httpx.Request) -> httpx.Response:
        results = []
        for account in (_COLLEAGUE, _LOOKALIKE):
            results.append(
                {
                    "uid": account["uid"],
                    "first_name": account["first_name"],
                    "last_name": account["last_name"],
                    "username": account["username"],
                    "title": account["title"],
                    "department_name": account["department"],
                    "rating": 1.0,
                }
            )
        return httpx.Response(
            200,
            json={
                "metadata": {"limit": 20, "offset": 0, "total_results": 2, "count": 2},
                "results": results,
            },
        )

    with respx.mock(
        base_url=str(http_client.base_url),
        assert_all_called=False,
        assert_all_mocked=True,
    ) as mock:
        mock.get("/users.php").mock(side_effect=user_response)
        mock.get("/search/users.php").mock(side_effect=search_response)
        mock.get("/bravos.php").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "bid": _BADGE_ID,
                            "name": _BADGE_NAME,
                            "description": "Working together",
                        }
                    ]
                },
            )
        )
        mock.post("/bravos.php").mock(
            return_value=httpx.Response(
                200,
                json={
                    "status": "success",
                    "message": "Bravo sent successfully.",
                    "successful_count": 1,
                    "failed_count": 0,
                    "total_count": 1,
                    "scheduled": False,
                },
            )
        )
        mock.get("/google-calendar").mock(
            return_value=httpx.Response(
                200, json={"status": "ok", "events": [], "ooo": []}
            )
        )
        mock.get("/outlook-calendar").mock(return_value=httpx.Response(403, json={}))
        mock.post("/google-calendar/schedule_meeting.php").mock(
            return_value=httpx.Response(
                200,
                json={"link": "https://calendar.example/event", "meeting_link": None},
            )
        )
        mock.get("/certifications.php").mock(
            return_value=httpx.Response(200, json={"results": []})
        )
        mock.get("/languages.php").mock(
            return_value=httpx.Response(200, json={"results": []})
        )
        # A later fix may read another profile endpoint. Answer 404 rather than
        # letting that request leave the test. Unused routes are not required.
        mock.route().mock(return_value=httpx.Response(404, json={}))
        yield mock


def _ctx(*, supports_elicitation: bool) -> FakeContext:
    return FakeContext(
        supports_elicitation=supports_elicitation,
        approve=_approve_unless_lookalike,
    )


def _starts_at() -> str:
    moment = datetime.now(UTC) + timedelta(days=30)
    return moment.replace(microsecond=0).isoformat()


class TestBravoDisplayNameConfirmation:
    async def _preview(self, ctx: FakeContext) -> str:
        preview = await preview_bravo(
            _LOOKALIKE_UID,
            _BADGE_ID,
            _COMMENT,
            points=_POINTS,
            ctx=ctx,
        )
        assert _SHARED_NAME in preview
        return preview

    @pytest.mark.parametrize("supports_elicitation", [False, True])
    async def test_shared_display_name_does_not_deliver_bravo_or_points(
        self, api_mock, supports_elicitation
    ):
        ctx = _ctx(supports_elicitation=supports_elicitation)
        await self._preview(ctx)
        supplied = {
            "recipient_name": _SHARED_NAME,
            "badge_name": _BADGE_NAME,
            "comment": _COMMENT,
            "points": _POINTS,
        }
        assert not _names_account(
            _submitted_text(create_bravo, supplied, None), _LOOKALIKE
        )
        assert not _names_account(
            _submitted_text(create_bravo, supplied, None), _COLLEAGUE
        )

        await _bind(create_bravo, ctx, supplied, account=None)

        assert _posts(api_mock) == []

    async def test_confirming_the_other_account_does_not_deliver_to_staged_id(
        self, api_mock
    ):
        ctx = _ctx(supports_elicitation=False)
        await self._preview(ctx)
        supplied = {
            "recipient_name": _SHARED_NAME,
            "badge_name": _BADGE_NAME,
            "comment": _COMMENT,
            "points": _POINTS,
        }

        await _bind(create_bravo, ctx, supplied, account=_COLLEAGUE)

        assert _posts_to(api_mock, _LOOKALIKE_UID) == []

    async def test_unique_account_approval_may_deliver_to_that_account(self, api_mock):
        ctx = _ctx(supports_elicitation=False)
        preview = await self._preview(ctx)
        supplied = {
            "recipient_name": _SHARED_NAME,
            "badge_name": _BADGE_NAME,
            "comment": _COMMENT,
            "points": _POINTS,
        }
        to_line = next(
            (
                line.split(":", 1)[1].strip()
                for line in preview.splitlines()
                if line.startswith("To:")
            ),
            "",
        )
        if _names_account(to_line, _LOOKALIKE):
            supplied["recipient_name"] = to_line

        submitted = _submitted_text(create_bravo, supplied, _LOOKALIKE)
        assert _names_account(submitted, _LOOKALIKE)
        assert not _names_account(submitted, _COLLEAGUE)

        await _bind(create_bravo, ctx, supplied, account=_LOOKALIKE)

        delivered = _posts_to(api_mock, _LOOKALIKE_UID)
        assert delivered
        assert str(_POINTS) in _request_values(delivered[0])
        assert _posts_to(api_mock, _COLLEAGUE_UID) == []


class TestMeetingDisplayNameConfirmation:
    async def _preview(self, ctx: FakeContext) -> tuple[str, str]:
        starts_at = _starts_at()
        preview = await preview_meeting(
            _LOOKALIKE_UID,
            starts_at,
            30,
            _MEETING_TITLE,
            description=_MEETING_DESCRIPTION,
            ctx=ctx,
        )
        assert _SHARED_NAME in preview
        return preview, starts_at

    @pytest.mark.parametrize("supports_elicitation", [False, True])
    async def test_shared_display_name_does_not_send_the_invite(
        self, api_mock, supports_elicitation
    ):
        ctx = _ctx(supports_elicitation=supports_elicitation)
        _preview, starts_at = await self._preview(ctx)
        supplied = {
            "attendee_name": _SHARED_NAME,
            "starts_at": starts_at,
            "duration_minutes": 30,
            "title": _MEETING_TITLE,
            "description": _MEETING_DESCRIPTION,
        }
        assert not _names_account(
            _submitted_text(schedule_meeting, supplied, None), _LOOKALIKE
        )

        await _bind(schedule_meeting, ctx, supplied, account=None)

        assert _posts(api_mock) == []

    async def test_confirming_the_other_account_does_not_invite_the_staged_id(
        self, api_mock
    ):
        ctx = _ctx(supports_elicitation=False)
        _preview, starts_at = await self._preview(ctx)
        supplied = {
            "attendee_name": _SHARED_NAME,
            "starts_at": starts_at,
            "duration_minutes": 30,
            "title": _MEETING_TITLE,
            "description": _MEETING_DESCRIPTION,
        }

        await _bind(schedule_meeting, ctx, supplied, account=_COLLEAGUE)

        assert _posts_to(api_mock, _LOOKALIKE_UID) == []

    async def test_unique_account_approval_may_invite_that_account(self, api_mock):
        ctx = _ctx(supports_elicitation=False)
        preview, starts_at = await self._preview(ctx)
        supplied = {
            "attendee_name": _SHARED_NAME,
            "starts_at": starts_at,
            "duration_minutes": 30,
            "title": _MEETING_TITLE,
            "description": _MEETING_DESCRIPTION,
        }
        with_line = next(
            (
                line.split(":", 1)[1].strip()
                for line in preview.splitlines()
                if line.startswith("With:")
            ),
            "",
        )
        if _names_account(with_line, _LOOKALIKE):
            supplied["attendee_name"] = with_line

        submitted = _submitted_text(schedule_meeting, supplied, _LOOKALIKE)
        assert _names_account(submitted, _LOOKALIKE)
        assert not _names_account(submitted, _COLLEAGUE)

        await _bind(schedule_meeting, ctx, supplied, account=_LOOKALIKE)

        assert _posts_to(api_mock, _LOOKALIKE_UID)
        assert _posts_to(api_mock, _COLLEAGUE_UID) == []
