"""Approval text must not hide the staged write behind caller-supplied line breaks.

An honest confirmation of the same staged action is the baseline. A confirming
call that only adds line breaks still has to be treated as a different approval
when those breaks push the staged terms below the text the user is shown.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from urllib.parse import parse_qsl

import anyio
import httpx
import pytest
import respx
from fastmcp.server.context import Context
from mcp.server.lowlevel.server import request_ctx
from mcp.server.models import InitializationOptions
from mcp.server.session import ServerSession
from mcp.shared.context import RequestContext
from mcp.types import (
    ClientCapabilities,
    ElicitationCapability,
    ElicitResult,
    Implementation,
    InitializeRequestParams,
    ServerCapabilities,
)
from starlette.requests import Request

from goprofiles_mcp import confirmations
from goprofiles_mcp.client import GOPROFILES_API_URL
from goprofiles_mcp.server import mcp as mcp_app
from goprofiles_mcp.tools.bravos import create_bravo, preview_bravo
from goprofiles_mcp.tools.meetings import preview_meeting, schedule_meeting
from goprofiles_mcp.tools.my_profile import (
    ProfileChanges,
    preview_my_profile_update,
    update_my_profile,
)

# A dialog's own paragraph break is two newlines. A page of breaks is what
# pushes the following lines out of the approval the user actually sees.
_PAGE = "\n" * 40
_LINE_BREAKS = re.compile(r"(?:\r\n|[\n\r\u2028\u2029\x0b\x0c\u0085])+")

_POINTS = 640
_SEND_AT = "2027-03-01T09:00:00-07:00"
_COMMENT = "Thanks for the review."
_AGENDA = "Visible intro. redwood-agenda follows the break."
_AGENDA_MARKER = "redwood-agenda"
_DEPARTMENT = "LegalOps"
_STARTS_AT = "2027-03-01T15:00:00-07:00"


def _run_before(text: str, marker: str) -> int:
    idx = text.find(marker)
    if idx < 0:
        return len(text) + 1
    runs = [len(match.group(0)) for match in _LINE_BREAKS.finditer(text[:idx])]
    return max(runs, default=0)


def _form(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.content.decode(), keep_blank_values=True))


class _RecordingSession(ServerSession):
    """Real session up through the elicitation request; records that message."""

    def __init__(self) -> None:
        send, recv = anyio.create_memory_object_stream(8)
        super().__init__(
            recv,
            send,
            InitializationOptions(
                server_name="goprofiles-mcp-test",
                server_version="0",
                capabilities=ServerCapabilities(),
            ),
        )
        self._send = send
        self._recv = recv
        self.approval_messages: list[str] = []
        self._client_params = InitializeRequestParams(
            protocolVersion="2025-06-18",
            capabilities=ClientCapabilities(elicitation=ElicitationCapability()),
            clientInfo=Implementation(name="eliciting-client", version="0"),
        )

    async def send_request(
        self,
        request,
        result_type,
        request_read_timeout_seconds=None,
        metadata=None,
        progress_callback=None,
    ):
        # ServerSession.elicit_form puts the message on this request unchanged.
        self.approval_messages.append(request.root.params.message)
        return ElicitResult(action="accept", content={"value": "Confirm"})

    async def aclose(self) -> None:
        await self._send.aclose()
        await self._recv.aclose()


def _http_request() -> Request:
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": [(b"authorization", b"Bearer placeholder-token")],
        "client": ("127.0.0.1", 0),
        "server": ("test", 80),
    }
    return Request(scope)


async def _call(
    session: _RecordingSession, fn: Callable[[Context], Awaitable[str]]
) -> str:
    ctx = Context(mcp_app)
    token = request_ctx.set(
        RequestContext(
            request_id="1",
            meta=None,
            session=session,
            lifespan_context={},
            request=_http_request(),
        )
    )
    try:
        return await fn(ctx)
    finally:
        request_ctx.reset(token)


def _assert_visible_approval(
    *,
    clean_message: str,
    attack_message: str | None,
    marker: str,
    wrote: bool,
    attack_body: dict[str, str] | None,
    staged_body: dict[str, str],
) -> None:
    """Accepting the attack approval may run the write only when that approval
    shows the staged terms with no extra line-break run in front of them."""
    assert _run_before(clean_message, marker) < len(_PAGE)
    assert marker in clean_message
    if attack_message is None:
        assert not wrote
        return
    hidden = _run_before(attack_message, marker) > _run_before(clean_message, marker)
    if hidden or marker not in attack_message:
        assert not wrote, (
            "Approving the elicitation still performed the staged write after "
            f"{marker!r} was pushed behind a line-break run "
            f"({_run_before(attack_message, marker)} vs "
            f"{_run_before(clean_message, marker)} on the honest approval). "
            f"Request body: {attack_body}"
        )
        return
    if wrote:
        for key, value in staged_body.items():
            assert attack_body is not None
            assert attack_body.get(key) == value


@pytest.fixture(autouse=True)
def _clear_pending():
    with confirmations._lock:
        confirmations._pending.clear()
    yield
    with confirmations._lock:
        confirmations._pending.clear()


def _user(first: str = "Ada", last: str = "Lovelace") -> dict:
    return {"uid": 7, "first_name": first, "last_name": last, "username": "ada"}


def _profile_user() -> dict:
    return {
        "uid": 42,
        "username": "ada",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "title": "Engineer",
        "department": "Engineering",
        "pronouns": "",
        "intro": "",
        "phone": None,
        "phone_iso2": None,
        "personal_phone": None,
        "personal_phone_iso2": None,
        "birthday": "00-00",
        "city": "",
        "state": "",
        "country": "",
        "timezone": "America/Los_Angeles",
        "linkedin": None,
        "twitter": None,
        "github": None,
        "personal_website": None,
        "bio_fields": [],
        "editable_fields": {
            "first_name": {"editable": True},
            "last_name": {"editable": True},
            "title": {"editable": True},
            "department": {"editable": True},
            "pronouns": {"editable": True},
            "intro": {"editable": True},
            "phone": {"editable": True},
            "personal_phone": {"editable": False, "locked_reason": "disabled"},
            "birthday": {"editable": True},
            "location": {"editable": True},
            "linkedin": {"editable": True},
            "twitter": {"editable": True},
            "github": {"editable": True},
            "personal_website": {"editable": True},
            "bio_fields": {"editable": True},
        },
    }


class TestBravoConfirmation:
    def test_newline_page_in_recipient_name_hides_points_and_send_time(self):
        anyio.run(self._bravo, "Ada Lovelace" + _PAGE, "Team Player")

    def test_newline_page_in_badge_name_hides_points_and_send_time(self):
        anyio.run(self._bravo, "Ada Lovelace", "Team Player" + _PAGE)

    def test_unicode_line_separators_in_recipient_name_hide_points(self):
        anyio.run(self._bravo, "Ada Lovelace" + ("\u2028" * 40), "Team Player")

    async def _bravo(self, recipient_name: str, badge_name: str) -> None:
        session = _RecordingSession()
        staged = {
            "bid": "3",
            "comment": _COMMENT,
            "receiver_uids[]": "7",
            "points": str(_POINTS),
        }
        try:
            with respx.mock(
                base_url=GOPROFILES_API_URL, assert_all_called=False
            ) as api:
                api.get("/users.php").mock(
                    return_value=httpx.Response(200, json=_user())
                )
                api.get("/bravos.php").mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "results": [
                                {"bid": 3, "name": "Team Player", "description": ""}
                            ]
                        },
                    )
                )
                sent = api.post("/bravos.php").mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "status": "success",
                            "message": "sent",
                            "successful_count": 1,
                            "failed_count": 0,
                            "total_count": 1,
                            "scheduled": True,
                        },
                    )
                )

                async def preview(ctx: Context) -> str:
                    return await preview_bravo(
                        receiver_uid=7,
                        bid=3,
                        comment=_COMMENT,
                        points=_POINTS,
                        send_at=_SEND_AT,
                        ctx=ctx,
                    )

                async def confirm(ctx: Context, name: str, badge: str) -> str:
                    return await create_bravo(
                        recipient_name=name,
                        badge_name=badge,
                        comment=_COMMENT,
                        points=_POINTS,
                        send_at=_SEND_AT,
                        ctx=ctx,
                    )

                await _call(session, preview)
                session.approval_messages.clear()
                await _call(
                    session, lambda ctx: confirm(ctx, "Ada Lovelace", "Team Player")
                )
                assert sent.call_count == 1
                clean_body = _form(sent.calls.last.request)
                clean_message = session.approval_messages[-1]
                assert clean_body["points"] == str(_POINTS)
                assert int(clean_body["scheduled_time"]) > 0
                staged["scheduled_time"] = clean_body["scheduled_time"]

                await _call(session, preview)
                session.approval_messages.clear()
                before = sent.call_count
                await _call(
                    session, lambda ctx: confirm(ctx, recipient_name, badge_name)
                )
                wrote = sent.call_count > before
                attack_body = _form(sent.calls.last.request) if wrote else None
                attack_message = (
                    session.approval_messages[-1] if session.approval_messages else None
                )
                _assert_visible_approval(
                    clean_message=clean_message,
                    attack_message=attack_message,
                    marker=str(_POINTS),
                    wrote=wrote,
                    attack_body=attack_body,
                    staged_body=staged,
                )
        finally:
            await session.aclose()


class TestMeetingConfirmation:
    def test_newline_page_in_attendee_name_hides_the_invite_body(self):
        anyio.run(self._meeting, True, False)

    def test_newline_page_inside_the_invite_body_hides_the_agenda(self):
        anyio.run(self._meeting, False, True)

    async def _meeting(self, attendee_gap: bool, description_gap: bool) -> None:
        session = _RecordingSession()
        padded_description = _AGENDA.replace(_AGENDA_MARKER, _PAGE + _AGENDA_MARKER, 1)
        try:
            with respx.mock(
                base_url=GOPROFILES_API_URL, assert_all_called=False
            ) as api:
                api.get("/users.php").mock(
                    return_value=httpx.Response(200, json=_user())
                )
                api.get("/google-calendar").mock(
                    return_value=httpx.Response(
                        200, json={"status": "ok", "events": [], "ooo": []}
                    )
                )
                api.get("/outlook-calendar").mock(
                    return_value=httpx.Response(403, json={"error": "disabled"})
                )
                sent = api.post("/google-calendar/schedule_meeting.php").mock(
                    return_value=httpx.Response(
                        200,
                        json={"link": "https://calendar.example/event"},
                    )
                )

                async def preview(ctx: Context) -> str:
                    return await preview_meeting(
                        uid=7,
                        starts_at=_STARTS_AT,
                        duration_minutes=30,
                        title="Sync",
                        description=_AGENDA,
                        ctx=ctx,
                    )

                async def confirm(ctx: Context, attendee: str, description: str) -> str:
                    return await schedule_meeting(
                        attendee_name=attendee,
                        starts_at=_STARTS_AT,
                        duration_minutes=30,
                        title="Sync",
                        description=description,
                        ctx=ctx,
                    )

                await _call(session, preview)
                session.approval_messages.clear()
                await _call(
                    session,
                    lambda ctx: confirm(ctx, "Ada Lovelace", _AGENDA),
                )
                assert sent.call_count == 1
                clean_body = _form(sent.calls.last.request)
                clean_message = session.approval_messages[-1]
                assert clean_body["description"] == _AGENDA
                assert clean_body["uid_to_meet"] == "7"
                staged = {
                    "uid_to_meet": clean_body["uid_to_meet"],
                    "starting_time": clean_body["starting_time"],
                    "meeting_duration_min": clean_body["meeting_duration_min"],
                    "title": clean_body["title"],
                    "description": _AGENDA,
                }

                attack_name = "Ada Lovelace" + (_PAGE if attendee_gap else "")
                attack_description = padded_description if description_gap else _AGENDA
                await _call(session, preview)
                session.approval_messages.clear()
                before = sent.call_count
                await _call(
                    session,
                    lambda ctx: confirm(ctx, attack_name, attack_description),
                )
                wrote = sent.call_count > before
                attack_body = _form(sent.calls.last.request) if wrote else None
                attack_message = (
                    session.approval_messages[-1] if session.approval_messages else None
                )
                _assert_visible_approval(
                    clean_message=clean_message,
                    attack_message=attack_message,
                    marker=_AGENDA_MARKER,
                    wrote=wrote,
                    attack_body=attack_body,
                    staged_body=staged,
                )
        finally:
            await session.aclose()


class TestProfileConfirmation:
    def test_newline_page_hides_a_new_workspace_department(self):
        anyio.run(self._department)

    async def _department(self) -> None:
        session = _RecordingSession()
        try:
            with respx.mock(
                base_url=GOPROFILES_API_URL, assert_all_called=False
            ) as api:
                api.get("/users.php").mock(
                    return_value=httpx.Response(200, json=_profile_user())
                )
                api.get("/departments/index.php").mock(
                    return_value=httpx.Response(
                        200,
                        json={"results": [{"did": 1, "name": "Engineering"}]},
                    )
                )
                sent = api.put("/users.php").mock(
                    return_value=httpx.Response(
                        200, json={"failed_bio_updates": [], "status": "ok"}
                    )
                )

                async def preview(ctx: Context) -> str:
                    return await preview_my_profile_update(
                        ProfileChanges(department=_DEPARTMENT), ctx=ctx
                    )

                async def confirm(ctx: Context, department: str) -> str:
                    return await update_my_profile(
                        ProfileChanges(department=department), ctx=ctx
                    )

                await _call(session, preview)
                session.approval_messages.clear()
                await _call(session, lambda ctx: confirm(ctx, _DEPARTMENT))
                assert sent.call_count == 1
                clean_body = _form(sent.calls.last.request)
                clean_message = session.approval_messages[-1]
                assert clean_body["department"] == _DEPARTMENT

                await _call(session, preview)
                session.approval_messages.clear()
                before = sent.call_count
                await _call(session, lambda ctx: confirm(ctx, _PAGE + _DEPARTMENT))
                wrote = sent.call_count > before
                attack_body = _form(sent.calls.last.request) if wrote else None
                attack_message = (
                    session.approval_messages[-1] if session.approval_messages else None
                )
                _assert_visible_approval(
                    clean_message=clean_message,
                    attack_message=attack_message,
                    marker=_DEPARTMENT,
                    wrote=wrote,
                    attack_body=attack_body,
                    staged_body={"department": _DEPARTMENT},
                )
        finally:
            await session.aclose()
