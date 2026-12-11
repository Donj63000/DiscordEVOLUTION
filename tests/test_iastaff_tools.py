from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from iastaff import IAStaff
from players import PlayersCog


class FakeMember:
    def __init__(self, member_id, display_name):
        self.id = member_id
        self.display_name = display_name
        self.name = display_name
        self.roles = []
        self.add_roles = AsyncMock()
        self.remove_roles = AsyncMock()


class FakeRole:
    def __init__(self, role_id, name):
        self.id = role_id
        self.name = name


class FakeGuild:
    def __init__(self, members=None, roles=None):
        self._members = members or []
        self._roles = roles or []

    def get_member(self, member_id):
        for member in self._members:
            if member.id == member_id:
                return member
        return None

    @property
    def members(self):
        return list(self._members)

    @property
    def roles(self):
        return list(self._roles)

    def get_role(self, role_id):
        for role in self._roles:
            if role.id == role_id:
                return role
        return None


class FakeContext:
    def __init__(self, members=None, roles=None):
        self.channel = SimpleNamespace(id=777)
        self.author = SimpleNamespace(id=111)
        self.guild = FakeGuild(members or [], roles or [])
        self.invoke = AsyncMock()


class StubJobCog:
    def __init__(self):
        self.jobs_data = {}
        self.initialized = True
        self.loaded_guild = None
        self.dumped_guild = None
        self.saved = False

    async def load_from_console(self, guild):
        self.loaded_guild = guild

    async def dump_data_to_console(self, guild):
        self.dumped_guild = guild

    async def initialize_data(self):
        self.initialized = True

    async def update_member_job(self, guild, member_id, display_name, job_name, level, **kwargs):
        entry = self.jobs_data.setdefault(str(member_id), {"name": display_name, "jobs": {}})
        if level is None:
            entry["jobs"].pop(job_name, None)
        else:
            entry["jobs"][job_name] = level
        self.saved = True
        self.dumped_guild = guild

    def save_data_local(self):
        self.saved = True

    def resolve_job_name(self, name):
        low = (name or "").lower()
        if "bijou" in low:
            return "Bijoutier"
        if "paysan" in low:
            return "Paysan"
        return name.title() if name else None

    def suggest_similar_jobs(self, name, limit=6):
        return ["Bijoutier"]

    def get_user_jobs(self, user_id, user_name=None):
        entry = self.jobs_data.get(str(user_id))
        if entry and "jobs" in entry:
            return entry["jobs"]
        if user_name:
            lowered = user_name.lower()
            for data in self.jobs_data.values():
                if data.get("name", "").lower() == lowered:
                    return data.get("jobs", {})
        return {}


class StubPlayersCog:
    def __init__(self):
        self.persos_data = {}
        self.change_mule = AsyncMock(return_value=True)
        self._ensure_initialized = AsyncMock()


@pytest.fixture
def iastaff_tools_cog(monkeypatch):
    monkeypatch.setattr("iastaff.AsyncOpenAI", None)
    bot = SimpleNamespace(
        guilds=[],
        get_channel=lambda _: None,
    )
    bot.wait_until_ready = AsyncMock(return_value=None)
    bot.is_ready = lambda: True
    bot.get_command = lambda name: None
    cog = IAStaff(bot)
    cog.backend = "openai"
    cog.enable_tools = True
    cog.job_stub = None
    cog.players_stub = None

    def get_cog(name: str):
        if name == "JobCog":
            return cog.job_stub
        if name == "PlayersCog":
            return cog.players_stub
        return None

    bot.get_cog = get_cog
    return cog


@pytest.mark.asyncio
async def test_dispatch_command_tool_create_activity_invokes_command(iastaff_tools_cog):
    ctx = FakeContext()
    dummy_command = object()
    iastaff_tools_cog.bot.get_command = lambda name: dummy_command if name == "activite" else None

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "create_activity",
        {"title": "Donjon Blop", "datetime": "16/11/2025 21:00", "description": "6 places"},
    )

    ctx.invoke.assert_awaited_once_with(
        dummy_command,
        action="creer",
        args="Donjon Blop 16/11/2025 21:00 6 places",
    )
    assert "Donjon Blop" in ack


@pytest.mark.asyncio
async def test_dispatch_command_tool_missing_command_raises(iastaff_tools_cog):
    ctx = FakeContext()
    iastaff_tools_cog.bot.get_command = lambda name: None

    with pytest.raises(RuntimeError):
        await iastaff_tools_cog._dispatch_command_tool(ctx, "start_organisation", {})


@pytest.mark.asyncio
async def test_try_chat_with_tools_runs_dispatch_when_tool_call_present(iastaff_tools_cog):
    ctx = FakeContext()
    tool_call = SimpleNamespace(function=SimpleNamespace(name="list_activities", arguments="{}"))
    fake_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[tool_call]))])
    create_mock = AsyncMock(return_value=fake_resp)
    iastaff_tools_cog.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    iastaff_tools_cog._dispatch_command_tool = AsyncMock(return_value="Liste envoyée.")

    messages = [{"role": "user", "content": [{"type": "input_text", "text": "Montre les activités"}]}]
    result = await iastaff_tools_cog._try_chat_with_tools(ctx, messages)

    assert result == "Liste envoyée."
    iastaff_tools_cog._dispatch_command_tool.assert_awaited_once_with(ctx, "list_activities", {})


@pytest.mark.asyncio
async def test_dispatch_command_tool_show_warnings_resolves_member(iastaff_tools_cog):
    member = FakeMember(222, "ModZero")
    ctx = FakeContext(members=[member])
    warnings_cmd = object()
    iastaff_tools_cog.bot.get_command = lambda name: warnings_cmd if name == "warnings" else None

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "show_warnings",
        {"member": "<@222>"},
    )

    ctx.invoke.assert_awaited_once_with(warnings_cmd, member=member)
    assert "ModZero" in ack


@pytest.mark.asyncio
async def test_dispatch_command_tool_stats_enable_handles_group_command(iastaff_tools_cog):
    ctx = FakeContext()
    stats_on_cmd = object()
    iastaff_tools_cog.bot.get_command = lambda name: stats_on_cmd if name == "stats on" else None

    ack = await iastaff_tools_cog._dispatch_command_tool(ctx, "stats_enable", {})

    ctx.invoke.assert_awaited_once_with(stats_on_cmd)
    assert "activée" in ack


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "command", "args"), [
    ("stats_reset", "stats reset", {}),
    ("reset_warnings", "resetwarnings", {"member": "<@222>"}),
])
@pytest.mark.parametrize("saved", [True, False])
async def test_confirmed_reset_reports_persistence(iastaff_tools_cog, tool, command, args, saved):
    member = FakeMember(222, "ModZero")
    ctx = FakeContext(members=[member])
    reset = object()
    iastaff_tools_cog.bot.get_command = lambda name: reset if name == command else None
    ctx.invoke.return_value = saved

    await iastaff_tools_cog._dispatch_command_tool(ctx, tool, args)
    ctx.invoke.assert_not_awaited()
    nonce, = iastaff_tools_cog.pending_confirmations
    reply = await iastaff_tools_cog._confirm_pending_action(ctx, nonce)

    ctx.invoke.assert_awaited_once_with(reset, **({"member": member} if args else {}))
    if saved:
        assert "réinitialisé" in reply
    else:
        assert "#console" in reply
        assert "réinitialisé" not in reply


@pytest.mark.asyncio
async def test_dispatch_command_tool_job_lookup_profession_passes_positionals(iastaff_tools_cog):
    ctx = FakeContext()
    job_cmd = object()
    iastaff_tools_cog.bot.get_command = lambda name: job_cmd if name == "job" else None
    iastaff_tools_cog._summarize_job_profession = AsyncMock(return_value="Il y a 2 bijoutiers.")

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "job_lookup_profession",
        {"profession": "paysan"},
    )

    ctx.invoke.assert_awaited_once_with(job_cmd, "paysan")
    assert "- `!job paysan`" in ack
    assert "Il y a 2 bijoutiers." in ack


@pytest.mark.asyncio
async def test_dispatch_command_tool_start_event_requires_details(iastaff_tools_cog):
    ctx = FakeContext()
    event_cmd = object()
    iastaff_tools_cog.bot.get_command = lambda name: event_cmd if name == "event" else None

    with pytest.raises(RuntimeError):
        await iastaff_tools_cog._dispatch_command_tool(ctx, "start_event", {"title": "Raid"})


@pytest.mark.asyncio
async def test_dispatch_command_tool_start_event_formats_summary(iastaff_tools_cog):
    ctx = FakeContext()
    event_cmd = object()
    iastaff_tools_cog.bot.get_command = lambda name: event_cmd if name == "event" else None

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "start_event",
        {"title": "Raid Café", "date_time": "Samedi 21h", "description": "Farm de guilde."},
    )

    ctx.invoke.assert_awaited_once_with(event_cmd)
    assert "Commandes exécutées" in ack
    assert "Raid Café" in ack
    assert "Samedi 21h" in ack


def test_format_command_summary_includes_commands(iastaff_tools_cog):
    summary = iastaff_tools_cog._format_command_summary(["!job liste"], "OK")
    assert "Commandes exécutées" in summary
    assert "- `!job liste`" in summary
    assert "OK" in summary


@pytest.mark.asyncio
async def test_summarize_job_profession_lists_members(iastaff_tools_cog):
    member = FakeMember(222, "ModZero")
    ctx = FakeContext(members=[member])
    stub = StubJobCog()
    stub.jobs_data = {
        str(member.id): {"name": member.display_name, "jobs": {"Bijoutier": 80}},
        "custom": {"name": "Gamma", "jobs": {"Bijoutier": 40}},
    }
    iastaff_tools_cog.job_stub = stub

    summary = await iastaff_tools_cog._summarize_job_profession(ctx, "bijoutier")

    assert "Il y a **2**" in summary
    assert "ModZero" in summary
    assert "Gamma" in summary


@pytest.mark.asyncio
async def test_summarize_job_player_uses_member_lookup(iastaff_tools_cog):
    member = FakeMember(333, "Crafter")
    ctx = FakeContext(members=[member])
    stub = StubJobCog()
    stub.jobs_data = {
        str(member.id): {"name": member.display_name, "jobs": {"Bijoutier": 90, "Paysan": 50}}
    }
    iastaff_tools_cog.job_stub = stub

    summary = await iastaff_tools_cog._summarize_job_player(ctx, "<@333>")

    assert "Crafter" in summary
    assert "Bijoutier" in summary
    assert "Paysan" in summary


@pytest.mark.asyncio
async def test_set_member_job_updates_target(iastaff_tools_cog):
    member = FakeMember(444, "Diso-Team")
    ctx = FakeContext(members=[member])
    stub = StubJobCog()
    stub.jobs_data = {}
    iastaff_tools_cog.job_stub = stub

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "set_member_job",
        {"member": "<@444>", "job": "Bucheron", "level": 80},
    )

    entry = stub.jobs_data[str(member.id)]
    assert entry["jobs"]["Bucheron"] == 80
    assert "Bucheron" in ack


@pytest.mark.asyncio
async def test_remove_member_job_handles_missing(iastaff_tools_cog):
    member = FakeMember(555, "Crafter")
    ctx = FakeContext(members=[member])
    stub = StubJobCog()
    stub.jobs_data = {str(member.id): {"name": member.display_name, "jobs": {"Bijoutier": 60}}}
    iastaff_tools_cog.job_stub = stub

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "remove_member_job",
        {"member": "Crafter", "job": "Bijoutier"},
    )

    assert "retir" in ack
    assert "Bijoutier" not in stub.jobs_data[str(member.id)]["jobs"]


@pytest.mark.asyncio
async def test_add_member_mule_creates_entry(iastaff_tools_cog):
    member = FakeMember(666, "Diso-Team")
    ctx = FakeContext(members=[member])
    stub_players = StubPlayersCog()
    iastaff_tools_cog.players_stub = stub_players

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "add_member_mule",
        {"member": "Diso-Team", "mule": "Diso-Farm"},
    )

    assert "Diso-Farm" in ack
    stub_players.change_mule.assert_awaited_once_with(member.id, member.display_name, "Diso-Farm", add=True, guild=ctx.guild)


@pytest.mark.asyncio
async def test_remove_member_mule_updates_data(iastaff_tools_cog):
    member = FakeMember(777, "Krosmo")
    ctx = FakeContext(members=[member])
    stub_players = StubPlayersCog()
    stub_players.persos_data = {
        str(member.id): {"discord_name": member.display_name, "main": "MainChar", "mules": ["Diso-Farm"]}
    }
    iastaff_tools_cog.players_stub = stub_players

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "remove_member_mule",
        {"member": "Krosmo", "mule": "Diso-Farm"},
    )

    assert "retirée" in ack
    stub_players.change_mule.assert_awaited_once_with(member.id, member.display_name, "Diso-Farm", add=False, guild=ctx.guild)


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "initial_mules", "confirmation"), [
    ("add_member_mule", [], "ajoutée"),
    ("remove_member_mule", ["Diso-Farm"], "retirée"),
])
async def test_mule_tool_requires_console_before_success(
    iastaff_tools_cog, monkeypatch, tool, initial_mules, confirmation,
):
    member = FakeMember(666, "Diso-Team")
    ctx = FakeContext(members=[member])
    players = PlayersCog(iastaff_tools_cog.bot)
    players.initialized = True
    member_key = str(member.id)
    players.persos_data[member_key] = {
        "discord_name": member.display_name, "main": "Diso", "mules": list(initial_mules),
    }
    monkeypatch.setattr(players, "_resolve_console_channel", AsyncMock(return_value=None))
    monkeypatch.setattr("players.sauvegarder_donnees", lambda data: None)
    iastaff_tools_cog.players_stub = players
    call = SimpleNamespace(function=SimpleNamespace(
        name=tool, arguments='{"member": "Diso-Team", "mule": "Diso-Farm"}',
    ))
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))])
    iastaff_tools_cog.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=response))),
    )

    ack = await iastaff_tools_cog._try_chat_with_tools(ctx, [{"role": "user", "content": "Ma mule"}])

    assert f"Mule **Diso-Farm** {confirmation}" not in ack
    assert "#console" in ack
    assert players.persos_data[member_key]["mules"] == initial_mules


@pytest.mark.asyncio
async def test_staff_mule_requires_an_unambiguous_discord_identity(iastaff_tools_cog):
    first, second = FakeMember(101, "Même-nom"), FakeMember(202, "Même-nom")
    ctx = FakeContext(members=[first, second])
    players = StubPlayersCog()
    iastaff_tools_cog.players_stub = players
    with pytest.raises(RuntimeError, match="identifiant Discord"):
        await iastaff_tools_cog._dispatch_command_tool(
            ctx, "add_member_mule", {"member": "Même-nom", "mule": "Diso-Farm"},
        )
    players.change_mule.assert_not_awaited()
    players.change_mule.return_value = False
    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx, "add_member_mule", {"member": "<@202>", "mule": "Diso-Farm"},
    )
    players.change_mule.assert_awaited_once_with(second.id, second.display_name, "Diso-Farm", add=True, guild=ctx.guild)
    assert "déjà enregistrée" in ack


@pytest.mark.asyncio
async def test_run_bot_command_invokes_generic_command(iastaff_tools_cog):
    ctx = FakeContext()
    dummy_command = object()
    iastaff_tools_cog.bot.get_command = lambda name: dummy_command if name == "job" else None

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "run_bot_command",
        {"command": "job", "positional_args": ["liste"], "keyword_args": {"foo": "bar"}},
        skip_confirmation=True,
    )

    ctx.invoke.assert_awaited_once_with(dummy_command, "liste", foo="bar")
    assert "!job" in ack


@pytest.mark.asyncio
async def test_run_bot_command_requires_confirmation_by_default(iastaff_tools_cog):
    ctx = FakeContext()
    dummy_command = object()
    iastaff_tools_cog.bot.get_command = lambda name: dummy_command if name == "job" else None

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "run_bot_command",
        {"command": "job", "positional_args": ["liste"]},
    )

    assert "Action sensible" in ack
    assert iastaff_tools_cog.pending_confirmations
    ctx.invoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["clear", "annonce-verifier"])
async def test_run_bot_command_blocks_dangerous_commands(iastaff_tools_cog, command):
    ctx = FakeContext()
    iastaff_tools_cog.bot.get_command = lambda name: object()

    with pytest.raises(RuntimeError, match="Commande interdite"):
        await iastaff_tools_cog._dispatch_command_tool(
            ctx,
            "run_bot_command",
            {"command": command},
            skip_confirmation=True,
        )
    ctx.invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_grant_role_adds_role(iastaff_tools_cog):
    member = FakeMember(888, "Clody")
    role = FakeRole(999, "Staff")
    ctx = FakeContext(members=[member], roles=[role])

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "grant_role",
        {"member": "<@888>", "role": "<@&999>"},
    )

    member.add_roles.assert_awaited_once()
    assert "Staff" in ack


@pytest.mark.asyncio
async def test_revoke_role_handles_missing_role(iastaff_tools_cog):
    member = FakeMember(889, "Dwzo")
    role = FakeRole(998, "Validé")
    member.roles.append(role)
    ctx = FakeContext(members=[member], roles=[role])

    ack = await iastaff_tools_cog._dispatch_command_tool(
        ctx,
        "revoke_role",
        {"member": "Dwzo", "role": "Validé"},
        skip_confirmation=True,
    )

    member.remove_roles.assert_awaited_once()
    assert "retiré" in ack
