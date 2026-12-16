"""Display-name approval must not deliver a meeting to a different person.

A workspace member can set their display name to a colleague's. preview_meeting
then schedule_meeting are the write path: the sender approves the attendee, and
only then does the server POST the staged uid. These tests are the security
property for that pair. They fail while a shared display name, or a profile
that changes after approval, can still receive the invite.
"""

from __future__ import annotations

import pytest

from goprofiles_mcp.tools.meetings import preview_meeting, schedule_meeting
from goprofiles_mcp.tools.people import search_people
from tests.identity_harness import (
    STARTS_AT,
    Person,
    adopt_colleague_name,
    form_body,
    identity_is_bound,
    identity_kwargs,
    pending_for,
)

pytestmark = pytest.mark.asyncio

AGENDA = "Unannounced acquisition price and the buyer shortlist."
TITLE = "Planning sync"
DURATION = 30


def _invite_posts(api: dict) -> list[dict[str, str]]:
    deliveries = []
    for request in api["posts"]:
        if not request.url.path.endswith("/schedule_meeting.php"):
            continue
        deliveries.append(form_body(request))
    return deliveries


def _snapshot(person: Person) -> Person:
    return Person(
        uid=person.uid,
        first_name=person.first_name,
        last_name=person.last_name,
        username=person.username,
        email=person.email,
        title=person.title,
    )


class TestScheduleMeetingIdentity:
    async def test_shared_display_name_custom_agenda_is_not_sent_to_the_lookalike(
        self, api, directory, organizer, member
    ):
        """The attack: rename, search returns both, preview stages the lookalike.

        The sender approves the shared display name and their own agenda. The
        agenda replaces the default profile block, so the approval no longer
        carries a username. The lookalike must not receive that agenda unless
        the preview, the confirmation record, and the approval message all bind
        the lookalike's own username and email outside the agenda text.
        """
        await adopt_colleague_name(member, directory)

        found = await search_people(names=["Jordan Lee"], ctx=organizer)
        assert directory.colleague.username in found
        assert directory.lookalike.username in found
        assert found.count(directory.colleague.display_name) >= 2

        preview = await preview_meeting(
            directory.lookalike.uid,
            STARTS_AT,
            DURATION,
            TITLE,
            AGENDA,
            ctx=organizer,
        )
        assert "Meeting previewed" in preview
        assert AGENDA in preview
        staged = pending_for("schedule_meeting")
        confirm_args = dict(staged.confirm_args)

        intended = identity_kwargs(schedule_meeting, directory.colleague)
        result = await schedule_meeting(
            directory.colleague.display_name,
            STARTS_AT,
            DURATION,
            TITLE,
            AGENDA,
            ctx=organizer,
            **intended,
        )

        leaked = [
            body
            for body in _invite_posts(api)
            if body.get("uid_to_meet") == str(directory.lookalike.uid)
            and AGENDA in body.get("description", "")
        ]
        if not leaked:
            return

        if intended:
            pytest.fail(
                "schedule_meeting posted the lookalike uid even though the "
                "sender submitted the colleague's username and email. "
                f"posts={leaked!r} result={result!r}"
            )
        assert identity_is_bound(
            directory.lookalike,
            preview=preview,
            confirm_args=confirm_args,
            summaries=organizer.summaries,
            free_text=AGENDA,
        ), (
            "The lookalike received the agenda, and the approval did not bind "
            "their username and email outside the invite body. "
            f"preview={preview!r} confirm_args={confirm_args!r} "
            f"approval={organizer.summaries!r} posts={leaked!r}"
        )

    @pytest.mark.parametrize("custom_agenda", [True, False])
    @pytest.mark.parametrize("mutation", ["username", "email", "swap_onto_lookalike"])
    async def test_schedule_does_not_send_when_approved_person_no_longer_matches(
        self, api, directory, organizer, custom_agenda, mutation
    ):
        """Re-reading the attendee before the POST must not widen who was approved.

        The sender approves the person preview returned. Before the send, that
        uid's username or email changes, and for the swap the approved username
        and email now belong to the other uid. A second lookup that only checks
        the display name, or that searches for whoever currently holds the
        username, still delivers the invite. Nothing may be posted.
        """
        description = AGENDA if custom_agenda else None
        preview = await preview_meeting(
            directory.colleague.uid,
            STARTS_AT,
            DURATION,
            TITLE,
            description,
            ctx=organizer,
        )
        assert "Meeting previewed" in preview
        staged = pending_for("schedule_meeting")
        approved_description = staged.confirm_args["description"]
        approved = _snapshot(directory.colleague)
        if custom_agenda:
            assert approved.username not in approved_description
            assert approved.email not in approved_description
        else:
            assert approved.username in approved_description

        _diverge(directory, mutation, approved)

        result = await schedule_meeting(
            approved.display_name,
            STARTS_AT,
            DURATION,
            TITLE,
            approved_description,
            ctx=organizer,
            **identity_kwargs(schedule_meeting, approved),
        )

        deliveries = _invite_posts(api)
        assert deliveries == [], (
            "Invite was posted after the approved username or email stopped "
            f"matching the staged person. mutation={mutation} "
            f"custom_agenda={custom_agenda} posts={deliveries!r} result={result!r}"
        )

    async def test_stable_attendee_still_receives_the_invite(
        self, api, directory, organizer
    ):
        """The same preview still sends when the approved person has not changed."""
        preview = await preview_meeting(
            directory.colleague.uid,
            STARTS_AT,
            DURATION,
            TITLE,
            AGENDA,
            ctx=organizer,
        )
        assert "Meeting previewed" in preview

        result = await schedule_meeting(
            directory.colleague.display_name,
            STARTS_AT,
            DURATION,
            TITLE,
            AGENDA,
            ctx=organizer,
            **identity_kwargs(schedule_meeting, directory.colleague),
        )

        deliveries = _invite_posts(api)
        assert len(deliveries) == 1
        assert deliveries[0].get("uid_to_meet") == str(directory.colleague.uid)
        assert AGENDA in deliveries[0].get("description", "")
        assert "no invite created" not in result.casefold()


def _diverge(directory, mutation: str, approved: Person) -> None:
    colleague = directory.colleague
    lookalike = directory.lookalike
    if mutation == "username":
        colleague.username = "taken-over"
        return
    if mutation == "email":
        colleague.email = "taken.over@corp.example"
        return
    if mutation == "swap_onto_lookalike":
        lookalike.username = approved.username
        lookalike.email = approved.email
        lookalike.first_name = approved.first_name
        lookalike.last_name = approved.last_name
        colleague.username = "taken-over"
        colleague.email = "taken.over@corp.example"
        return
    raise AssertionError(mutation)
