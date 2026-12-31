"""SQLAlchemy persistence for immutable workflows and append-only human reactions.

One local service process owns the worker queue. On restart, queued automatic runs are
kept to resume and all other incomplete runs fail as interrupted. Automatic retry
eligibility is derived from saved failures. Workflow and input JSON are never updated.
"""
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
from unicodedata import normalize
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import (
    JSON, Boolean, Identity, Integer, Index, ForeignKey, and_, bindparam, case, cast, delete,
    false, or_, String, Text,
    UniqueConstraint, create_engine, event, func, inspect, literal_column, select, update,
)
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, TimeoutError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, aliased, load_only, mapped_column
from sqlalchemy.pool import QueuePool
from sqlalchemy.schema import CreateColumn
from sqlalchemy.sql.expression import ColumnElement

from audit.config import database_backend
from audit.domain import ALERT_VERDICTS, needs_human_check
from audit.retries import retry_due, retry_state
from audit.record import record_refusal
from audit.schemas import WorkflowStep


def storage_unavailable(error) -> bool:
    """True when the same statement can work once the database is usable again."""
    if isinstance(error, TimeoutError):  # No pooled connection became free.
        return True
    if not isinstance(error, DBAPIError):
        return False
    sqlstate = getattr(error.orig, "sqlstate", None)
    if sqlstate in {"08P01", "40002"}:
        # A protocol violation or a broken constraint would only repeat itself.
        return False
    if error.connection_invalidated:
        return True
    if sqlstate:
        # Connection, rollback, resources, object in use, operator, system; read-only failover.
        return sqlstate[:2] in {"08", "40", "53", "55", "57", "58"} or sqlstate == "25006"
    if not isinstance(error, (OperationalError, InterfaceError)):
        return False
    if isinstance(error.orig, sqlite3.Error):
        # Also operational: a wrong statement (primary code 1) and saved text that is no
        # UTF-8, which Python reports itself, without a code.
        return getattr(error.orig, "sqlite_errorcode", 1) & 0xFF != 1
    return True


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


# PostgreSQL `json`, not `jsonb`: it keeps the saved text verbatim (exact number formatting
# and key order) and accepts the \u0000 escape, so captured evidence is stored exactly.
JSON_VALUE = JSON()
WRITER_LOCK = 684219705
IMPORT_BATCH_SIZE = 100
UNCHECKED = object()
# The archive's known human decisions; null means undecided. Any other stored value stays
# eligible for refresh and is reported as unknown.
ARCHIVE_DECISIONS = frozenset({"censored", "not_preserved", "preservation", "relocated"})


def begin_write(connection: Connection):
    # One global writer lock protects check-then-insert paths and snapshot changes.
    # Explicit BEGIN also makes SQLite DDL transactional.
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        connection.exec_driver_sql(f"SELECT pg_advisory_xact_lock({WRITER_LOCK})")


@contextmanager
def read_snapshot(connection: Connection):
    """Stable aggregate reads, preserving a caller-owned transaction.

    An already-used PostgreSQL READ COMMITTED transaction cannot be upgraded;
    use a separate read connection in that case, leaving the caller untouched.
    """
    if connection.dialect.name == "postgresql":
        if connection.in_transaction() and connection.get_isolation_level() not in {
                "REPEATABLE READ", "SERIALIZABLE"}:
            with connection.engine.connect() as report_connection:
                with read_snapshot(report_connection) as snapshot:
                    yield snapshot
            return
        if not connection.in_transaction():
            previous = connection.get_isolation_level()
            connection.execution_options(isolation_level="REPEATABLE READ")
            try:
                with connection.begin():
                    yield connection
            finally:
                connection.execution_options(isolation_level=previous)
            return
    transaction = nullcontext() if connection.in_transaction() else connection.begin()
    with transaction:
        if (connection.dialect.name == "sqlite"
                and not connection.connection.driver_connection.in_transaction):
            # Python's legacy SQLite mode does not BEGIN for SELECT statements.
            connection.exec_driver_sql("BEGIN")
        yield connection


class _InsertionOrder(ColumnElement):
    inherit_cache = False
    type = Integer()

    def __init__(self, table):
        self.table = getattr(table, "__table__", table)


@compiles(_InsertionOrder)
def _sequence_order(element, compiler, **kw):
    table = element.table
    # Migration 4's legacy runs have no append sequence; their PK breaks ties.
    column = table.c.seq if "seq" in table.c else next(iter(table.primary_key))
    return compiler.process(column, **kw)


@compiles(_InsertionOrder, "sqlite")
def _sqlite_order(element, compiler, **kw):
    return compiler.preparer.format_table(element.table) + ".rowid"


def insertion_order(table):
    """Insertion order, independent of timestamps and random IDs."""
    return _InsertionOrder(table)


def get_version(connection: Connection) -> int:
    if connection.dialect.name == "sqlite":
        return connection.exec_driver_sql("PRAGMA user_version").scalar_one()
    if not inspect(connection).has_table("schema_version"):
        return 0
    return connection.exec_driver_sql("SELECT version FROM schema_version").scalar_one()


def set_version(connection: Connection, version: int):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql(f"PRAGMA user_version={int(version)}")
    else:
        connection.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS schema_version "
            "(singleton INTEGER PRIMARY KEY CHECK (singleton = 1), version INTEGER NOT NULL)")
        connection.exec_driver_sql("DELETE FROM schema_version")
        connection.exec_driver_sql(
            "INSERT INTO schema_version (singleton, version) VALUES (1, %s)", (version,))


@compiles(CreateColumn, "postgresql")
def _postgres_column(element, compiler, **kw):
    ddl = compiler.visit_create_column(element, **kw)
    # PostgreSQL identity is implicitly NOT NULL and rejects an explicit NULL.
    # SQLite needs the same metadata column nullable because it does not generate seq.
    if element.element.identity is not None and element.element.nullable:
        return ddl.removesuffix(" NULL")
    return ddl


class Base(DeclarativeBase):
    pass


class Workflow(Base):
    __tablename__ = "workflows"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    snapshot: Mapped[dict] = mapped_column(JSON_VALUE)


class ArticleRow(Base):
    __tablename__ = "articles"
    __table_args__ = (
        Index("uq_articles_archive_id", "archive_id", unique=True,
              sqlite_where=literal_column("archive_id IS NOT NULL"),
              postgresql_where=literal_column("archive_id IS NOT NULL")),
        # URL identity. SQLite indexes the full text, as before. A PostgreSQL B-tree entry
        # is limited to about a third of a page, so a long (allowed) URL would fail there:
        # uniqueness uses md5(url) and equality lookups a hash index, neither size-limited.
        Index("ix_articles_url", "url", unique=True).ddl_if(dialect="sqlite"),
        Index("uq_articles_url_md5", func.md5(literal_column("url")),
              unique=True).ddl_if(dialect="postgresql"),
        Index("ix_articles_url_hash", "url", postgresql_using="hash").ddl_if(dialect="postgresql"),
    )
    ref: Mapped[str] = mapped_column(Text, primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    search_text: Mapped[str] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(Text, nullable=True)
    host: Mapped[str] = mapped_column(Text)
    published_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    detected_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    removed_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    archive_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    archive_audit_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    archive_decision: Mapped[str | None] = mapped_column(Text, nullable=True)
    archive_decision_checked_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    archive_decision_updated_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    language: Mapped[str | None] = mapped_column(Text, nullable=True)
    content: Mapped[str] = mapped_column(Text)
    snapshot: Mapped[dict | None] = mapped_column(JSON_VALUE, nullable=True)
    category: Mapped[str] = mapped_column(String(20))
    origin: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[str] = mapped_column(String(40))
    updated_at: Mapped[str] = mapped_column(String(40))


class PollSettingOverride(Base):
    __tablename__ = "poll_setting_overrides"
    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON_VALUE)
    # Why the service set this value itself; null when a person set it.
    reason: Mapped[str | None] = mapped_column(String(40), nullable=True)


class PollState(Base):
    __tablename__ = "poll_state"
    singleton: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_success_at: Mapped[str] = mapped_column(String(40))


class PollCycleRow(Base):
    __tablename__ = "poll_cycles"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    seq: Mapped[int | None] = mapped_column(Integer, Identity(), nullable=True)
    cycle: Mapped[dict] = mapped_column(JSON_VALUE)


class ArchiveDecisionChange(Base):
    __tablename__ = "archive_decision_changes"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    seq: Mapped[int | None] = mapped_column(Integer, Identity(), nullable=True)
    article_ref: Mapped[str] = mapped_column(Text, index=True)
    audit_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    previous: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision: Mapped[str | None] = mapped_column(Text, nullable=True)
    archive_updated_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    observed_at: Mapped[str] = mapped_column(String(40))
    source: Mapped[str] = mapped_column(String(20))


class PollGap(Base):
    __tablename__ = "poll_gaps"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    seq: Mapped[int | None] = mapped_column(Integer, Identity(), nullable=True)
    gap_from: Mapped[str] = mapped_column(String(40))
    gap_to: Mapped[str] = mapped_column(String(40))
    causes: Mapped[list] = mapped_column(JSON_VALUE)
    detected_at: Mapped[str] = mapped_column(String(40))


def archive_detection_time(value):
    """Normalize archive audit creation time, leaving unusable dates unknown."""
    try:
        if isinstance(value, (int, float)) or (
                isinstance(value, str) and LEGACY_NUMBER.fullmatch(value.strip())):
            stamp = datetime.fromtimestamp(float(value), timezone.utc)
        elif isinstance(value, str):
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                return None
        else:
            return None
        return stamp.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def article_search_text(title: str, source: str | None, host: str, url: str) -> str:
    return normalize("NFKC", " ".join((title, source or "", host, url))).casefold()


@event.listens_for(ArticleRow, "before_insert")
@event.listens_for(ArticleRow, "before_update")
def _refresh_article_search(_mapper, _connection, row):
    row.search_text = article_search_text(row.title, row.source, row.host, row.url)


LEGACY_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


def readable_removed_at(value):
    """Older versions stored archive removal dates as Unix seconds, written with `str()` of
    whatever the archive sent ("1700000000", "1700000000.0", "1e+30"). Present them as ISO
    like new rows, on every backend, without a migration; an unusable number becomes unknown
    and anything that is not a plain number (an ISO date) is returned unchanged."""
    if isinstance(value, str) and LEGACY_NUMBER.fullmatch(value.strip()):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            return None
    return value


def without_nul(value):
    """PostgreSQL text columns cannot hold NUL characters; SQLite can. Archive article data
    is unvalidated upstream input written into text columns, so drop NUL there (also nested
    in the article snapshot) before a write, keeping both backends' stored values identical.
    JSON columns (runs, workflows) are PostgreSQL `json`, which stores NUL as \u0000 exactly;
    submitted input is rejected at the schema."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {without_nul(key): without_nul(item) for key, item in value.items()}
    if isinstance(value, list):
        return [without_nul(item) for item in value]
    return value


def normalized_url(url: str) -> str:
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, ""))


def article_values(article: dict, category: str, origin="run", created_at=None) -> dict:
    url = normalized_url(article["url"])
    stamp = created_at or now()
    return {"ref": "u-" + hashlib.sha256(url.encode()).hexdigest()[:16],
            "url": url, "title": article["title"], "content": article.get("content") or "",
            "host": urlsplit(url).hostname or "", "published_at": article.get("published_at"),
            "search_text": article_search_text(article["title"], None, urlsplit(url).hostname or "", url),
            "category": category, "origin": origin, "created_at": stamp, "updated_at": stamp}


class ArticleStoreError(ValueError):
    def __init__(self, code, run_id=None):
        self.code, self.run_id = code, run_id
        super().__init__(code)


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (Index("ix_runs_article_activity", "article_ref", "created_at"),)
    article_ref: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflows.id"), index=True)
    category: Mapped[str] = mapped_column(String(20), index=True)
    origin: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), index=True)
    created_at: Mapped[str] = mapped_column(String(40), index=True)
    finished_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    article_title: Mapped[str] = mapped_column(Text)
    verdict: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    flags: Mapped[list[str] | None] = mapped_column(JSON_VALUE, nullable=True)
    needs_human_check: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false(), index=True)
    synthetic: Mapped[bool]
    input: Mapped[dict] = mapped_column(JSON_VALUE)
    output: Mapped[dict | None] = mapped_column(JSON_VALUE, nullable=True)
    steps: Mapped[list] = mapped_column(JSON_VALUE)
    model: Mapped[dict] = mapped_column(JSON_VALUE)
    error: Mapped[dict | None] = mapped_column(JSON_VALUE, nullable=True)
    expected_verdict: Mapped[str | None] = mapped_column(String(50), nullable=True)


class Reaction(Base):
    __tablename__ = "reactions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflows.id"))
    reaction: Mapped[str] = mapped_column(String(20))
    reviewer: Mapped[str] = mapped_column(String(120))
    note: Mapped[str] = mapped_column(Text)
    expected_verdict: Mapped[str | None] = mapped_column(String(50), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40))


class PromptVersion(Base):
    __tablename__ = "prompt_versions"
    __table_args__ = (UniqueConstraint("name", "version"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), index=True)
    version: Mapped[int]
    text: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    origin: Mapped[str] = mapped_column(String(20))
    author: Mapped[str] = mapped_column(String(120))
    note: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40))


class PromptActivation(Base):
    seq: Mapped[int | None] = mapped_column(Integer, Identity(), nullable=True)
    __tablename__ = "prompt_activations"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), index=True)
    version_id: Mapped[str] = mapped_column(ForeignKey("prompt_versions.id"))
    kind: Mapped[str] = mapped_column(String(20))
    author: Mapped[str] = mapped_column(String(120))
    note: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40))


class ModelAssignment(Base):
    seq: Mapped[int | None] = mapped_column(Integer, Identity(), nullable=True)
    __tablename__ = "model_assignments"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    step: Mapped[str] = mapped_column(String(80), index=True)
    model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    author: Mapped[str] = mapped_column(String(120))
    note: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40))


class SearchUsage(Base):
    __tablename__ = "search_usage"
    provider: Mapped[str] = mapped_column(String(20), primary_key=True)
    month: Mapped[str] = mapped_column(String(7), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False)


def _search_usage(connection: Connection):
    SearchUsage.__table__.create(connection, checkfirst=True)


def _baseline(connection: Connection):
    """Version 1: the original workflows, runs and reactions schema."""


def _prompt_tables(connection: Connection):
    PromptVersion.__table__.create(connection, checkfirst=True)
    PromptActivation.__table__.create(connection, checkfirst=True)


def _model_assignments(connection: Connection):
    ModelAssignment.__table__.create(connection, checkfirst=True)


def _articles(connection: Connection):
    ArticleRow.__table__.create(connection, checkfirst=True)
    if "article_ref" not in {column["name"] for column in inspect(connection).get_columns("runs")}:
        connection.exec_driver_sql("ALTER TABLE runs ADD COLUMN article_ref VARCHAR(80)")
    connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_runs_article_ref ON runs (article_ref)")
    connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_runs_article_activity ON runs (article_ref, created_at)")
    # Keyset over metadata only: repeated runs never load their full article text.
    rowid = insertion_order(Run)
    fields = [Run.input["removed_article"][key].as_string().label(key)
              for key in ("url", "title", "published_at")]
    cursor = None
    while True:
        query = select(rowid.label("rowid"), Run.id, Run.category, Run.created_at, *fields).where(
            Run.article_ref.is_(None))
        if cursor is not None:
            stamp, last_rowid = cursor
            query = query.where(or_(Run.created_at > stamp,
                (Run.created_at == stamp) & (rowid > last_rowid)))
        rows = connection.execute(query.order_by(Run.created_at, rowid).limit(500)).mappings().all()
        if not rows:
            break
        # Preserve the earliest run for each normalized URL within this batch.
        first = {}
        for row in rows:
            first.setdefault(normalized_url(row["url"]), row)
        refs = dict(connection.execute(select(ArticleRow.url, ArticleRow.ref).where(
            ArticleRow.url.in_(first))).all())
        missing = {url: row for url, row in first.items() if url not in refs}
        if missing:
            contents = dict(connection.execute(select(Run.id,
                Run.input["removed_article"]["content"].as_string()).where(
                    Run.id.in_([row["id"] for row in missing.values()]))).all())
            values = []
            for url, row in missing.items():
                article = article_values({"url": url, "title": row["title"],
                    "published_at": row["published_at"], "content": contents[row["id"]]},
                    row["category"], created_at=row["created_at"])
                values.append(article)
                refs[url] = article["ref"]
            connection.execute(ArticleRow.__table__.insert(), values)
        connection.execute(update(Run.__table__).where(Run.id == bindparam("run_id")).values(
            article_ref=bindparam("ref")),
            [{"run_id": row["id"], "ref": refs[normalized_url(row["url"])]} for row in rows])
        cursor = (rows[-1]["created_at"], rows[-1]["rowid"])


# Unbounded archive metadata has no API length contract. Text preserves SQLite behavior.
WIDENED_COLUMNS = {
    "articles": ("ref", "source", "host", "published_at", "removed_at",
                 "archive_id", "language"),
    "runs": ("article_ref",),
}


def _portable_storage(connection: Connection):
    for table in (PromptActivation.__table__, ModelAssignment.__table__):
        columns = {column["name"] for column in inspect(connection).get_columns(table.name)}
        if "seq" not in columns:
            suffix = ("INTEGER" if connection.dialect.name == "sqlite" else
                      "INTEGER GENERATED BY DEFAULT AS IDENTITY")
            connection.exec_driver_sql(f"ALTER TABLE {table.name} ADD COLUMN seq {suffix}")
    if connection.dialect.name == "postgresql":
        for table, columns in WIDENED_COLUMNS.items():
            for column in columns:
                connection.exec_driver_sql(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE TEXT")


def _poll_sync(connection: Connection):
    PollState.__table__.create(connection, checkfirst=True)
    PollCycleRow.__table__.create(connection, checkfirst=True)
    columns = {column["name"] for column in inspect(connection).get_columns("articles")}
    if "detected_at" not in columns:
        connection.exec_driver_sql("ALTER TABLE articles ADD COLUMN detected_at VARCHAR(40)")


def _poll_controls(connection: Connection):
    PollSettingOverride.__table__.create(connection, checkfirst=True)


def _archive_decisions(connection: Connection):
    ArchiveDecisionChange.__table__.create(connection, checkfirst=True)
    columns = {column["name"] for column in inspect(connection).get_columns("articles")}
    for name, kind in (("archive_audit_id", "TEXT"), ("archive_decision", "TEXT"),
                       ("archive_decision_checked_at", "VARCHAR(40)"),
                       ("archive_decision_updated_at", "VARCHAR(40)")):
        if name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE articles ADD COLUMN {name} {kind}")


class ArchiveIdentity(Base):
    __tablename__ = "archive_identity"
    singleton: Mapped[int] = mapped_column(Integer, primary_key=True)
    address_key: Mapped[str] = mapped_column(Text)
    adopted_at: Mapped[str] = mapped_column(String(40))


def _archive_identity(connection: Connection):
    ArchiveIdentity.__table__.create(connection, checkfirst=True)


def _poll_gaps(connection: Connection):
    PollGap.__table__.create(connection, checkfirst=True)


def _run_alerts(connection: Connection):
    columns = {column["name"] for column in inspect(connection).get_columns("runs")}
    for name in ("flags", "needs_human_check"):
        if name not in columns:
            column = CreateColumn(Run.__table__.c[name]).compile(dialect=connection.dialect)
            connection.exec_driver_sql(f"ALTER TABLE runs ADD COLUMN {column}")
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_runs_needs_human_check ON runs (needs_human_check)")
    cursor = None
    while True:
        query = select(Run.id, Run.output).where(Run.status == "succeeded")
        if cursor is not None:
            query = query.where(Run.id > cursor)
        rows = connection.execute(query.order_by(Run.id).limit(500)).all()
        if not rows:
            break
        for run_id, output in rows:
            connection.execute(update(Run).where(Run.id == run_id).values(
                **run_alert("succeeded", output)))
        cursor = rows[-1].id


def _poll_override_reason(connection: Connection):
    # Existing rows stay null: who switched a saved setting is not known.
    columns = {column["name"] for column in
               inspect(connection).get_columns("poll_setting_overrides")}
    if "reason" not in columns:
        connection.exec_driver_sql(
            "ALTER TABLE poll_setting_overrides ADD COLUMN reason VARCHAR(40)")


def run_alert(status: str, output) -> dict:
    """Stored alert columns for a run: only a succeeded result can need a person."""
    output = output if isinstance(output, dict) else None
    flags = output.get("flags") if output else None
    alert = (status == "succeeded" and output is not None
             and needs_human_check(output.get("verdict"), flags or []))
    return {"flags": flags, "needs_human_check": bool(alert)}


def alert_fields(verdict, flags, alert):
    return {"needs_human_check": bool(alert), "needs_human_check_reasons": (
        ([verdict] if verdict in ALERT_VERDICTS else []) + (flags or []) if alert else [])}


MIGRATIONS: list[tuple[int, Callable[[Connection], None]]] = [
    (1, _baseline), (2, _prompt_tables), (3, _model_assignments), (4, _articles),
    (5, _portable_storage), (6, _poll_sync), (7, _poll_controls), (8, _search_usage),
    (9, _archive_decisions), (10, _poll_gaps), (11, _archive_identity), (12, _run_alerts),
    (13, _poll_override_reason),
]
SCHEMA_VERSION = MIGRATIONS[-1][0]
# Insertion order defines "newest", even when timestamps tie or clocks change.
ACTIVATION_ORDER = insertion_order(PromptActivation).desc()


class PromptStoreError(ValueError):
    """A safe domain error code, without stored or submitted values."""


ERRORS = {
    # Saved with each run and shown as is: state only the fact. Retry state lives
    # in the article's `retry` field, which stays current; a saved hint would not.
    "interrupted": "The service stopped before this audit completed.",
    "audit_failed": "The audit could not be completed.",
    "archive_text_missing": ("The archive did not return this article's text, "
                             "so this attempt could not audit it."),
    "cancelled": ("A person stopped this audit before it finished. "
                  "Submit a new run to retry."),
}


class Store:
    def __init__(self, database_url: str, *,
                 migrations: list[tuple[int, Callable[[Connection], None]]] | None = None):
        url = database_backend(database_url)
        if url.get_backend_name() == "sqlite":
            memory = not url.database or url.database == ":memory:"
            if not memory:
                Path(url.database).parent.mkdir(parents=True, exist_ok=True)
            options: dict[str, Any] = {
                "connect_args": {"check_same_thread": False, "timeout": 5}}
            if memory:
                # Keep one in-memory database, but never lend its connection to two
                # sessions concurrently when imports move into a worker thread.
                options.update(poolclass=QueuePool, pool_size=1, max_overflow=0)
        else:
            options = {"pool_pre_ping": True, "pool_size": 5, "max_overflow": 5,
                       "pool_recycle": 1800, "connect_args": {"connect_timeout": 10}}
        self.engine = create_engine(url, hide_parameters=True, **options)

        if url.get_backend_name() == "sqlite":
            @event.listens_for(self.engine, "connect")
            def sqlite_options(connection, _record):
                cursor = connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.close()

        migrations = MIGRATIONS if migrations is None else migrations
        schema_version = migrations[-1][0]
        try:
            with self.engine.connect() as connection:
                version = get_version(connection)
                if version > schema_version:
                    raise ValueError("Database schema is newer than this code supports")
                fresh = not inspect(connection).get_table_names()
                connection.rollback()
                if fresh:
                    with connection.begin():
                        begin_write(connection)
                        Base.metadata.create_all(connection)
                        set_version(connection, schema_version)
                else:
                    for target, migrate in migrations:
                        if target > version:
                            with connection.begin():
                                # Explicit BEGIN also makes SQLite DDL transactional.
                                begin_write(connection)
                                migrate(connection)
                                set_version(connection, target)
                    Base.metadata.create_all(connection)
                    connection.commit()
        except DBAPIError as error:
            self.engine.dispose()
            if error.connection_invalidated or not getattr(error, "statement", None):
                backend = url.get_backend_name()
                raise RuntimeError(
                    f"Database unreachable ({backend} at {url.host or 'local'}/{url.database or ''})"
                ) from None
            raise
        except Exception:
            self.engine.dispose()
            raise

    def reserve_search(self, provider: str, month: str, cap: int) -> bool:
        """Atomically reserve one outbound attempt, never exceeding this month's cap.

        Plain columns work on both dialects; the existing writer lock serializes
        read/update and first-insert races, including separate Store instances.
        """
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            row = session.get(SearchUsage, (provider, month))
            count = row.count if row else 0
            if count >= cap:
                return False
            if row is None:
                session.add(SearchUsage(provider=provider, month=month, count=1))
            else:
                row.count += 1
            return True

    def poll_overrides(self) -> dict:
        with Session(self.engine) as session:
            return {row.name: row.value for row in session.scalars(select(PollSettingOverride))}

    def poll_override_reasons(self) -> dict:
        """Reasons for the overrides the service saved itself, by setting name."""
        with Session(self.engine) as session:
            return dict(session.execute(select(
                PollSettingOverride.name, PollSettingOverride.reason).where(
                    PollSettingOverride.reason.is_not(None))).all())

    def update_poll_overrides(self, values: dict, reset: list[str] | None = None,
                              reason: str | None = None):
        """Save values with their reason; none given clears an earlier reason."""
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            if reset is not None:
                statement = delete(PollSettingOverride)
                if reset:
                    statement = statement.where(PollSettingOverride.name.in_(reset))
                session.execute(statement)
            for name, value in values.items():
                session.merge(PollSettingOverride(name=name, value=value, reason=reason))

    def claim_archive_address(self, key: str) -> bool:
        """Adopt the first archive address hash; refuse a different archive."""
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            identity = session.get(ArchiveIdentity, 1)
            if identity is None:
                session.add(ArchiveIdentity(singleton=1, address_key=key, adopted_at=now()))
                return True
            return identity.address_key == key

    def poll_status(self) -> dict:
        with Session(self.engine) as session:
            position = session.get(PollState, 1)
            history = session.scalars(select(PollCycleRow).order_by(
                insertion_order(PollCycleRow).desc()).limit(20)).all()
            gaps = session.scalars(select(PollGap).order_by(
                insertion_order(PollGap).desc()).limit(20)).all()
            return {"last_success_at": position.last_success_at if position else None,
                    "history": [row.cycle for row in history],
                    "gaps": [{"from": gap.gap_from, "to": gap.gap_to,
                              "causes": gap.causes, "detected_at": gap.detected_at}
                             for gap in gaps]}

    def save_poll_position(self, stamp: str, gap: dict | None = None):
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            session.merge(PollState(singleton=1, last_success_at=stamp))
            if gap:
                session.add(PollGap(id=str(uuid4()), gap_from=gap["from"],
                                    gap_to=gap["to"], causes=gap["causes"], detected_at=stamp))

    def fill_poll_gaps(self, start_iso: str, end_iso: str):
        """Trim open intervals after a successful Import, under the writer lock."""
        start, end = map(datetime.fromisoformat, (start_iso, end_iso))
        if start >= end:
            return
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            for gap in session.scalars(select(PollGap)):
                lower = datetime.fromisoformat(gap.gap_from)
                upper = datetime.fromisoformat(gap.gap_to)
                if start <= lower and end >= upper:
                    session.delete(gap)
                elif lower < start < upper:
                    # Retain the older remainder when Import starts inside a gap.
                    gap.gap_to = start_iso
                elif lower < end < upper:
                    gap.gap_from = end_iso

    def save_poll_cycle(self, cycle: dict):
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            session.add(PollCycleRow(id=str(uuid4()), cycle=cycle))
            session.flush()
            retained = select(PollCycleRow.id).order_by(
                insertion_order(PollCycleRow).desc()).limit(20)
            session.execute(delete(PollCycleRow).where(PollCycleRow.id.not_in(retained)))

    def has_demo_data(self) -> bool:
        """True when the database holds a demo workflow (`wf_demo_*`), on any backend.

        Live mode must never serve demo data. The SQLite file check in config runs before
        this, but cannot inspect a server database, so startup asks the store as well."""
        with self.engine.connect() as connection:
            return connection.execute(select(Workflow.id).where(
                func.substr(Workflow.id, 1, 8) == "wf_demo_").limit(1)).first() is not None

    def close(self):
        self.engine.dispose()

    def interrupt_incomplete(self) -> list[str]:
        with Session(self.engine) as session, session.begin():
            resumable = (Run.origin == "poll") & (Run.status == "queued")
            queued = list(session.scalars(select(Run.id).where(resumable)
                                          .order_by(Run.created_at, Run.id)))
            session.execute(update(Run).where(
                Run.status.in_(["queued", "running"]), ~resumable).values(
                    status="failed", finished_at=now(), error={
                        "code": "interrupted", "message": ERRORS["interrupted"]}))
            return queued

    def save_workflow(self, snapshot: dict) -> dict:
        with Session(self.engine) as session, session.begin():
            stored = session.get(Workflow, snapshot["id"])
            if stored is None:
                session.add(Workflow(id=snapshot["id"], snapshot=snapshot))
                return snapshot
            return stored.snapshot

    def workflow(self, workflow_id: str) -> dict | None:
        with Session(self.engine) as session:
            row = session.get(Workflow, workflow_id)
            return row.snapshot if row else None

    def create_run(self, *, workflow_id: str, category: str, origin: str, input: dict,
                   label: str | None = None, expected_verdict: str | None = None,
                   synthetic: bool = False, article_ref: str | None = None) -> dict:
        if category not in {"benchmark", "live"} or origin not in {"benchmark", "api", "webhook", "article", "poll"}:
            raise ValueError("invalid run origin")
        run_id = "run_" + uuid4().hex
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            if article_ref is not None:
                article = session.get(ArticleRow, article_ref)
                if article is None:
                    raise ArticleStoreError("not_found")
                if origin == "poll" and not self._automatic_attempt_allowed(session, article):
                    raise ArticleStoreError("article_has_run")
                active = session.scalar(select(Run.id).where(Run.article_ref == article_ref,
                    Run.status.in_(["queued", "running"])).order_by(Run.created_at.desc(), Run.id.desc()).limit(1))
                if active:
                    raise ArticleStoreError("run_in_progress", active)
                if not article.content.strip():
                    raise ArticleStoreError("article_has_no_content")
                category = article.category
                input = {"removed_article": {key: getattr(article, key) for key in
                         ("url", "title", "content", "published_at")}, "similar_articles": []}
                from audit.domain import AuditRequest
                AuditRequest.model_validate(input)
                if category == "benchmark":
                    latest = session.scalar(select(Run).where(Run.article_ref == article_ref,
                        Run.category == "benchmark").order_by(Run.created_at.desc(), Run.id.desc()).limit(1))
                    label, expected_verdict = (latest.label, latest.expected_verdict) if latest else (None, None)
            else:
                values = article_values(input["removed_article"], category)
                article = session.scalar(select(ArticleRow).where(ArticleRow.url == values["url"]))
                if article is None:
                    article = ArticleRow(**values)
                    session.add(article)
                article_ref = article.ref
            article.updated_at = now()
            session.add(Run(id=run_id, article_ref=article_ref, workflow_id=workflow_id, category=category, origin=origin,
                            status="queued", created_at=now(), input=input, steps=[], model={},
                            label=label, article_title=input["removed_article"]["title"],
                            expected_verdict=expected_verdict, synthetic=synthetic))
        return self.run(run_id)

    def fail_retry_without_text(self, ref: str, *, workflow_id: str,
                                expected_url: str, expected_archive_id: str | None) -> bool:
        """Use up a due retry whose article has no text in the archive.

        Nothing is saved when the article changed or its schedule ended during the read.
        """
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            article = session.get(ArticleRow, ref)
            if (article is None or article.url != expected_url
                    or article.archive_id != expected_archive_id
                    or not self._automatic_attempt_allowed(session, article)):
                return False
            timestamp = now()
            input = {"removed_article": {key: getattr(article, key) for key in
                     ("url", "title", "content", "published_at")}, "similar_articles": []}
            article.updated_at = timestamp
            session.add(Run(id="run_" + uuid4().hex, article_ref=ref,
                workflow_id=workflow_id, category="live", origin="poll", status="failed",
                created_at=timestamp, finished_at=timestamp, input=input, steps=[], model={},
                article_title=article.title, synthetic=False, needs_human_check=False,
                error={"code": "archive_text_missing", "message": ERRORS["archive_text_missing"]}))
            return True

    def start_run(self, run_id: str):
        return self._update(run_id, statuses=("queued",), status="running")

    def withdraw_queued_run(self, run_id: str) -> bool:
        """Remove unstarted automatic work only when no review references it."""
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            result = session.execute(delete(Run).where(
                Run.id == run_id, Run.status == "queued", Run.origin == "poll",
                ~select(Reaction.id).where(Reaction.run_id == Run.id).exists()))
            return result.rowcount > 0

    def requeue_run(self, run_id: str, *, statuses=("queued", "running")) -> bool:
        """Restart active work without changing its captured input or workflow."""
        return self._update(run_id, statuses=statuses, status="queued", steps=[], model={},
                            finished_at=None, output=None, verdict=None, flags=None,
                            needs_human_check=False, error=None)

    def append_step(self, run_id: str, step: dict):
        with Session(self.engine) as session, session.begin():
            row = session.get(Run, run_id)
            if row is not None and row.status in {"queued", "running"}:
                row.steps = [*row.steps, step]

    def complete_run(self, run_id: str, result: dict):
        response = result["response"]
        verdict = response.get("verdict")
        failed = verdict == "AUDIT_FAILED"
        status = "failed" if failed else "succeeded"
        self._update(run_id, status=status, finished_at=now(),
                     output=response, verdict=verdict, **run_alert(status, response),
                     steps=result.get("steps", []),
                     model=result.get("model", {}), synthetic=result.get("synthetic", False),
                     error={"code": "audit_failed", "message": ERRORS["audit_failed"]} if failed else None)

    def fail_run(self, run_id: str, code: str = "audit_failed"):
        if code not in ERRORS:
            code = "audit_failed"
        # A failed run never needs a person (it is retried); leave its other fields as they were.
        self._update(run_id, status="failed", finished_at=now(), flags=None,
                     needs_human_check=False, error={"code": code, "message": ERRORS[code]})

    def cancel_run(self, run_id: str) -> bool:
        return self._update(run_id, status="cancelled", finished_at=now(),
                            verdict=None, output=None, flags=None, needs_human_check=False,
                            error={"code": "cancelled", "message": ERRORS["cancelled"]})

    def _update(self, run_id: str, *, statuses=("queued", "running"), **values) -> bool:
        with Session(self.engine) as session, session.begin():
            result = session.execute(update(Run).where(
                Run.id == run_id, Run.status.in_(statuses)).values(**values))
            return result.rowcount > 0

    def unfinished_poll_runs(self) -> list[tuple[str, str]]:
        """List automatic work eligible for recovery in submission order."""
        with Session(self.engine) as session:
            return list(session.execute(select(Run.id, Run.status).where(
                Run.origin == "poll", Run.status.in_(("queued", "running"))
            ).order_by(Run.created_at, Run.id)).tuples())

    def active_runs(self) -> dict[str, list[str]]:
        result = {"running": [], "queued": []}
        with Session(self.engine) as session:
            rows = session.execute(select(Run.id, Run.status).where(
                Run.status.in_(result)).order_by(Run.created_at, Run.id))
            for run_id, status in rows:
                result[status].append(run_id)
        return result

    @staticmethod
    def _reaction(row: Reaction) -> dict:
        return {name: getattr(row, name) for name in ["id", "run_id", "workflow_id", "reaction", "reviewer", "note", "expected_verdict", "created_at"]}

    def _summary(self, session: Session, row: Run) -> dict:
        result = {name: getattr(row, name) for name in ["id", "workflow_id", "category", "origin", "status", "created_at", "finished_at", "label", "article_title", "verdict", "synthetic"]}
        reactions = session.scalars(select(Reaction).where(Reaction.run_id == row.id).order_by(Reaction.created_at, Reaction.id)).all()
        result.update(alert_fields(row.verdict, row.flags, row.needs_human_check))
        result["reactions"] = [self._reaction(item) for item in reactions]
        return result

    @staticmethod
    def _workflow_steps(session: Session, workflow_id: str) -> list[dict]:
        """The step list saved with a workflow; empty when it is missing or unreadable."""
        try:
            snapshot = session.scalar(select(Workflow.snapshot).where(Workflow.id == workflow_id))
            return [WorkflowStep.model_validate(step).model_dump()
                    for step in snapshot["definition"]["steps"]]
        except (KeyError, TypeError, ValueError):  # ValidationError is a ValueError.
            return []

    def run(self, run_id: str) -> dict | None:
        with Session(self.engine) as session:
            row = session.get(Run, run_id)
            if row is None:
                return None
            result = {**self._summary(session, row), **{name: getattr(row, name) for name in ["article_ref", "input", "output", "steps", "model", "error", "expected_verdict"]}}
            result["article_archive_id"] = session.scalar(
                select(ArticleRow.archive_id).where(ArticleRow.ref == row.article_ref)
            ) if row.article_ref else None
            from audit.run_summary import summarize_run
            result["summary"] = summarize_run(result, self._workflow_steps(session, row.workflow_id))
            return result

    def previous_record_run_id(self, run: dict) -> str | None:
        """Stream predecessor outputs without loading historical inputs or steps."""
        if (run["category"] != "live" or not run.get("article_ref")
                or run["status"] != "succeeded" or not run.get("finished_at")):
            return None
        if record_refusal(run) is not None:
            return None
        with Session(self.engine) as session:
            # PostgreSQL JSON operators reject valid saved JSON containing NUL.
            # Decode outputs in Python; stream newest first and stop at one match.
            rows = session.execute(select(
                Run.id, Run.status,
                (Run.error.is_not(None) & (cast(Run.error, Text) != "null")),
                Run.output,
            ).where(
                Run.article_ref == run["article_ref"], Run.category == "live",
                Run.status == "succeeded", Run.finished_at.is_not(None),
                Run.created_at < run["created_at"],
            ).order_by(Run.created_at.desc(), Run.id.desc()).execution_options(yield_per=1))
            for run_id, status, has_error, output in rows:
                if (re.fullmatch(r"run_[0-9a-f]{32}", run_id) is not None
                        and record_refusal({"status": status,
                                            "error": True if has_error else None,
                                            "output": output}) is None):
                    return run_id
        return None

    def runs(self, *, category: str | None = None, limit: int = 50, offset: int = 0,
             verdict: str | None = None, workflow_id: str | None = None,
             status: str | None = None, origin: str | None = None,
             needs_human_check: bool | None = None) -> dict:
        conditions = []
        for name, value in [("category", category), ("verdict", verdict),
                            ("workflow_id", workflow_id), ("status", status), ("origin", origin)]:
            if value is not None:
                conditions.append(getattr(Run, name) == value)
        with Session(self.engine) as session:
            alert_count = session.scalar(select(func.count()).select_from(Run).where(
                *conditions, Run.needs_human_check.is_(True)))
            if needs_human_check is not None:
                conditions.append(Run.needs_human_check == needs_human_check)
            total = session.scalar(select(func.count()).select_from(Run).where(*conditions))
            rows = session.scalars(select(Run).options(load_only(
                Run.id, Run.workflow_id, Run.category, Run.origin, Run.status,
                Run.created_at, Run.finished_at, Run.label, Run.article_title,
                Run.verdict, Run.synthetic, Run.flags, Run.needs_human_check,
            )).where(*conditions).order_by(
                Run.created_at.desc(), Run.id).limit(limit).offset(offset)).all()
            return {"items": [self._summary(session, row) for row in rows], "total": total,
                    "needs_human_check_count": alert_count}

    @staticmethod
    def _article_query(*, keep_alert=True):
        """List rows keep an open alert; keep_alert=False takes the latest run's own alert."""
        # Select only list metadata, never input/output/steps JSON. Resolve ties by ID.
        latest = select(Run.article_ref, Run.id.label("latest_run_id"),
            Run.status.label("latest_run_status"), Run.verdict.label("latest_verdict"),
            Run.created_at.label("latest_run_at"),
            func.count().over(partition_by=Run.article_ref).label("run_count"),
            func.row_number().over(partition_by=Run.article_ref,
                order_by=(Run.created_at.desc(), Run.id.desc())).label("position")
        ).where(Run.article_ref.is_not(None)).subquery()
        # An alert stays open until a newer run succeeds, so it comes from the latest succeeded
        # run: the latest run itself, else one index lookup. A second window is far slower on SQLite.
        succeeded, alert = aliased(Run), aliased(Run)
        alert_id = select(succeeded.id).where(
            succeeded.article_ref == ArticleRow.ref, succeeded.status == "succeeded",
        ).order_by(succeeded.created_at.desc(), succeeded.id.desc()).limit(1).scalar_subquery()
        status = case((latest.c.latest_run_id.is_(None), "not_audited"),
                      (latest.c.latest_run_status.in_(["queued", "running"]), "in_progress"),
                      (latest.c.latest_run_status == "succeeded", "audited"),
                      (latest.c.latest_run_status == "cancelled", "cancelled"), else_="failed").label("status")
        fields = [getattr(ArticleRow, key) for key in ("ref", "title", "source", "host", "url",
                  "published_at", "removed_at", "category")]
        # The archive's removal date arrives with the article's details, loaded when it is first
        # opened. Until then an empty removed_at means "not checked yet", not "no removal found".
        # A completed load always stores a snapshot (even for empty text); a failed or cleared
        # one leaves SQL NULL or JSON null, which both backends render as text 'null'.
        # Only archive-owned ("ka-") articles ever load archive details on open (the detail
        # endpoint fills nothing else), so any other article counts as checked.
        checked = case((ArticleRow.ref.not_like("ka-%"), True),
                       else_=and_(ArticleRow.snapshot.is_not(None),
                                  cast(ArticleRow.snapshot, Text) != "null")).label("removal_checked")
        return select(*fields, checked, status, latest.c.latest_run_id, latest.c.latest_run_status,
                      latest.c.latest_verdict, latest.c.latest_run_at,
                      alert.verdict.label("alert_verdict"), alert.flags,
                      func.coalesce(alert.needs_human_check, False).label("needs_human_check"),
                      func.coalesce(latest.c.run_count, 0).label("run_count"),
                      func.coalesce(ArticleRow.detected_at, ArticleRow.created_at).label("activity")
        ).outerjoin(latest, (latest.c.article_ref == ArticleRow.ref) & (latest.c.position == 1)
        ).outerjoin(alert, alert.id == (case(
            (latest.c.latest_run_status == "succeeded", latest.c.latest_run_id), else_=alert_id)
            if keep_alert else latest.c.latest_run_id))

    def articles(self, *, status=None, verdict=None, category=None, q=None, limit=50, offset=0,
                 needs_human_check: bool | None = None):
        query = self._article_query().subquery()
        conditions = []
        for key, value in (("status", status), ("latest_verdict", verdict), ("category", category)):
            if value is not None:
                conditions.append(query.c[key] == value)
        if q:
            needle = normalize("NFKC", q).casefold()
            needle = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions.append(query.c.ref.in_(select(ArticleRow.ref).where(
                ArticleRow.search_text.like(f"%{needle}%", escape="\\"))))
        with Session(self.engine) as session:
            alert_count = session.scalar(select(func.count()).select_from(query).where(
                *conditions, query.c.needs_human_check.is_(True)))
            if needs_human_check is not None:
                conditions.append(query.c.needs_human_check == needs_human_check)
            total = session.scalar(select(func.count()).select_from(query).where(*conditions))
            rows = session.execute(select(query).where(*conditions).order_by(
                query.c.activity.desc(), query.c.ref).limit(limit).offset(offset)).mappings()
            items = [{key: value for key, value in row.items() if key != "activity"} for row in rows]
            retries = self._article_retries(session, [item["ref"] for item in items])
            for item in items:
                item.update(alert_fields(item.pop("alert_verdict"), item.pop("flags"),
                                         item["needs_human_check"]))
                item["retry"] = retries.get(item["ref"])
                item["removed_at"] = readable_removed_at(item["removed_at"])
            return {"items": items, "total": total, "limit": limit, "offset": offset,
                    "needs_human_check_count": alert_count}

    def article_for_polling(self, ref: str) -> dict | None:
        """Current article text/identity only, without historical run payloads."""
        with Session(self.engine) as session:
            row = session.execute(select(
                ArticleRow.ref, ArticleRow.url, ArticleRow.category,
                ArticleRow.archive_id, ArticleRow.content,
            ).where(ArticleRow.ref == ref)).mappings().one_or_none()
            return dict(row) if row is not None else None

    def article(self, ref: str) -> dict | None:
        from audit.run_summary import summarize_run
        with Session(self.engine) as session:
            article = session.get(ArticleRow, ref)
            if article is None:
                return None
            # Detail describes its latest run; read its alert in the same statement as its status.
            summary = dict(session.execute(self._article_query(keep_alert=False).where(
                ArticleRow.ref == ref)).mappings().one())
            summary.pop("activity")
            summary.update(alert_fields(summary.pop("alert_verdict"), summary.pop("flags"),
                                        summary["needs_human_check"]))
            summary["retry"] = self._article_retries(session, [ref]).get(ref)
            summary["removed_at"] = readable_removed_at(summary["removed_at"])
            runs = session.scalars(select(Run).where(Run.article_ref == ref)
                                   .order_by(Run.created_at.desc(), Run.id.desc())).all()
            workflow_steps = {workflow_id: self._workflow_steps(session, workflow_id)
                              for workflow_id in {row.workflow_id for row in runs}}
            history = []
            for row in runs:
                values = {key: getattr(row, key) for key in ("id", "status", "verdict", "created_at",
                          "finished_at", "origin", "category", "workflow_id", "label")}
                values["summary"] = summarize_run(
                    {**values, "steps": row.steps, "output": row.output},
                    workflow_steps[row.workflow_id])
                history.append(values)
            # As in the list, an alert stays open until a newer run ends with a result.
            result = next((row for row in runs if row.status == "succeeded"), None)
            summary["earlier_alert"] = None
            if result is not None and result is not runs[0] and result.needs_human_check:
                alert = alert_fields(result.verdict, result.flags, True)
                summary["earlier_alert"] = {"run_id": result.id, "created_at": result.created_at,
                                            "reasons": alert["needs_human_check_reasons"]}
            return {**summary, **{key: getattr(article, key) for key in
                    ("content", "language", "archive_id", "snapshot")}, "runs": history}

    @staticmethod
    def _retry_metadata():
        return (Run.origin, Run.status, Run.finished_at, Run.created_at)

    def _article_retries(self, session, refs) -> dict:
        if not refs:
            return {}
        grouped = {}
        rows = session.execute(select(
            ArticleRow.ref, ArticleRow.category, ArticleRow.archive_id,
            *self._retry_metadata()).join(Run, Run.article_ref == ArticleRow.ref).where(
                ArticleRow.ref.in_(refs)))
        identities = {}
        for ref, category, archive_id, *metadata in rows:
            identities[ref] = {"ref": ref, "category": category, "archive_id": archive_id}
            grouped.setdefault(ref, []).append(metadata)
        return {ref: retry_state(runs, **identities[ref]) for ref, runs in grouped.items()}

    def _automatic_attempt_allowed(self, session, article, at=None) -> bool:
        runs = list(session.execute(select(*self._retry_metadata()).where(
            Run.article_ref == article.ref)))
        if not runs:
            return True
        retry = retry_state(runs, ref=article.ref, category=article.category,
                            archive_id=article.archive_id)
        return retry_due(retry, at or now())

    def automatic_attempt_allowed(self, ref: str, at: str | None = None) -> bool:
        with Session(self.engine) as session:
            article = session.execute(select(
                ArticleRow.ref, ArticleRow.category, ArticleRow.archive_id,
            ).where(ArticleRow.ref == ref)).one_or_none()
            return article is not None and self._automatic_attempt_allowed(session, article, at)

    def first_automatic_attempt(self, ref: str) -> bool:
        """True while the article has no earlier automatic run than its latest."""
        with Session(self.engine) as session:
            return session.scalar(select(func.count()).select_from(Run).where(
                Run.article_ref == ref, Run.origin == "poll")) <= 1

    def active_poll_runs(self) -> int:
        with Session(self.engine) as session:
            return session.scalar(select(func.count()).select_from(Run).where(
                Run.origin == "poll", Run.status.in_(["queued", "running"])))

    def automatic_candidates(self, at: str | None = None) -> tuple[list[str], list[str]]:
        # One metadata-only query covers fresh articles and all-failed poll histories.
        # Archive IDs retain the existing numeric order for the fresh sweep.
        other = aliased(Run)
        with Session(self.engine) as session:
            rows = session.execute(select(ArticleRow.ref, *self._retry_metadata()).outerjoin(
                Run, Run.article_ref == ArticleRow.ref).where(
                    ArticleRow.category == "live", ArticleRow.archive_id.is_not(None),
                    ArticleRow.ref.startswith("ka-"),
                    ~select(other.id).where(other.article_ref == ArticleRow.ref,
                        or_(other.origin != "poll", other.status != "failed")).exists(),
                ).order_by(func.length(ArticleRow.archive_id),
                           ArticleRow.archive_id, ArticleRow.ref))
            grouped = {}
            for ref, *metadata in rows:
                history = grouped.setdefault(ref, [])
                if metadata[0] is not None:
                    history.append(metadata)
        due, fresh = [], []
        at = at or now()
        for ref, runs in grouped.items():
            if not runs:
                fresh.append(ref)
                continue
            retry = retry_state(runs, ref=ref, archive_id=ref[3:])
            if retry_due(retry, at):
                due.append((datetime.fromisoformat(retry["next_retry_at"]), ref))
        return [ref for _, ref in sorted(due)], fresh

    @staticmethod
    def _observe_decision(session, row, audit_id, decision, archive_updated_at, source):
        decision = without_nul(decision).strip() if isinstance(decision, str) else None
        decision = decision or None
        previous = row.archive_decision
        first_observation = row.archive_decision_checked_at is None
        if audit_id is not None:
            row.archive_audit_id = without_nul(str(audit_id))
        stamp = now()
        row.archive_decision_checked_at = stamp
        # Listings and refreshes can finish out of order: keep the newest archive revision
        # seen, changed or not. Once one is known, an older or undated answer never
        # replaces its decision.
        updated = archive_detection_time(archive_updated_at)
        newest = row.archive_decision_updated_at
        if updated is None:
            if newest:
                return False
        elif newest and datetime.fromisoformat(newest) > datetime.fromisoformat(updated):
            return False
        else:
            row.archive_decision_updated_at = updated
        if decision == previous and not (first_observation and decision is not None):
            return False
        row.archive_decision = decision
        session.add(ArchiveDecisionChange(
            id=uuid4().hex, article_ref=row.ref, audit_id=row.archive_audit_id,
            previous=previous, decision=decision,
            archive_updated_at=updated,
            observed_at=stamp, source=source))
        return True

    def decision_refresh_candidates(self, *, older_than: str, decided_older_than: str,
                                    limit: int) -> list[dict]:
        with Session(self.engine) as session:
            # Any archive-linked article qualifies: import also links a run-owned ("u-")
            # article to its archive id by URL, and the read checks the embedded id.
            return [dict(row) for row in session.execute(select(
                ArticleRow.ref, ArticleRow.archive_id, ArticleRow.archive_audit_id,
                ArticleRow.archive_decision_checked_at.label("checked_at")).where(
                    ArticleRow.archive_id.is_not(None),
                    or_(
                        and_(or_(ArticleRow.archive_decision.is_(None),
                                 ArticleRow.archive_decision.not_in(sorted(ARCHIVE_DECISIONS))),
                             or_(ArticleRow.archive_decision_checked_at.is_(None),
                                 ArticleRow.archive_decision_checked_at < older_than)),
                        and_(ArticleRow.archive_decision.in_(
                                 sorted(ARCHIVE_DECISIONS - {"censored"})),
                             or_(ArticleRow.archive_decision_checked_at.is_(None),
                                 ArticleRow.archive_decision_checked_at < decided_older_than))),
                    select(Run.id).where(Run.article_ref == ArticleRow.ref,
                                         or_(Run.status == "succeeded",
                                             and_(Run.status == "failed", Run.origin == "poll")),
                                         Run.category == "live").exists(),
                ).order_by(ArticleRow.archive_decision_checked_at.asc().nulls_first(),
                           ArticleRow.ref).limit(limit)).mappings()]

    def record_decision(self, ref: str, audit: dict | None, *, source="refresh",
                        checked_at=UNCHECKED) -> bool:
        """Apply a refresh read. A dated answer goes through the revision order of
        `_observe_decision`. An undated one, given the check time the article had when it
        was picked, is dropped if another observation (an import) came in meanwhile."""
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            row = session.get(ArticleRow, ref)
            if row is None:
                return False
            # A dated answer is ordered by its archive revision; only an undated one falls
            # back to "nothing was observed while it was in flight".
            dated = audit is not None and archive_detection_time(audit.get("updated_at"))
            if (checked_at is not UNCHECKED and not dated
                    and row.archive_decision_checked_at != checked_at):
                return False
            if audit is None:
                row.archive_decision_checked_at = now()
                return False
            return self._observe_decision(session, row, audit.get("id"),
                                          audit.get("decision"), audit.get("updated_at"), source)

    def import_articles(self, items: list[dict]) -> dict:
        """Release the writer lock and connection between bounded metadata batches."""
        counts = {"imported": 0, "updated": 0, "skipped": 0, "decisions_changed": 0}
        seen: set[str] = set()
        for offset in range(0, len(items), IMPORT_BATCH_SIZE):
            self._import_article_batch(items[offset:offset + IMPORT_BATCH_SIZE], seen, counts)
        return counts

    def _import_article_batch(self, items: list[dict], seen: set[str], counts: dict):
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            for item in items:
                item = without_nul(item) if isinstance(item, dict) else item
                archive_id = item.get("article_id")
                url = item.get("url") or ""
                try:
                    parts = urlsplit(url.strip())
                    valid = (archive_id is not None and parts.hostname and
                             parts.scheme.lower() in {"http", "https"} and not parts.username and not parts.password)
                    _ = parts.port
                except ValueError:
                    valid = False
                if not valid:
                    counts["skipped"] += 1
                    continue
                url = normalized_url(url)
                if url in seen:
                    counts["skipped"] += 1
                    continue
                seen.add(url)
                ref = "ka-" + str(archive_id)
                url_row = session.scalar(select(ArticleRow).where(ArticleRow.url == url))
                row = session.get(ArticleRow, ref)
                if row is None:
                    row = session.scalar(select(ArticleRow).where(ArticleRow.archive_id == str(archive_id)))
                if row is not None and not row.ref.startswith("ka-") and row.url != url:
                    # A run-owned URL identity keeps its original article fields.
                    counts["skipped"] += 1
                    continue
                if url_row is not None and url_row.archive_id not in {None, str(archive_id)}:
                    # A different archive identity cannot be merged by URL alone.
                    counts["skipped"] += 1
                    continue
                merged = False
                if row is not None and url_row is not None and row.ref != url_row.ref:
                    if not url_row.ref.startswith("u-"):
                        counts["skipped"] += 1
                        continue
                    session.execute(update(Run).where(Run.article_ref == url_row.ref).values(article_ref=row.ref))
                    session.delete(url_row)
                    # Release the unique URL before assigning it to the canonical identity.
                    session.flush()
                    merged = True
                if row is None:
                    row = url_row
                paper = item.get("newspaper") or None
                source = paper.get("display_name") if isinstance(paper, dict) else paper
                if row is None:
                    values = article_values({"url": url, "title": item.get("title") or "", "content": "",
                                             "published_at": item.get("publish_date")}, "live", "archive")
                    row = ArticleRow(**{**values, "ref": ref, "archive_id": str(archive_id), "source": source,
                                        "detected_at": archive_detection_time(item.get("created_at"))})
                    session.add(row)
                    session.flush()
                    counts["imported"] += 1
                else:
                    values = {"archive_id": str(archive_id), "source": source}
                    detected = archive_detection_time(item.get("created_at"))
                    if detected is not None:
                        values["detected_at"] = max(row.detected_at or detected, detected)
                    if row.origin == "archive" or row.ref.startswith("ka-"):
                        title = row.title
                        if row.snapshot is None or row.url != url:
                            title = item.get("title") or title
                        values.update(url=url, host=parts.hostname, title=title,
                                      published_at=item.get("publish_date") or row.published_at)
                    if row.url != url:
                        # Enrichment belongs to the old URL and must be fetched again.
                        values.update(content="", snapshot=None, language=None, removed_at=None)
                    changed = merged or any(getattr(row, key) != value for key, value in values.items())
                    for key, value in values.items():
                        setattr(row, key, value)
                    if changed:
                        row.updated_at = now()
                    counts["updated" if changed else "skipped"] += 1
                    session.flush()
                # Observe listing decisions even when metadata is unchanged. Undated
                # listings cannot replace dated revisions: by-article reads refresh
                # undecided articles at most daily and decided non-censored ones
                # at most weekly, oldest check first, within ten reads per cycle.
                if "decision" in item:
                    counts["decisions_changed"] += self._observe_decision(
                        session, row, item.get("audit_id"), item["decision"],
                        item.get("updated_at"), "listing")

    def fill_article(self, ref: str, record, *, expected_url: str,
                     expected_archive_id: str | None, refresh=False) -> bool:
        """Store archive text only if the article still has the identity it was fetched for.

        The fetch happens outside this transaction; a concurrent import may have moved the
        article to another URL (clearing its enrichment) meanwhile. A stale response must
        never attach one page's text to another URL, so it is dropped here.
        """
        from audit.clients.karakutu import first_dead_check_date
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            row = session.get(ArticleRow, ref)
            if row is None or (row.content and not refresh):
                return False
            if refresh and not self._automatic_attempt_allowed(session, row):
                return True
            if row.url != expected_url or row.archive_id != expected_archive_id:
                return False
            if str(record.id) != (expected_archive_id or ref[3:]):
                return False
            versions = sorted(record.versions, key=lambda v: v.check_date or 0)
            content = versions[-1].news_text if versions else record.news_text
            if not content.strip():
                content = record.news_text
            values = without_nul({
                "content": content,
                "language": record.language_code,
                "snapshot": {"versions": [{"title": v.title, "check_date": v.check_date,
                    "content_hash": v.content_hash} for v in versions]},
            })
            if refresh:
                if not values["content"].strip() and row.content.strip():
                    values["content"] = row.content
                values["title"] = without_nul(
                    (versions[-1].title if versions else record.title) or record.title or row.title)
            # Archive check dates are Unix seconds; store ISO, like published_at. Checks are
            # unvalidated upstream data: an unusable date leaves the removal date unknown
            # instead of discarding the article text.
            try:
                dead = first_dead_check_date(record.checks)
                values["removed_at"] = (datetime.fromtimestamp(int(dead), timezone.utc).isoformat()
                                        if dead is not None else None)
            except (TypeError, ValueError, OverflowError, OSError):
                values["removed_at"] = None
            if any(getattr(row, key) != value for key, value in values.items()):
                for key, value in values.items():
                    setattr(row, key, value)
                row.updated_at = now()
            return True

    def add_reaction(self, run_id: str, values: dict) -> dict | None:
        with Session(self.engine) as session, session.begin():
            run = session.get(Run, run_id)
            if run is None:
                return None
            row = Reaction(id="rx_" + uuid4().hex, run_id=run_id, workflow_id=run.workflow_id,
                           created_at=now(), **values)
            session.add(row)
            session.flush()
            return self._reaction(row)

    @staticmethod
    def _active(session: Session, name: str) -> PromptVersion | None:
        activation = session.scalars(select(PromptActivation).where(PromptActivation.name == name)
                                     .order_by(ACTIVATION_ORDER).limit(1)).first()
        return session.get(PromptVersion, activation.version_id) if activation else None

    @staticmethod
    def _version(row: PromptVersion, active_id: str | None, *, text=True) -> dict:
        fields = ["id", "name", "version", "sha256", "origin", "author", "note", "created_at"]
        if text:
            fields.append("text")
        return {**{key: getattr(row, key) for key in fields}, "active": row.id == active_id}

    @staticmethod
    def _activate(session, row, kind, author, note):
        session.add(PromptActivation(id="pa_" + uuid4().hex, name=row.name, version_id=row.id,
                                     kind=kind, author=author, note=note, created_at=now()))

    @staticmethod
    def _insert_version(session, name, text, origin, author, note):
        number = session.scalar(select(func.max(PromptVersion.version)).where(PromptVersion.name == name)) or 0
        row = PromptVersion(id="pv_" + uuid4().hex, name=name, version=number + 1, text=text,
                            sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(), origin=origin,
                            author=author, note=note, created_at=now())
        session.add(row)
        session.flush()
        return row

    def sync_prompt_defaults(self, defaults: dict[str, str]):
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            for name, text in defaults.items():
                existing = session.scalars(select(PromptVersion).where(PromptVersion.name == name)).all()
                if any(row.origin == "default" and row.text == text for row in existing):
                    continue
                active = self._active(session, name)
                row = self._insert_version(session, name, text, "default", "system", "Seeded from source defaults")
                if not existing or (active and active.origin == "default"):
                    self._activate(session, row, "seed" if not existing else "default_update", "system", "Seeded from source defaults")

    def prompt_versions(self, name: str) -> list[dict]:
        with Session(self.engine) as session:
            active = self._active(session, name)
            rows = session.scalars(select(PromptVersion).where(PromptVersion.name == name).order_by(PromptVersion.version.desc())).all()
            return [self._version(row, active.id if active else None, text=False) for row in rows]

    def prompt_version(self, name: str, version: int) -> dict | None:
        with Session(self.engine) as session:
            active = self._active(session, name)
            row = session.scalar(select(PromptVersion).where(PromptVersion.name == name, PromptVersion.version == version))
            return self._version(row, active.id if active else None) if row else None

    def prompt_activations(self, name: str) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(select(PromptActivation).where(PromptActivation.name == name)
                                   .order_by(ACTIVATION_ORDER)).all()
            return [{key: getattr(row, key) for key in ("id", "name", "version_id", "kind", "author", "note", "created_at")} for row in rows]

    def active_prompts(self) -> dict[str, dict]:
        with Session(self.engine) as session:
            names = session.scalars(select(PromptVersion.name).distinct()).all()
            result = {}
            for name in names:
                row = self._active(session, name)
                if row:
                    result[name] = {"version_id": row.id, "version": row.version, "sha256": row.sha256, "text": row.text}
            return result

    def create_prompt_version(self, name: str, text: str, author: str, note: str) -> dict:
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            if session.scalar(select(PromptVersion.id).where(PromptVersion.name == name, PromptVersion.text == text)):
                raise PromptStoreError("duplicate_version")
            row = self._insert_version(session, name, text, "api", author, note)
            active = self._active(session, name)
            return self._version(row, active.id if active else None)

    def activate_prompt(self, name: str, version: int | None, kind: str, author: str, note: str,
                        build_snapshot: Callable[[dict[str, str]], dict], *,
                        validate: Callable[[str], list[str]] | None = None) -> tuple[dict, dict]:
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            active = self._active(session, name)
            if kind == "rollback":
                previous = session.scalars(select(PromptActivation).where(
                    PromptActivation.name == name, PromptActivation.version_id != active.id)
                    .order_by(ACTIVATION_ORDER).limit(1)).first()
                if previous is None:
                    raise PromptStoreError("no_previous_version")
                row = session.get(PromptVersion, previous.version_id)
            else:
                row = session.scalar(select(PromptVersion).where(PromptVersion.name == name, PromptVersion.version == version))
                if row is None:
                    raise PromptStoreError("not_found")
            if validate is not None and validate(row.text):
                raise PromptStoreError("prompt_fails_validation")
            names = session.scalars(select(PromptVersion.name).distinct()).all()
            texts = {}
            for prompt_name in names:
                current = self._active(session, prompt_name)
                if current:
                    texts[prompt_name] = current.text
            texts[name] = row.text
            snapshot = build_snapshot(texts)
            stored = session.get(Workflow, snapshot["id"])
            if stored is None:
                session.add(Workflow(id=snapshot["id"], snapshot=snapshot))
            else:
                snapshot = stored.snapshot
            if active is None or row.id != active.id:
                self._activate(session, row, kind, author, note)
            return self._version(row, row.id, text=False), snapshot

    def model_assignments(self) -> dict[str, str | None]:
        with Session(self.engine) as session:
            rows = session.scalars(select(ModelAssignment).order_by(insertion_order(ModelAssignment))).all()
            return {row.step: row.model for row in rows}

    def assign_model(self, step: str, model: str | None, author: str, note: str,
                     build_snapshot: Callable[[], dict]) -> dict:
        """Commit the append-only assignment and its workflow snapshot together."""
        with Session(self.engine) as session, session.begin():
            begin_write(session.connection())
            session.add(ModelAssignment(id="ma_" + uuid4().hex, step=step, model=model,
                                        author=author, note=note, created_at=now()))
            snapshot = build_snapshot()
            stored = session.get(Workflow, snapshot["id"])
            if stored is None:
                session.add(Workflow(id=snapshot["id"], snapshot=snapshot))
            else:
                snapshot = stored.snapshot
            return snapshot
