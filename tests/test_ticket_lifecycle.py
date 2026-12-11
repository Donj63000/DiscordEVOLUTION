from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncio
import discord
import pytest
from discord.ext import commands

import ticket


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [0, 1, 2])
async def test_recover_ticket_uses_only_unique_marked_bot_message(matches):
    author = object()
    guild = SimpleNamespace(id=1)
    record = ticket.Ticket("synthetic", 12, 15, "2026-01-01T10:00:00+00:00")
    embed = discord.Embed(title="Ticket").set_footer(text=record.marker)
    async def history(**kwargs):
        yield SimpleNamespace(id=765, author=object(), embeds=[embed])
        for index in range(matches):
            yield SimpleNamespace(id=890 + index, author=author, embeds=[embed])
    channel = SimpleNamespace(id=15, history=history)
    cog = ticket.TicketCog(SimpleNamespace(user=author, get_channel=lambda i: channel, add_view=Mock()))
    cog.transition = AsyncMock()
    if matches == 2:
        with pytest.raises(ticket.TicketError, match="Vérification Staff"):
            await cog.recover_publication(guild, record)
        cog.transition.assert_not_awaited()
    else:
        await cog.recover_publication(guild, record)
        cog.transition.assert_awaited_once()
        recovered = cog.transition.await_args.args[-1]
        if matches:
            assert recovered.message_id == 890
            assert cog.views[890].ticket.owner_id == 12
        else:
            assert recovered is None
    cog.cog_unload()


@pytest.mark.asyncio
async def test_legacy_ticket_without_owner_requires_manual_followup():
    client = SimpleNamespace(get_user=Mock(), fetch_user=AsyncMock())
    view = ticket.UnregisteredTicketView()
    interaction = SimpleNamespace(client=client, response=SimpleNamespace(send_message=AsyncMock()))
    for button in view.children:
        await button.callback(interaction)
    assert interaction.response.send_message.await_count == 2
    assert "manuellement" in interaction.response.send_message.await_args.args[0]
    client.get_user.assert_not_called()
    client.fetch_user.assert_not_awaited()
    view.stop()


@pytest.mark.asyncio
async def test_ticket_storage_failure_does_not_confirm_or_overwrite(monkeypatch):
    author = SimpleNamespace(id=1)
    guild = SimpleNamespace(id=2)
    cog = ticket.TicketCog(SimpleNamespace())
    record = ticket.Ticket("synthetic", author.id, 15, "2026-01-01T10:00:00+00:00", message_id=17)
    cog.tickets[guild.id], cog.snapshot_ids[guild.id] = {author.id: record}, 42
    cog.store.save = AsyncMock(side_effect=OSError("interruption"))
    monkeypatch.setattr(cog, "_console", lambda guild: SimpleNamespace())
    with pytest.raises(ticket.TicketError, match="pas été confirmé"):
        await cog.transition(guild, record, None)
    assert guild.id not in cog.tickets
    assert cog.snapshot_ids[guild.id] == 42
    cog.cog_unload()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True], ids=["continu", "redemarrage"])
async def test_staff_can_resolve_a_claimed_ticket(monkeypatch, restart):
    author = SimpleNamespace(id=12, display_name="Ari", mention="<@12>", send=AsyncMock())
    role = SimpleNamespace(name="Staff", mention="<@&13>")
    staff = SimpleNamespace(id=14, display_name="Sam", roles=[role])
    channel = SimpleNamespace(name="assistance", id=15, send=AsyncMock())
    guild = SimpleNamespace(id=16, roles=[role], text_channels=[channel])
    message = SimpleNamespace(id=17, edit=AsyncMock(), channel=channel, guild=guild, embeds=[])
    channel.send.return_value = message
    channel.fetch_message = AsyncMock(return_value=message)
    class Console:
        name, id = "console", 18

        def __init__(self):
            self.messages = []

        async def send(self, content):
            record = SimpleNamespace(id=19, content=content, author=None, attachments=[], pinned=False)
            async def edit(*, content, attachments):
                record.content, record.attachments = content, attachments
                return record
            async def pin(**kwargs):
                record.pinned = True
            record.edit, record.pin = edit, pin
            self.messages.append(record)
            return record

        async def fetch_message(self, identifier):
            return next(m for m in self.messages if m.id == identifier)

        async def history(self, **kwargs):
            for record in self.messages:
                yield record

        async def pins(self):
            return [record for record in self.messages if record.pinned]

    console = Console()
    monkeypatch.setenv("DISCORD_HISTORY_MIN_INTERVAL", "0")
    monkeypatch.setattr(ticket, "resolve_text_channel", lambda *args, **kw: console if kw["id_env"] == "CHANNEL_CONSOLE_ID" else channel)

    def offline_client():
        client = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        client.wait_until_ready = AsyncMock()
        client.get_channel = Mock(return_value=channel)
        client.get_user = Mock(return_value=author)
        return client

    ctx = SimpleNamespace(author=author, guild=guild, message=SimpleNamespace(delete=AsyncMock()))
    async with offline_client() as original:
        await ticket.setup(original)
        entered, resume = asyncio.Event(), asyncio.Event()
        async def collect(*args, **kwargs):
            entered.set()
            await resume.wait()
            return SimpleNamespace(content="Demande", attachments=[])
        original.wait_for = AsyncMock(side_effect=collect)
        cog = original.get_cog("TicketCog")
        opening = asyncio.create_task(cog.create_ticket.callback(cog, ctx))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await cog.create_ticket.callback(cog, ctx)
        finally:
            resume.set()
            await opening
        original.wait_for.assert_awaited_once()
        channel.send.assert_awaited_once()
        publication = channel.send.await_args.kwargs
        message.embeds = [publication["embed"]]
        view = publication["view"]
        interaction = SimpleNamespace(
            guild=guild, user=staff, channel=channel, message=message, client=original,
            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
        )
        await view.take_ticket.callback(interaction)
        assert view.ticket.staff_id == staff.id

        async def resolve(active_view, client):
            interaction.client = client
            client.wait_for = AsyncMock(return_value=SimpleNamespace(content="Traitement terminé"))
            await active_view.mark_resolved.callback(interaction)
            assert "Traitement terminé" in author.send.await_args.args[0]
            assert author.id not in active_view.cog.tickets[guild.id]
            assert '"tickets": []' in console.messages[0].content

        if not restart:
            await resolve(view, original)
            return

    async with offline_client() as fresh:
        monkeypatch.setattr(type(fresh), "guilds", property(lambda self: [guild]))
        await ticket.setup(fresh)
        await fresh.get_cog("TicketCog").on_ready()
        restored = [v for v in fresh.persistent_views if isinstance(v, ticket.TicketView)]
        assert len(restored) == 1, "Aucune vue de résolution enregistrée pour le ticket ouvert"
        assert restored[0].ticket.staff_id == staff.id
        assert restored[0].take_ticket.disabled
        await fresh.get_cog("TicketCog").create_ticket.callback(fresh.get_cog("TicketCog"), ctx)
        assert "déjà un ticket" in author.send.await_args.args[0]
        await resolve(restored[0], fresh)
