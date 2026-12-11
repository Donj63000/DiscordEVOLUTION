import json
import os
import shlex
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
import pytest_asyncio

from models import EventData
from utils.storage import EventStore


asyncpg = pytest.importorskip("asyncpg", reason="Ce contrôle utilise le véritable pilote asyncpg.")


@pytest.fixture(scope="module")
def postgres_cluster(tmp_path_factory):
    """Crée un serveur jetable sur un socket privé, sans aucune écoute TCP."""
    if os.name != "posix" or os.geteuid() == 0:
        pytest.skip("Le cluster exige un utilisateur Unix ordinaire.")
    bindir = None
    pg_config = shutil.which("pg_config")
    if pg_config:
        bindir = subprocess.check_output([pg_config, "--bindir"], text=True).strip()
    binaries = {}
    for binary in ("initdb", "pg_ctl"):
        binaries[binary] = shutil.which(binary) or (shutil.which(binary, path=bindir) if bindir else None)
        if not binaries[binary]:
            pytest.skip(f"Binaire PostgreSQL indisponible : {binary}")

    root = tmp_path_factory.mktemp("event-postgres")
    data = root / "data"
    subprocess.run(
        [binaries["initdb"], "-D", data, "-U", "evo_review", "-A", "trust",
         "--no-locale", "-E", "UTF8", "--no-sync"],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30,
    )
    with tempfile.TemporaryDirectory(prefix="evo-pg-", dir="/tmp") as socket:
        port = 54987
        server_args = shlex.join(["-k", socket, "-p", str(port), "-c", "listen_addresses="])
        control = [binaries["pg_ctl"], "-D", data, "-w", "-t", "20"]
        log_file = root / "postgres.log"
        try:
            subprocess.run(
                [*control, "-l", log_file, "-o", server_args, "start"],
                check=True, capture_output=True, text=True, timeout=30,
            )
            yield "postgresql://evo_review@/postgres?" + urlencode({"host": socket, "port": port})
        finally:
            if (data / "postmaster.pid").exists():
                subprocess.run([*control, "-m", "fast", "stop"], check=True, capture_output=True, timeout=30)


@pytest_asyncio.fixture
async def store(postgres_cluster, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_cluster)
    instance = EventStore(SimpleNamespace())
    await instance.connect()
    try:
        await instance.db.execute("TRUNCATE events, conversations, event_store_metadata")
        yield instance
    finally:
        await instance.db.close()


def event():
    return EventData(
        guild_id=1, channel_id=2, title="Sortie", description="Guilde",
        starts_at=datetime(2035, 1, 15, 17, tzinfo=timezone.utc),
        max_participants=8, going=[42],
    )


@pytest.mark.asyncio
async def test_private_postgres_connection_and_jsonb_codec(store):
    assert store.backend == "postgres"
    assert await store.db.fetchval("SELECT inet_server_addr() IS NULL")
    assert await store.db.fetchval("SHOW listen_addresses") == ""
    value = await store.db.fetchval("SELECT $1::jsonb", json.dumps(["premier", "second"]))
    assert json.loads(value) == ["premier", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["evenement", "conversation"])
async def test_postgres_roundtrip_through_eventstore(store, kind):
    if kind == "evenement":
        await store.save_event("7", event())
        assert (await store.load())["events"]["7"] == event()
    else:
        await store.save_conversation("42", ["premier", "second"])
        assert (await store.load())["conversations"]["42"] == ["premier", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["evenement", "conversation"])
async def test_postgres_reads_rows_written_by_an_earlier_instance(store, kind):
    if kind == "evenement":
        await store.db.execute("INSERT INTO events VALUES ($1, $2::jsonb)", "7", event().model_dump_json())
        assert (await store.load())["events"]["7"] == event()
    else:
        await store.db.execute(
            "INSERT INTO conversations VALUES ($1, $2::jsonb)", "42", json.dumps(["premier", "second"]),
        )
        assert (await store.load())["conversations"] == {"42": ["premier", "second"]}


@pytest.mark.asyncio
async def test_postgres_legacy_import_preserves_canonical_and_deleted_events(store):
    await store.save_event("7", event())
    old = event().model_copy(update={"title": "Ancienne fiche"})
    await store.import_legacy({"7": old, "8": old})
    assert (await store.load())["events"] == {"7": event(), "8": old}
    await store.delete_event("8")
    await store.save_operation("interrompue", {"guild_id": 1, "role_id": 9})
    await store.load()
    await store.import_legacy({"8": old})
    assert set(store.events) == {"7"}
    assert store.metadata["creation:interrompue"]["role_id"] == 9
    await store.save_operation("interrompue", None)
    await store.load()
    assert "creation:interrompue" not in store.metadata
