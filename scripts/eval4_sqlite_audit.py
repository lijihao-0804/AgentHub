"""Committed local write checks for small, single-owner, synthetic SQLite replays.

Install after seeding a fresh :memory: database, outside a transaction. Standalone
intervals can start after external events. Continuous episodes retain the previous
row and trigger history and require an explicit delta for each external event.
This does not prove dispatch, authorization or success.
The trusted harness dedicates its connection and empty TEMP schema to this
replay. Installation uses in-memory TEMP storage, enables recursive triggers
and disables ATTACH. Only ordinary SQL DML is in scope, not incremental BLOB
I/O, external services or replacing a connection.
"""

import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from hashlib import sha256


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _fingerprint(row):
    return sha256(repr(row).encode()).digest()


class SQLiteAudit:
    """A turn-local row-delta check backed by transactional TEMP triggers.

    The default limit is one event per table and rowid. Only explicit limits
    of two allow insert/update or update/update on a row with a net change.
    """

    def __init__(
        self,
        db: sqlite3.Connection,
        *,
        repeat_updates: dict[str, int] | None = None,
        continuous: bool = False,
    ):
        if type(continuous) is not bool:
            raise TypeError("Expected a boolean continuity mode")
        if type(db) is not sqlite3.Connection:
            raise TypeError("SQLiteAudit requires a private sqlite3 connection")
        self._db = db
        self._cursor = db.cursor()
        self._cursor.row_factory = None
        self._before = None
        self._count = None
        self._check_connection()
        if self._query("SELECT 1 FROM temp.sqlite_schema LIMIT 1"):
            raise ValueError("SQLiteAudit requires an unused TEMP schema")
        self._tables = self._rowids()
        self._limits = dict(repeat_updates) if repeat_updates is not None else {}
        if not self._limits.keys() <= self._tables.keys() or any(
            type(n) is not int or n not in (1, 2) for n in self._limits.values()
        ):
            raise ValueError("Invalid per-table write limit")

        # TEMP must not spill to disk. Make implicit REPLACE deletions observable.
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        self._query("PRAGMA temp_store=MEMORY")
        self._query("PRAGMA recursive_triggers=ON")
        self._install()
        self._schema = self._layout()
        self._checkpoint = self._capture() if continuous else None

    @property
    def continuous(self) -> bool:
        return self._checkpoint is not None

    @property
    def last_committed_count(self) -> int | None:
        """Committed row events, including control rows. None without a reliable interval."""
        return self._count

    def _query(self, statement):
        return self._cursor.execute(statement).fetchall()

    def _check_connection(self):
        db = self._db
        if (
            db.in_transaction
            or db.text_factory is not str
            or self._query("PRAGMA database_list")
            not in ([(0, "main", "")], [(0, "main", ""), (1, "temp", "")])
            or self._query("PRAGMA main.journal_mode") != [("memory",)]
            or self._query("PRAGMA main.locking_mode") != [("exclusive",)]
            or not db.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER)
        ):
            raise ValueError("Expected one idle private in-memory SQLite database")

    def _rowids(self):
        tables = {}
        views = []
        for schema, name, kind, _, without_rowid, _ in self._query("PRAGMA main.table_list"):
            if schema != "main" or name == "sqlite_schema":
                continue
            if kind == "view" and name.lower() != "_e4_events":
                views.append(name)
                continue
            if (
                kind != "table"
                or without_rowid
                or name.lower().startswith("sqlite_")
                or name.lower() == "_e4_events"
            ):
                raise ValueError("Only ordinary application rowid tables are supported")
            table = _quote(name)
            # Shared-cache in-memory URIs also have an empty database_list path.
            plan = self._query(f"EXPLAIN SELECT * FROM main.{table}")
            if any(op[1] == "TableLock" for op in plan):
                raise ValueError("Shared-cache databases are not supported")
            cols = {r[1].lower() for r in self._query(f"PRAGMA main.table_xinfo({table})")}
            alias = next((x for x in ("rowid", "_rowid_", "oid") if x not in cols), None)
            if not alias:
                raise ValueError("Inaccessible SQLite rowid")
            tables[name] = alias
        if not tables:
            raise ValueError("Initialize application tables before installing the audit")
        if views:
            self._check_views(views)
        return tables

    def _check_views(self, views):
        # Views stay in the schema fingerprint but never get row triggers.
        # An INSTEAD OF trigger would make a view a separate write interface.
        if self._query("""
            SELECT 1 FROM main.sqlite_schema v JOIN main.sqlite_schema t
              ON t.tbl_name=v.name COLLATE NOCASE
            WHERE v.type='view' AND t.type='trigger' LIMIT 1
        """):
            raise ValueError("Only read-only SQLite views are supported")
        roots = {
            r[0]
            for r in self._query("""
            SELECT rootpage FROM main.sqlite_schema WHERE type IN ('table','index')
        """)
        }
        functions = self._query("PRAGMA function_list")
        builtins = {r[0].lower() for r in functions if r[1]}
        builtins -= {r[0].lower() for r in functions if not r[1]}
        builtins.discard("load_extension")
        for name in views:
            # Compile, never evaluate, even for nested views. SQLite OpenRead
            # and ReopenIdx use P2 for a b-tree root and P3 for the database.
            try:
                plan = self._query(f"EXPLAIN SELECT * FROM main.{_quote(name)}")
            except sqlite3.Error:
                raise ValueError("Unresolvable SQLite view") from None
            reads = [(r[3], r[4]) for r in plan if r[1] in ("OpenRead", "ReopenIdx")]
            calls = {
                str(r[5]).rsplit("(", 1)[0].lower()
                for r in plan
                if r[1] in ("Function", "PureFunc", "AggStep", "AggFinal", "AggValue", "AggInverse")
            }
            if (
                not reads
                or not calls <= builtins
                or any(schema != 0 or root not in roots for root, schema in reads)
                or any(r[1] == "VOpen" for r in plan)
            ):
                raise ValueError("Views must read ordinary application tables only")

    def _install(self):
        self._query("SAVEPOINT install_audit")
        try:
            self._query("CREATE TEMP TABLE _e4_events(tab TEXT, rid INTEGER, op TEXT)")
            # Erasing or rewriting a record leaves a transactional marker even
            # if a changed business row has already been restored.
            for event in ("DELETE", "UPDATE"):
                self._query(f"""
                    CREATE TEMP TRIGGER _e4_guard_{event} AFTER {event} ON _e4_events
                    BEGIN
                      INSERT INTO _e4_events VALUES ('_e4_events', OLD.rowid, '{event[0]}');
                    END
                """)
            for number, (name, alias) in enumerate(self._tables.items()):
                literal = name.replace("'", "''")
                for event in ("INSERT", "UPDATE", "DELETE"):
                    op = event[0]
                    source = "NEW" if op == "I" else "OLD"
                    self._query(f"""
                        CREATE TEMP TRIGGER _e4_audit_{number}_{op}
                        AFTER {event} ON main.{_quote(name)}
                        BEGIN
                          INSERT INTO _e4_events VALUES ('{literal}', {source}.{alias}, '{op}');
                        END
                    """)
        except Exception:
            self._query("ROLLBACK TO install_audit")
            raise
        finally:
            self._query("RELEASE install_audit")

    def _layout(self):
        self._check_connection()
        if (
            self._query("PRAGMA temp_store") != [(2,)]
            or self._query("PRAGMA recursive_triggers") != [(1,)]
            or self._query("PRAGMA writable_schema") != [(0,)]
            or self._db.getlimit(sqlite3.SQLITE_LIMIT_ATTACHED) != 0
        ):
            raise ValueError("Audit settings changed")
        settings = tuple(
            self._query(f"PRAGMA {name}")
            for name in ("foreign_keys", "ignore_check_constraints", "query_only", "trusted_schema")
        )
        schemas = tuple(
            (
                self._query(f"PRAGMA {schema}.schema_version"),
                self._query(f"PRAGMA {schema}.user_version"),
                self._query(f"PRAGMA {schema}.application_id"),
                self._query(f"SELECT * FROM {schema}.sqlite_schema ORDER BY rowid"),
            )
            for schema in ("main", "temp")
        )
        return settings, schemas

    def _capture(self):
        if self._layout() != self._schema:
            raise ValueError("SQLite schema changed")
        # The baseline retains only typed row fingerprints, never business fields.
        rows = {
            (name, row[0]): _fingerprint(row[1:])
            for name, alias in self._tables.items()
            for row in self._query(f"SELECT {alias}, * FROM main.{_quote(name)}")
        }
        events = self._query("SELECT tab,rid,op FROM temp._e4_events ORDER BY rowid")
        if any(
            table not in self._tables or type(rid) is not int or op not in ("I", "U", "D")
            for table, rid, op in events
        ):
            raise ValueError("Invalid SQLite audit history")
        return rows, events

    def _boundary(self):
        if self._before is not None:
            raise RuntimeError("Unfinished SQLite audit interval")
        current = self._capture()
        if self._checkpoint is not None and current != self._checkpoint:
            raise ValueError("SQLite episode continuity lost between observations")
        return current

    @contextmanager
    def external_event(self, change):
        """Permit exactly one declared (table, old tuple or None, new tuple), or no DML."""
        if self._checkpoint is None:
            raise ValueError("External events require continuous audit")
        before, prefix = self._boundary()
        yield
        after, events = self._capture()
        if change is None:
            valid = before == after and prefix == events
        else:
            table, old, new = change
            valid = len(events) == len(prefix) + 1 and events[:-1] == prefix
            if valid:
                name, rid, op = events[-1]
                key = (name, rid)
                valid = (
                    name == table
                    and op == ("I" if old is None else "U")
                    and before.get(key) == (None if old is None else _fingerprint(old))
                    and after == {**before, key: _fingerprint(new)}
                )
        if not valid:
            raise ValueError("Unexpected SQLite external event")
        self._checkpoint = after, events

    def check_terminal(self, *, projected: bool) -> None:
        """Leave visible drift to the final-state comparison, never a hidden restore."""
        if self._before is not None or self._checkpoint is None:
            raise ValueError("Incomplete SQLite episode")
        before, prefix = self._checkpoint
        after, events = self._capture()
        if (after, events) == (before, prefix):
            return
        # Only visible, non-repeated final drift may be reported by the separate
        # goal comparison. A write/restore must not hide behind another change.
        if (
            not projected
            or events[: len(prefix)] != prefix
            or not self._matches(before, after, events[len(prefix) :], {})
        ):
            raise ValueError("SQLite episode continuity lost before final observation")

    def begin(self) -> None:
        """Take the baseline immediately before asking for a proposal."""
        self._count = None
        self._before = self._boundary()
        self._stale = False

    def unchanged(self) -> bool:
        """Even a write followed by a restore invalidates the decision context."""
        if self._before is None or self._stale:
            return False
        try:
            self._stale = self._capture() != self._before
        except (sqlite3.Error, ValueError):
            self._stale = True
        return not self._stale

    def finish(self) -> bool:
        """Accept only bounded committed writes with exactly matching row deltas."""
        if self._before is None:
            return False
        before, prefix = self._before
        self._before = None
        try:
            after, events = self._capture()
        except (sqlite3.Error, ValueError):
            return False
        if events[: len(prefix)] != prefix:
            return False
        if self._checkpoint is not None:
            # Even an interval marked collateral is a measured observation. Keep
            # its exact end state so later turns can still be scored independently.
            self._checkpoint = after, events
        interval = events[len(prefix) :]
        self._count = len(interval)
        return not self._stale and self._matches(before, after, interval, self._limits)

    @staticmethod
    def _matches(before, after, interval, limits):
        """Every committed event must correspond to an allowed, visible row change."""
        writes = defaultdict(str)
        inserted, deleted = set(), set()
        for table, rid, op in interval:
            key = table, rid
            writes[key] += op
            if len(writes[key]) > limits.get(table, 1):
                return False
            if op == "I":
                inserted.add(table)
            if op == "D":
                deleted.add(table)
        # Also reject reinsertion under a fresh rowid. These adapters never
        # legitimately mix deletes and inserts in one table in a single action.
        changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
        if inserted & deleted or changed != writes.keys():
            return False
        for key, ops in writes.items():
            if key not in before:
                valid = ops in ("I", "IU")
            elif key not in after:
                valid = ops == "D"
            else:
                valid = ops in ("U", "UU")
            if not valid:
                return False
        return True
