import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from cogs.annonce_ai import ANNOUNCE_DB_BLOCK, AnnounceAICog, ScheduledAnnounce, Variant


class PublicationTransport:
    def __init__(self, *, legacy=False, run_at="2020-06-02T00:00:00+00:00"):
        self.author = object()
        self.public = []
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.id = 22
        self.channel.history = self.history
        self.channel.send = AsyncMock(side_effect=self.send)
        self.channel.fetch_message = AsyncMock(side_effect=lambda mid: next(m for m in self.public if m.id == mid))
        self.guild = SimpleNamespace(id=11, get_channel=lambda i: self.channel)
        self.scheduled = ScheduledAnnounce("a", 11, 22, 33, Variant("style", "Titre", "Description"),
                                          run_at, [], console_message_id=123)
        record = json.loads(self.scheduled.console_content().split("\n")[1])
        if legacy:
            record.pop("published_message_id")
        self.root = SimpleNamespace(author=self.author, id=123,
                                    content=f"```{ANNOUNCE_DB_BLOCK}\n{json.dumps(record)}\n```",
                                    edit=AsyncMock(side_effect=self.edit))
        self.failed_transition = None
        self.uncertain_send = False

    def edit(self, *, content):
        if json.loads(content.split("\n")[1])["status"] == self.failed_transition:
            raise OSError("Écriture interrompue")
        self.root.content = content

    async def send(self, **payload):
        if self.uncertain_send:
            raise OSError("Accusé d'envoi perdu")
        message = SimpleNamespace(id=456, author=self.author, embeds=[payload["embed"]])
        self.public.append(message)
        return message

    async def history(self, **kwargs):
        for message in self.public:
            yield message

    def restart(self):
        bot = SimpleNamespace(user=self.author, guilds=[self.guild], get_guild=lambda i: self.guild)
        cog = object.__new__(AnnounceAICog)
        cog.bot = bot
        cog._publication_lock = asyncio.Lock()
        cog._scheduled = {}
        cog._console_last_refresh = {}
        cog._console_refresh_ttl, cog._console_history_limit = 0, 100
        console = SimpleNamespace(fetch_message=AsyncMock(return_value=self.root))
        cog._console_channel = AsyncMock(return_value=console)
        cog._fetch_console_history = AsyncMock(return_value=[self.root])
        cog._moderate = AsyncMock(return_value=None)
        return cog


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["reservation_refused", "interrupted", "unknown", "ambiguous"])
async def test_scheduled_announcement_recovers_with_one_publication(outcome):
    transport = PublicationTransport()
    cog = transport.restart()
    transport.failed_transition = "publishing" if outcome == "reservation_refused" else "published"
    transport.uncertain_send = outcome == "unknown"
    await AnnounceAICog.scheduler_loop.coro(cog)
    if outcome == "reservation_refused":
        transport.channel.send.assert_not_awaited()
    else:
        transport.channel.send.assert_awaited_once()
    if outcome == "ambiguous":
        original = transport.public[0]
        transport.public.append(SimpleNamespace(id=789, author=original.author, embeds=original.embeds))

    transport.failed_transition = None
    recovered = transport.restart()
    await AnnounceAICog.scheduler_loop.coro(recovered)
    await AnnounceAICog.scheduler_loop.coro(recovered)
    transport.channel.send.assert_awaited_once()
    state = json.loads(transport.root.content.split("\n")[1])
    if outcome in {"reservation_refused", "interrupted"}:
        assert state["status"] == "published" and state["published_message_id"] == 456
    else:
        assert state["status"] == "needs_review"
        assert state.get("published_message_id") is None


@pytest.mark.asyncio
async def test_concurrent_publication_checks_and_staff_confirmation():
    transport = PublicationTransport()
    cog = transport.restart()
    await cog._load_all_from_console(transport.guild)
    sched = cog._scheduled["a"]
    await asyncio.gather(cog._publish(sched), cog._publish(sched))
    transport.channel.send.assert_awaited_once()
    assert sched.status == "published"
    persisted = json.loads(transport.root.content.split("\n")[1])
    persisted.update(status="needs_review", published_message_id=None)
    transport.root.content = f"```{ANNOUNCE_DB_BLOCK}\n{json.dumps(persisted)}\n```"
    cog = transport.restart()
    await cog._load_all_from_console(transport.guild)
    staff = Mock(spec=discord.Member)
    cog._is_staff = Mock(return_value=True)
    context = SimpleNamespace(author=staff, guild=transport.guild, reply=AsyncMock())
    await cog.annonce_verifier.callback(cog, context, "a", 456)
    assert cog._scheduled["a"].published_message_id == 456
    transport.channel.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_overdue_legacy_schedule_is_never_replayed_even_if_migration_fails():
    transport = PublicationTransport(legacy=True)
    transport.failed_transition = "needs_review"
    cog = transport.restart()
    await AnnounceAICog.scheduler_loop.coro(cog)
    await AnnounceAICog.scheduler_loop.coro(cog)
    assert cog._scheduled["a"].status == "legacy_due"
    transport.failed_transition = None
    recovered = transport.restart()
    await AnnounceAICog.scheduler_loop.coro(recovered)
    assert recovered._scheduled["a"].status == "needs_review"
    assert json.loads(transport.root.content.split("\n")[1])["legacy_unmarked"]
    await AnnounceAICog.scheduler_loop.coro(transport.restart())
    transport.channel.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_failure", [False, True])
async def test_future_legacy_schedule_can_publish_once_after_restart(monkeypatch, initial_failure):
    class Clock(datetime):
        instant = datetime(2030, 1, 1, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr("cogs.annonce_ai.datetime", Clock)
    target = Clock.instant + timedelta(hours=1)
    transport = PublicationTransport(legacy=True, run_at=target.isoformat())
    cog = transport.restart()
    if initial_failure:
        transport.failed_transition = "scheduled"
        await AnnounceAICog.scheduler_loop.coro(cog)
        assert cog._scheduled["a"].status == "legacy_future"
        transport.failed_transition = None
    await AnnounceAICog.scheduler_loop.coro(cog)
    adopted = json.loads(transport.root.content.split("\n")[1])
    assert adopted["status"] == "scheduled" and adopted["published_message_id"] is None
    transport.channel.send.assert_not_awaited()
    Clock.instant = target
    await AnnounceAICog.scheduler_loop.coro(transport.restart())
    await AnnounceAICog.scheduler_loop.coro(transport.restart())
    transport.channel.send.assert_awaited_once()
    assert json.loads(transport.root.content.split("\n")[1])["published_message_id"] == 456


@pytest.mark.asyncio
@pytest.mark.parametrize("difference", [None, "title", "author", "time", "mentions", "modern"])
async def test_staff_verification_of_unmarked_posts_requires_the_matching_legacy_draft(difference):
    transport = PublicationTransport(legacy=difference != "modern")
    if difference == "modern":
        record = json.loads(transport.root.content.split("\n")[1])
        record["status"] = "needs_review"
        transport.root.content = f"```{ANNOUNCE_DB_BLOCK}\n{json.dumps(record)}\n```"
    cog = transport.restart()
    await AnnounceAICog.scheduler_loop.coro(cog)
    sched = cog._scheduled["a"]
    embed = cog._variant_to_embed(sched.variant)
    if difference == "title":
        embed.title = "Autre annonce"
    transport.public.append(SimpleNamespace(
        id=456, author=object() if difference == "author" else transport.author, embeds=[embed],
        content="@everyone" if difference == "mentions" else "",
        created_at=sched.run_at() + timedelta(seconds=-1 if difference == "time" else 1),
    ))
    cog._is_staff = Mock(return_value=True)
    context = SimpleNamespace(author=Mock(spec=discord.Member), guild=transport.guild, reply=AsyncMock())
    await cog.annonce_verifier.callback(cog, context, "a", 456)
    assert sched.status == ("published" if difference is None else "needs_review")
    assert sched.published_message_id == (456 if difference is None else None)
    transport.channel.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("review", "origin", "accepted"), [
    (True, "direct", True), (True, "evo", False), (True, "iastaff", False),
    (False, "evo", True), (False, "iastaff", True),
])
async def test_manual_review_closure_preserves_ordinary_cancellation(review, origin, accepted):
    transport = PublicationTransport(legacy=review)
    cog = transport.restart()
    await cog._load_all_from_console(transport.guild)
    cog._is_staff = Mock(return_value=True)
    context = SimpleNamespace(
        guild=transport.guild, author=Mock(spec=discord.Member), reply=AsyncMock(),
        command=SimpleNamespace(qualified_name="iastaff" if origin == "iastaff" else "annonce-cancel"),
        slash_values={"_evo_cancel_scheduled_only": origin == "evo"},
    )
    assert await cog.annonce_cancel.callback(cog, context, "a") is accepted
    persisted = json.loads(transport.root.content.split("\n")[1])
    assert persisted["status"] == ("canceled" if accepted else "needs_review")
    if not accepted:
        assert context.command_failed
        assert "directement" in context.reply.await_args.args[0]
