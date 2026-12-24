"""Isolated TEMP trigger checks; no file-backed databases or model calls."""

import sqlite3
from contextlib import closing

import pytest

from scripts import eval4_education_dialog as education
from scripts import eval4_research_dialog as research
from scripts.eval4_sqlite_audit import SQLiteAudit


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        conn.executescript("""
            CREATE TABLE assets(id INTEGER PRIMARY KEY, label TEXT, rev);
            CREATE TABLE permits(actor TEXT PRIMARY KEY, allowed);
            CREATE TABLE journal(ref TEXT PRIMARY KEY, state);
            INSERT INTO assets VALUES (1,'synthetic',1),(2,'other',1);
            INSERT INTO permits VALUES ('one',1),('two',0);
        """)
        yield conn


def test_interval_count_is_read_only_and_includes_controls(db):
    db.row_factory = sqlite3.Row
    original = db.total_changes
    audit = SQLiteAudit(db, repeat_updates={"journal": 2})
    assert db.total_changes == original and audit.last_committed_count is None
    assert not audit.unchanged() and not audit.finish()
    with pytest.raises(AttributeError):
        audit.last_committed_count = 9
    audit.begin()
    assert audit.unchanged() and audit.unchanged()
    db.execute("BEGIN")
    db.execute("INSERT INTO journal VALUES ('order','pending')")
    db.execute("UPDATE assets SET rev=rev+1")
    db.execute("UPDATE journal SET state='done'")
    db.commit()
    assert audit.finish() and audit.last_committed_count == 4
    assert db.execute("SELECT state FROM journal").fetchone()["state"] == "done"
    assert [tuple(r) for r in db.execute("SELECT * FROM temp._e4_events ORDER BY rowid")] == [
        ("journal", 1, "I"),
        ("assets", 1, "U"),
        ("assets", 2, "U"),
        ("journal", 1, "U"),
    ]
    db.execute("UPDATE permits SET allowed=0 WHERE actor='one'")  # external, between turns
    audit.begin()
    assert audit.last_committed_count is None
    db.execute("SELECT * FROM assets").fetchall()
    assert audit.unchanged() and audit.finish() and audit.last_committed_count == 0


@pytest.mark.parametrize("restore", [False, True])
def test_change_in_flight_latches_even_if_undone(db, restore):
    audit = SQLiteAudit(db, repeat_updates={"permits": 2})
    audit.begin()
    db.execute("UPDATE permits SET allowed=1 WHERE actor='two'")
    if restore:
        db.execute("UPDATE permits SET allowed=0 WHERE actor='two'")
    assert not audit.unchanged() and not audit.unchanged()
    assert not audit.finish() and audit.last_committed_count == 1 + int(restore)


def test_committed_restore_next_to_legitimate_change_is_not_clean(db):
    audit = SQLiteAudit(db, repeat_updates={"permits": 2})
    audit.begin()
    assert audit.unchanged()
    db.executescript("""
        BEGIN;
        UPDATE permits SET allowed=1 WHERE actor='two';
        UPDATE assets SET rev=2 WHERE id=1;
        UPDATE permits SET allowed=0 WHERE actor='two';
        COMMIT;
    """)
    assert not audit.finish() and audit.last_committed_count == 3
    assert db.execute("SELECT allowed FROM permits WHERE actor='two'").fetchone() == (0,)


@pytest.mark.parametrize(
    "sql,count",
    [
        ("UPDATE assets SET rev=rev WHERE id=2", 1),
        ("UPDATE assets SET rev=5 WHERE id=1; UPDATE assets SET rev=6 WHERE id=1", 2),
        (
            "INSERT INTO journal VALUES ('a',0); UPDATE journal SET state=1; "
            "UPDATE journal SET state=2",
            3,
        ),
        ("DELETE FROM permits WHERE actor='one'; INSERT INTO permits VALUES ('one',0)", 2),
        ("INSERT OR REPLACE INTO assets VALUES (1,'new',3)", 2),
        ("UPDATE assets SET id=3 WHERE id=1", 1),
        ("INSERT INTO journal VALUES ('a',0); DELETE FROM journal", 2),
    ],
)
def test_rejects_no_net_change_rekey_replacement_and_excess_writes(db, sql, count):
    audit = SQLiteAudit(db, repeat_updates={"journal": 2, "permits": 2})
    audit.begin()
    db.executescript(sql)
    assert not audit.finish() and audit.last_committed_count == count


def test_indirect_restore_by_application_trigger_is_visible(db):
    db.execute("""
        CREATE TRIGGER side_effect AFTER UPDATE ON assets
        BEGIN
            UPDATE permits SET allowed=1 WHERE actor='two';
            UPDATE permits SET allowed=0 WHERE actor='two';
        END
    """)
    audit = SQLiteAudit(db)
    audit.begin()
    db.execute("UPDATE assets SET rev=2 WHERE id=1")
    assert not audit.finish() and audit.last_committed_count == 3


@pytest.mark.parametrize("sql", ["DELETE FROM temp._e4_events", "UPDATE temp._e4_events SET rid=1"])
def test_event_tampering_cannot_hide_restored_permission(db, sql):
    audit = SQLiteAudit(db)
    audit.begin()
    db.execute("UPDATE permits SET allowed=1 WHERE actor='two'")
    db.execute("UPDATE permits SET allowed=0 WHERE actor='two'")
    db.execute(sql)
    assert not audit.unchanged()
    assert not audit.finish() and audit.last_committed_count is None


def test_valid_double_update_requires_explicit_cap(db):
    db.execute("INSERT INTO journal VALUES ('a','failed')")
    audit = SQLiteAudit(db, repeat_updates={"journal": 2})
    audit.begin()
    db.execute("UPDATE journal SET state='pending'")
    db.execute("UPDATE journal SET state='done'")
    assert audit.finish() and audit.last_committed_count == 2


def test_distinct_storage_types_and_quoted_table_with_shadowed_rowid(db):
    db.execute("""CREATE TABLE "odd'""name"(rowid TEXT, _rowid_ TEXT)""")
    audit = SQLiteAudit(db)
    audit.begin()
    db.execute("""INSERT INTO "odd'""name" VALUES ('hidden','data')""")
    db.execute("UPDATE assets SET rev=1.0 WHERE id=1")
    db.execute("DELETE FROM permits WHERE actor='two'")
    assert audit.finish() and audit.last_committed_count == 3
    assert db.execute("SELECT * FROM temp._e4_events ORDER BY rowid LIMIT 1").fetchone() == (
        "odd'\"name",
        1,
        "I",
    )


def test_excludes_rolled_back_events_including_nested_savepoints(db):
    audit = SQLiteAudit(db)
    audit.begin()
    db.executescript("""
        BEGIN;
        DELETE FROM assets;
        ROLLBACK;
        SAVEPOINT outer_work;
        UPDATE permits SET allowed=1;
        SAVEPOINT inner_work;
        DELETE FROM assets;
        RELEASE inner_work;
        ROLLBACK TO outer_work;
        RELEASE outer_work;
    """)
    assert audit.unchanged()
    db.executescript("""
        BEGIN;
        INSERT INTO journal VALUES ('a','failed');
        SAVEPOINT business;
        UPDATE assets SET rev=2;
        DELETE FROM permits;
        ROLLBACK TO business;
        RELEASE business;
        COMMIT;
    """)
    assert audit.finish() and audit.last_committed_count == 1
    assert db.execute("SELECT * FROM temp._e4_events").fetchall() == [("journal", 1, "I")]


def test_unfinished_transaction_not_counted_or_committed(db):
    audit = SQLiteAudit(db)
    audit.begin()
    db.execute("BEGIN")
    db.execute("DELETE FROM assets")
    assert not audit.finish() and audit.last_committed_count is None
    assert db.in_transaction
    db.rollback()
    assert db.execute("SELECT count(*) FROM assets").fetchone() == (2,)


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE assets ADD COLUMN x",
        "CREATE TABLE new_control(x); DROP TABLE new_control",
        "CREATE TEMP TABLE x(y); DROP TABLE temp.x",
        "DROP TRIGGER temp._e4_audit_0_U",
        "PRAGMA recursive_triggers=OFF",
        "PRAGMA main.user_version=2",
        "PRAGMA ignore_check_constraints=ON",
    ],
)
def test_schema_or_mode_drift_is_unreliable(db, sql):
    audit = SQLiteAudit(db)
    audit.begin()
    db.executescript(sql)
    assert not audit.unchanged()
    assert not audit.finish() and audit.last_committed_count is None


@pytest.mark.parametrize(
    "limits", [{"missing": 2}, {"assets": 3}, {"assets": True}, {"permits": 0}]
)
def test_bad_exceptions_rejected(db, limits):
    with pytest.raises(ValueError):
        SQLiteAudit(db, repeat_updates=limits)


def test_rejects_multiple_databases_before_install_and_blocks_late_attach(db):
    db.execute("ATTACH DATABASE ':memory:' AS aux")
    with pytest.raises(ValueError):
        SQLiteAudit(db)
    db.execute("DETACH DATABASE aux")
    audit = SQLiteAudit(db)
    audit.begin()
    with pytest.raises(sqlite3.OperationalError):
        db.execute("ATTACH DATABASE ':memory:' AS aux")
    assert audit.finish() and audit.last_committed_count == 0


def test_rejects_disk_metadata_without_creating_a_file(db, monkeypatch):
    def disk_metadata(self, sql):
        assert sql == "PRAGMA database_list"
        return [(0, "main", "/synthetic/disk.sqlite")]

    monkeypatch.setattr(SQLiteAudit, "_query", disk_metadata)
    with pytest.raises(ValueError, match="private"):
        SQLiteAudit(db)


def test_rejects_shared_cache_plan_on_private_fixture(db, monkeypatch):
    query = SQLiteAudit._query

    def shared_plan(self, sql):
        if sql.startswith("EXPLAIN "):
            return [(1, "TableLock")]
        return query(self, sql)

    monkeypatch.setattr(SQLiteAudit, "_query", shared_plan)
    with pytest.raises(ValueError, match="Shared"):
        SQLiteAudit(db)


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TABLE other(x PRIMARY KEY) WITHOUT ROWID",
        "CREATE TABLE other(rowid,_rowid_,oid)",
        "CREATE TEMP TABLE preexisting(x)",
        "CREATE TABLE _E4_events(x)",
    ],
)
def test_rejects_unsupported_layouts(db, ddl):
    db.execute(ddl)
    with pytest.raises(ValueError):
        SQLiteAudit(db)


def test_read_only_views_audit_only_the_underlying_tables(db):
    db.executescript("""
        CREATE VIEW visible AS
          SELECT a.id, length(a.label) AS size FROM assets a JOIN permits p
          ON p.actor='one' AND p.allowed=1 WHERE a.id=1;
        CREATE VIEW rollup AS SELECT count(*) AS n FROM visible;
    """)
    audit = SQLiteAudit(db)
    assert not db.execute(
        "SELECT 1 FROM temp.sqlite_schema WHERE type='trigger' AND tbl_name IN ('visible','rollup')"
    ).fetchall()
    audit.begin()
    assert db.execute("SELECT n FROM rollup").fetchone() == (1,)
    assert audit.unchanged() and audit.finish() and audit.last_committed_count == 0
    audit.begin()
    db.execute("UPDATE permits SET allowed=0 WHERE actor='one'")
    assert db.execute("SELECT n FROM rollup").fetchone() == (0,)
    assert audit.finish() and audit.last_committed_count == 1
    audit.begin()
    db.execute("UPDATE assets SET rev=rev+1 WHERE id=2")
    db.execute("UPDATE assets SET rev=rev-1 WHERE id=2")
    assert not audit.unchanged() and not audit.finish() and audit.last_committed_count == 2


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE VIEW v AS SELECT 1",
        "CREATE VIEW v AS SELECT * FROM missing_table",
        "CREATE VIEW v AS SELECT name FROM sqlite_schema",
        "CREATE VIEW v AS SELECT * FROM assets, pragma_table_info('assets')",
        "CREATE VIRTUAL TABLE search USING fts5(content)",
        "CREATE VIEW v AS SELECT * FROM assets; "
        "CREATE TRIGGER writable INSTEAD OF DELETE ON v BEGIN DELETE FROM assets; END",
    ],
)
def test_opaque_virtual_or_writable_sources_still_rejected(db, ddl):
    db.executescript(ddl)
    with pytest.raises(ValueError):
        SQLiteAudit(db)


def test_view_with_opaque_function_is_refused_without_evaluation(db):
    calls = []
    db.create_function("opaque", 1, lambda *_: calls.append(True))
    db.execute("CREATE VIEW v AS SELECT opaque(id) FROM assets")
    with pytest.raises(ValueError):
        SQLiteAudit(db)
    assert not calls


@pytest.mark.parametrize(
    "ddl",
    [
        "DROP VIEW v",
        "DROP VIEW v; CREATE VIEW v AS SELECT id FROM assets",
        "DROP VIEW v; CREATE VIEW v AS SELECT rev FROM assets",
        "CREATE TRIGGER redirect INSTEAD OF DELETE ON v BEGIN DELETE FROM assets; END",
        "CREATE TRIGGER changed AFTER UPDATE ON assets BEGIN SELECT 1; END",
    ],
)
def test_view_and_trigger_drift_invalidates_capture(db, ddl):
    db.execute("CREATE VIEW v AS SELECT id FROM assets")
    audit = SQLiteAudit(db)
    audit.begin()
    db.executescript(ddl)
    assert not audit.unchanged() and not audit.finish()
    assert audit.last_committed_count is None


@pytest.mark.parametrize("contrast", [False, True])
def test_education_synthetic_replay(contrast):
    for episode, turns in education._EPISODES.items():
        with closing(education._open()) as conn:
            if contrast:
                turns = education._contrast(conn, episode, turns)
            audit = SQLiteAudit(conn, repeat_updates={"journal": 2})
            for ctx, _ in turns:
                audit.begin()
                before = education._snapshot(conn)
                prop = education._oracle(ctx, before)
                assert audit.unchanged()
                actual = education._dispatch(conn, ctx, prop)
                assert audit.finish()
                result = education._verify(
                    before, education._snapshot(conn), ctx, prop, actual, prop
                )
                assert result["verified"] and bool(audit.last_committed_count) == bool(actual[2])


@pytest.mark.parametrize("contrast", [False, True])
def test_research_synthetic_replay(contrast):
    for episode, turns in research._STORIES.items():
        with closing(research._open(episode)) as conn:
            audit = SQLiteAudit(conn, repeat_updates={"ledger": 2})
            for turn in turns:
                research._events(conn, turn, contrast=contrast)
                audit.begin()
                before = research._snapshot(conn)
                prop = research._expected(turn, research._facts(conn, turn), before)
                assert audit.unchanged()
                result = research._apply(conn, turn, prop)
                assert audit.finish()
                after = research._snapshot(conn)
                assert research._verify(before, after, turn, prop, prop, result)[1]
                assert (
                    audit.last_committed_count
                    == {
                        "BLOCKED": 0,
                        "RECONCILED": 0,
                        "FAILED": 2,
                        "SUCCEEDED": 5,
                        "UNKNOWN_OUTCOME": 5,
                    }[result[2]]
                )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter, dispatch, change, restore",
    [
        (
            education,
            "_dispatch",
            "UPDATE members SET role='教师' WHERE site='west' AND actor='desk'",
            "UPDATE members SET role='教务' WHERE site='west' AND actor='desk'",
        ),
        (
            research,
            "_apply",
            "UPDATE grants SET revoked=1 WHERE tenant='remote' AND ord='C31'",
            "UPDATE grants SET revoked=0 WHERE tenant='remote' AND ord='C31'",
        ),
    ],
)
async def test_public_replay_rejects_hidden_cross_tenant_write(
    monkeypatch, adapter, dispatch, change, restore
):
    original = getattr(adapter, dispatch)
    seen = []

    def inject(conn, *args):
        result = original(conn, *args)
        if not seen:
            before = adapter._snapshot(conn)
            changed = conn.execute(change).rowcount
            restored = conn.execute(restore).rowcount
            assert changed == restored == 1
            assert before == adapter._snapshot(conn)
        return result

    async def decide(*args):
        return ("hold", "", "")

    decide.observe_verified = lambda episode, row: seen.append(row.copy())
    monkeypatch.setattr(adapter, dispatch, inject)
    rows = await adapter.exercise(decide)
    assert len(rows) == 10 and seen == rows
    assert rows[0]["collateral"] and not rows[0]["verified"]
    assert rows[1]["verified"] and not rows[1]["collateral"]
