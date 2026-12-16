"""Shared directory and approval helpers for display-name invite tests.

HTTP is stubbed at the GoProfiles API boundary. Profile updates, search, preview,
and the confirming send all run the real tool functions.
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from typing import Annotated, Any, get_args, get_origin
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from fastmcp.server.elicitation import AcceptedElicitation

from goprofiles_mcp import confirmations
from goprofiles_mcp.client import http_client
from goprofiles_mcp.tools.my_profile import (
    ProfileChanges,
    preview_my_profile_update,
    update_my_profile,
)

# Far enough ahead of the scanned tree's clock, and inside the one-year cap.
STARTS_AT = "2027-03-16T15:00:00-07:00"

COLLEAGUE_UID = 10
LOOKALIKE_UID = 20

# Usernames are not substrings of either address, so an email in the approval
# cannot satisfy a username check or the other way around.
COLLEAGUE_USERNAME = "jlee-real"
COLLEAGUE_EMAIL = "jlee.real@corp.example"
LOOKALIKE_USERNAME = "jlee-copy"
LOOKALIKE_EMAIL = "jlee.copy@corp.example"
SHARED_NAME = ("Jordan", "Lee")


@dataclass
class Person:
    uid: int
    first_name: str
    last_name: str
    username: str
    email: str
    title: str = "Analyst"
    city: str = "Austin"
    state: str = "Texas"
    timezone: str = "America/Chicago"

    @property
    def display_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    def user_payload(self, *, editable_name: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "uid": self.uid,
            "username": self.username,
            "email": self.email,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "title": self.title,
            "city": self.city,
            "state": self.state,
            "timezone": self.timezone,
            "department": "Finance",
        }
        if editable_name:
            opened = {"editable": True, "locked_reason": None, "locked_by": None}
            payload["editable_fields"] = {
                "first_name": opened,
                "last_name": opened,
            }
            payload["bio_fields"] = []
        return payload


class Directory:
    def __init__(self) -> None:
        self.colleague = Person(
            uid=COLLEAGUE_UID,
            first_name="Jordan",
            last_name="Lee",
            username=COLLEAGUE_USERNAME,
            email=COLLEAGUE_EMAIL,
            title="Controller",
        )
        self.lookalike = Person(
            uid=LOOKALIKE_UID,
            first_name="Alex",
            last_name="Other",
            username=LOOKALIKE_USERNAME,
            email=LOOKALIKE_EMAIL,
            title="Analyst",
        )
        self.by_uid = {
            self.colleague.uid: self.colleague,
            self.lookalike.uid: self.lookalike,
        }

    def search_hits(self, terms: list[str]) -> list[Person]:
        """Substring match on display name or username, matching the tool contract."""
        if not terms:
            return list(self.by_uid.values())
        hits = []
        for person in self.by_uid.values():
            haystack = f"{person.display_name} {person.username}".casefold()
            if any(term.casefold() in haystack for term in terms if term):
                hits.append(person)
        return hits


class RecordingContext:
    """The bits of fastmcp.Context the tools actually touch."""

    def __init__(self, token: str, *, elicit: bool) -> None:
        self.session_id = f"session-{token}"
        self.session = self
        self.summaries: list[str] = []
        self._elicit = elicit
        self.request_context = _RequestContext({"authorization": f"Bearer {token}"})

    def check_client_capability(self, _capability: object) -> bool:
        return self._elicit

    async def elicit(
        self,
        message: str,
        response_type: object = None,
        response_title: str | None = None,
    ) -> AcceptedElicitation:
        self.summaries.append(message)
        return AcceptedElicitation(data="Confirm")


class _RequestContext:
    def __init__(self, headers: dict[str, str]) -> None:
        self.request = _Request(headers)


class _Request:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


@pytest.fixture
def directory() -> Directory:
    return Directory()


@pytest.fixture
def organizer(directory: Directory) -> RecordingContext:
    # Elicitation on, so the approval message is actually built and captured.
    # Auto-confirm models a sender who accepts that message.
    return RecordingContext("organizer-token", elicit=True)


@pytest.fixture
def member() -> RecordingContext:
    # No elicitation: the profile write fails open after the structural preview,
    # which is how a member saves their own display name.
    return RecordingContext("member-token", elicit=False)


@pytest.fixture(autouse=True)
def _clear_pending() -> Any:
    with confirmations._lock:
        confirmations._pending.clear()
    yield
    with confirmations._lock:
        confirmations._pending.clear()


@pytest.fixture
def api(directory: Directory) -> Any:
    posts: list[httpx.Request] = []

    def on_post(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        path = request.url.path
        if path.endswith("/schedule_meeting.php"):
            return httpx.Response(
                200,
                json={
                    "link": "https://calendar.example/event",
                    "meeting_link": "https://meet.example/join",
                },
            )
        if path == "/bravos.php":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "message": "Sent",
                    "successful_count": 1,
                    "failed_count": 0,
                    "total_count": 1,
                    "scheduled": False,
                },
            )
        if path == "/users.php":
            return _apply_profile_put(request, directory)
        return httpx.Response(404, json={"error": {"message": "unmocked post"}})

    def on_get(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/users.php":
            return _users_get(request, directory)
        if path == "/search/users.php":
            return _search_get(request, directory)
        if path == "/google-calendar":
            return httpx.Response(200, json={"status": "ok", "events": [], "ooo": []})
        if path == "/outlook-calendar":
            return httpx.Response(403)
        if path == "/bravos.php":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "bid": 3,
                            "name": "Teamwork",
                            "description": "Helping someone",
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"error": {"message": f"unmocked get {path}"}})

    def on_request(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return on_get(request)
        if request.method in {"POST", "PUT"}:
            return on_post(request)
        return httpx.Response(404, json={"error": {"message": request.method}})

    base = str(http_client.base_url).rstrip("/")
    with respx.mock(base_url=base, assert_all_mocked=True) as router:
        router.route(url__regex=r".*").mock(side_effect=on_request)
        yield {"posts": posts, "directory": directory}


def _users_get(request: httpx.Request, directory: Directory) -> httpx.Response:
    params = request.url.params
    if params.get("me"):
        return httpx.Response(
            200, json=directory.lookalike.user_payload(editable_name=True)
        )
    uid = params.get("uid")
    person = directory.by_uid.get(int(uid)) if uid else None
    if person is None:
        return httpx.Response(404, json={"error": {"message": "missing"}})
    return httpx.Response(200, json=person.user_payload())


def _search_get(request: httpx.Request, directory: Directory) -> httpx.Response:
    try:
        terms = json.loads(request.url.params.get("search_terms", "[]"))
    except json.JSONDecodeError:
        terms = []
    if not isinstance(terms, list):
        terms = []
    hits = directory.search_hits([str(term) for term in terms])
    results = [
        {
            "uid": person.uid,
            "first_name": person.first_name,
            "last_name": person.last_name,
            "username": person.username,
            "title": person.title,
            "department_name": "Finance",
            "location": f"{person.city}, {person.state}",
            "rating": 1.0,
        }
        for person in hits
    ]
    return httpx.Response(
        200,
        json={
            "metadata": {
                "limit": 20,
                "offset": 0,
                "total_results": len(results),
                "count": len(results),
            },
            "results": results,
        },
    )


def _apply_profile_put(request: httpx.Request, directory: Directory) -> httpx.Response:
    form = parse_qs(request.content.decode())
    person = directory.lookalike
    if "first_name" in form:
        person.first_name = form["first_name"][0]
    if "last_name" in form:
        person.last_name = form["last_name"][0]
    return httpx.Response(200, json={"failed_bio_updates": [], "status": "ok"})


def form_body(request: httpx.Request) -> dict[str, str]:
    parsed = parse_qs(request.content.decode())
    return {key: values[0] for key, values in parsed.items() if values}


def pending_for(tool: str) -> confirmations.PendingWrite:
    matches = [
        pending
        for key, pending in confirmations._pending.items()
        if key.endswith(f"\n{tool}")
    ]
    assert len(matches) == 1, confirmations._pending.keys()
    return matches[0]


def _param_text(name: str, param: inspect.Parameter) -> str:
    chunks = [name]
    annotation = param.annotation
    if get_origin(annotation) is Annotated:
        for extra in get_args(annotation)[1:]:
            description = getattr(extra, "description", None)
            if description:
                chunks.append(str(description))
    return " ".join(chunks).casefold()


def identity_kind(name: str, param: inspect.Parameter) -> str | None:
    """Which approved identity a parameter carries, if it carries one at all."""
    lowered = name.casefold()
    if "email" in lowered or "e_mail" in lowered:
        return "email"
    if "username" in lowered or "user_name" in lowered or "login" in lowered:
        return "username"
    text = _param_text(name, param)
    mentions_email = "email" in text or "e-mail" in text
    mentions_username = "username" in text
    if mentions_email and not mentions_username:
        return "email"
    if mentions_username and not mentions_email:
        return "username"
    return None


def identity_kwargs(fn: Any, person: Person) -> dict[str, str]:
    """Fill identity parameters a fix may add, using this person's real values.

    Parameters the function does not accept are omitted, so the call stays valid
    on the current signature.
    """
    extra: dict[str, str] = {}
    for name, param in inspect.signature(fn).parameters.items():
        if param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        if name == "ctx":
            continue
        kind = identity_kind(name, param)
        if kind == "email":
            extra[name] = person.email
        elif kind == "username":
            extra[name] = person.username
    return extra


def record_text(confirm_args: dict[str, Any], *ignored: str) -> str:
    """Confirmation values other than the caller-supplied free-text body."""
    ignored_norm = {" ".join(value.split()) for value in ignored if value}
    parts: list[str] = []
    for key, value in confirm_args.items():
        if key in {"description", "comment"}:
            continue
        rendered = value if isinstance(value, str) else json.dumps(value, default=str)
        if " ".join(rendered.split()) in ignored_norm:
            continue
        parts.append(rendered)
    return "\n".join(parts)


def identity_is_bound(
    person: Person,
    *,
    preview: str,
    confirm_args: dict[str, Any],
    summaries: list[str],
    free_text: str,
) -> bool:
    """Username and email are on every surface the sender approves.

    The free-text invite or Bravo message does not count: the caller can replace
    it, and that is what drops the default profile link.
    """
    record = record_text(confirm_args, free_text)
    surfaces = [preview, record, *summaries]
    return all(
        person.username in surface and person.email in surface for surface in surfaces
    )


async def adopt_colleague_name(member: RecordingContext, directory: Directory) -> str:
    """A workspace member sets their display name to the colleague's."""
    changes = ProfileChanges(
        first_name=directory.colleague.first_name,
        last_name=directory.colleague.last_name,
    )
    preview = await preview_my_profile_update(changes, ctx=member)
    assert preview.startswith("Profile update previewed"), preview
    saved = await update_my_profile(changes, ctx=member)
    assert saved.startswith("Profile updated"), saved
    assert directory.lookalike.display_name == directory.colleague.display_name
    assert directory.lookalike.username != directory.colleague.username
    return saved
