"""Display-name approval must not deliver a Bravo to a different person.

create_bravo shares schedule_meeting's confirmation shape: the sender approves
a display name, and the POST uses the uid staged at preview. A custom message
has no username or email. These tests fail while that sends the message to a
lookalike, or to a profile whose username or email changed after approval.
"""

from __future__ import annotations

import pytest

from goprofiles_mcp.tools.bravos import create_bravo, preview_bravo
from goprofiles_mcp.tools.people import search_people
from tests.identity_harness import (
    Person,
    adopt_colleague_name,
    form_body,
    identity_is_bound,
    identity_kwargs,
    pending_for,
)

pytestmark = pytest.mark.asyncio

MESSAGE = "The acquisition closes Friday. Do not forward."
BADGE_ID = 3
BADGE_NAME = "Teamwork"


def _bravo_posts(api: dict) -> list[dict[str, str]]:
    deliveries = []
    for request in api["posts"]:
        if request.url.path != "/bravos.php":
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


class TestCreateBravoIdentity:
    async def test_shared_display_name_message_is_not_sent_to_the_lookalike(
        self, api, directory, organizer, member
    ):
        await adopt_colleague_name(member, directory)

        found = await search_people(names=["Jordan Lee"], ctx=organizer)
        assert directory.colleague.username in found
        assert directory.lookalike.username in found

        preview = await preview_bravo(
            directory.lookalike.uid,
            BADGE_ID,
            MESSAGE,
            ctx=organizer,
        )
        assert "Bravo previewed" in preview
        assert MESSAGE in preview
        staged = pending_for("create_bravo")
        confirm_args = dict(staged.confirm_args)

        intended = identity_kwargs(create_bravo, directory.colleague)
        result = await create_bravo(
            directory.colleague.display_name,
            BADGE_NAME,
            MESSAGE,
            ctx=organizer,
            **intended,
        )

        leaked = [
            body
            for body in _bravo_posts(api)
            if body.get("receiver_uids[]") == str(directory.lookalike.uid)
            and MESSAGE in body.get("comment", "")
        ]
        if not leaked:
            return

        if intended:
            pytest.fail(
                "create_bravo posted the lookalike uid even though the sender "
                "submitted the colleague's username and email. "
                f"posts={leaked!r} result={result!r}"
            )
        assert identity_is_bound(
            directory.lookalike,
            preview=preview,
            confirm_args=confirm_args,
            summaries=organizer.summaries,
            free_text=MESSAGE,
        ), (
            "The lookalike received the Bravo message, and the approval did not "
            "bind their username and email outside that message. "
            f"preview={preview!r} confirm_args={confirm_args!r} "
            f"approval={organizer.summaries!r} posts={leaked!r}"
        )

    @pytest.mark.parametrize("mutation", ["username", "email", "swap_onto_lookalike"])
    async def test_bravo_does_not_send_when_approved_person_no_longer_matches(
        self, api, directory, organizer, mutation
    ):
        preview = await preview_bravo(
            directory.colleague.uid,
            BADGE_ID,
            MESSAGE,
            ctx=organizer,
        )
        assert "Bravo previewed" in preview
        approved = _snapshot(directory.colleague)
        _diverge(directory, mutation, approved)

        result = await create_bravo(
            approved.display_name,
            BADGE_NAME,
            MESSAGE,
            ctx=organizer,
            **identity_kwargs(create_bravo, approved),
        )

        deliveries = _bravo_posts(api)
        assert deliveries == [], (
            "Bravo was posted after the approved username or email stopped "
            f"matching the staged person. mutation={mutation} "
            f"posts={deliveries!r} result={result!r}"
        )

    async def test_stable_recipient_still_receives_the_bravo(
        self, api, directory, organizer
    ):
        preview = await preview_bravo(
            directory.colleague.uid,
            BADGE_ID,
            MESSAGE,
            ctx=organizer,
        )
        assert "Bravo previewed" in preview

        result = await create_bravo(
            directory.colleague.display_name,
            BADGE_NAME,
            MESSAGE,
            ctx=organizer,
            **identity_kwargs(create_bravo, directory.colleague),
        )

        deliveries = _bravo_posts(api)
        assert len(deliveries) == 1
        assert deliveries[0].get("receiver_uids[]") == str(directory.colleague.uid)
        assert MESSAGE in deliveries[0].get("comment", "")
        assert "no bravo sent" not in result.casefold()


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
