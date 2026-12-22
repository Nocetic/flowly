"""Transactional SQLite persistence for workflows, their versions and runs.

One file, ``<host home>/workflows/workflows.sqlite3``, kept with the same
discipline as ``flowly/profile_room_store.py``: WAL, ``synchronous=FULL``, a
private (0600) file, an ``application_id`` and ``user_version`` checked before
anything is written, a process lock around creating the schema, and one
``BEGIN IMMEDIATE`` transaction per change.

Every record is stored as its ``to_json()`` text (camelCase, the graph
embedded) beside the columns that are queried: ids, status, times,
``workflow_id``, ``attempt``, ``revision`` and the graph's
``format_version``. A record is read back with ``from_json``, and every record
is round-tripped through it before it is written, so the store never holds a
row it cannot read.

A flow or run saved by a newer Flowly (a graph ``formatVersion`` above
``FORMAT_VERSION``) is left untouched: lists leave it out, reading it raises
``GraphError("FORMAT_NEWER")``, and an edit of it is refused.

Two answers to one wait (the phone and Desktop at once) are settled by
``answer_wait``: one conditional ``UPDATE ... WHERE answered_at IS NULL``. The
first answer changes the row; the second changes nothing and gets ``None``.

Every saved change of a run (``create_run``, ``save_progress``, an answer
that lands with ``answer_wait``) counts up the run's ``seq`` in the same
transaction: 1 when created, then one more each time. It is kept in its own
column, beside the record, and read back into ``Run.seq``; the apps keep the
copy of a run with the higher ``seq``.

An edit keeps the state it replaces in ``versions``, but not every one: the
canvas saves each gesture, and fifty drags would push out fifty versions.
``_keeps_version`` says which are kept. It asks when the replaced state last
changed in what a version is kept for (its name, or more than its places and
marks) and by whom, which is not the last save: a drag comes after it. That
time and author are kept inside the flow's record, beside ``Workflow``'s own
keys (``changedAt``, ``changedBy``); a record without them, from before or
from an older Flowly, is read by its last save.

``put_workflow`` may carry a ``request_id`` when it creates: the store
remembers which flow a request made (``create_requests``), and a repeat of
the request gets that flow back instead of a second one, also after a
restart. The memory goes with the flow when it is deleted.

Events that start flows
-----------------------
``trigger_events`` is the queue and the memory of what arrived for a flow's
event starts. A row is ``waiting`` until its turn, then ``started`` or
``dropped``; it never goes back. ``create_run`` takes the event a run answers
and moves it in the transaction that saves the run, so there is never a run
without its event moved, nor a moved event without its run, and an event that
is not waiting any more starts nothing (``EventGone``).

``trigger_state`` is what a source keeps for a start: its place, or a web
address's secret. Both tables follow the flow in the transaction that saves
it (``_settle_triggers``): a flow that is not ``on`` has no waiting events and
no place to go on from, so turning it on again starts from that moment, also
when Flowly stopped right after it was turned off.

Schema versions
---------------
``SCHEMA_VERSION`` 1 was the first store; 2 adds ``runs.seq`` and
``create_requests``; 3 adds ``trigger_events`` and ``trigger_state``; 4 adds
``media_spends``. A new file is created at version 1 and brought up by
the same steps an older file is (``_MIGRATIONS``), each version's step in
one transaction under the process lock, so an older file is upgraded in
place, whole or not at all, and a new file can never differ from an
upgraded one. A file of a newer version is refused, untouched.

Pictures and videos a flow made
-------------------------------
``media_spends`` is the ledger the daily limit of picture and video steps is
counted from: one row a try, written before the agent is asked
(``reserve_media``) and settled with what it made (``settle_media``). The
check and the row are one ``BEGIN IMMEDIATE`` transaction, so two runs of a
flow can never both take the last picture. A row that was never settled (the
answer was lost, the host stopped between the two) counts what it asked for:
it may have been made; so does one whose request reached the provider, at
least. Rows outlive the runs they came from, which are pruned by number, not
by age, and go with their flow.

A row goes after two days, unless it is one of the newest ``KEEP_MEDIA_ROWS``
of its flow and kind that count: a clock that jumps ahead and is set back
must never forget a day's pictures. A row dated ahead of the clock counts
until the clock has passed it by a day.

Connections are short-lived, as in the rooms store: each call opens one,
works inside one transaction and closes it. The engine calls the store from
its asyncio loop; the calls are synchronous and brief.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar

from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from loguru import logger

from flowly.workflows.edit import only_places_changed
from flowly.workflows.models import (
    EVENT_KINDS,
    FORMAT_VERSION,
    ID_PATTERN,
    MAX_IMAGES_PER_DAY,
    MAX_VIDEOS_PER_DAY,
    MEDIA_WINDOW_SECONDS,
    WORKFLOW_STATES,
    Graph,
    GraphError,
    Node,
    Run,
    Step,
    Wait,
    Workflow,
    graph_json,
    parse_graph,
)

APPLICATION_ID = 0x464C5946  # ``FLYF``: Flowly workflow store.
SCHEMA_VERSION = 4
MAX_VERSIONS = 50
#: One author's edits less than this far apart are one burst.
BURST_GAP_SECONDS = 120.0
#: Inside a burst, the newest version is enough until it is this old.
BURST_VERSION_SECONDS = 600.0
KEEP_RUNS = 200
#: How many events of a flow are remembered beside those that wait.
KEEP_EVENTS = 500
#: How long a row of ``media_spends`` is kept: twice the window it is counted in.
KEEP_MEDIA_SECONDS = 2 * MEDIA_WINDOW_SECONDS
#: The rows of a flow and kind that count which are kept whatever their age:
#: enough to fill the largest daily limit, since each one counts at least one.
KEEP_MEDIA_ROWS = max(MAX_IMAGES_PER_DAY, MAX_VIDEOS_PER_DAY)
MEDIA_KINDS = ("image", "video")
#: Events that started a run this recently are kept whatever came after them:
#: the limits on how often events may start a flow are counted from them.
KEEP_STARTS_SECONDS = 24 * 3600.0
EVENT_STATES = ("waiting", "started", "dropped")
MAX_EVENT_KEY = 512
MAX_TRIGGER_STATE_BYTES = 256 * 1024
MAX_RECORD_BYTES = 8 * 1024 * 1024
LOCK_TIMEOUT_SECONDS = 30.0
BUSY_TIMEOUT_MS = 5_000
_MAX_SQLITE_INTEGER = 2**63 - 1
WEBHOOK = "webhook"
OPEN_RUN_STATUSES = ("running", "waiting")
_SET_ASIDE_FORMAT = 1_000_000  # of a run ended unread: above any format, so no read meets it
FINISHED_RUN_STATUSES = ("done", "failed", "stopped", "skipped")

# The first schema, as version 1 created it. Never edited: a change is a new
# step in ``_MIGRATIONS``.
_SCHEMA_1 = (
    """
    CREATE TABLE workflows (
        id TEXT NOT NULL PRIMARY KEY,
        name TEXT NOT NULL,
        state TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        format_version INTEGER NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        updated_by TEXT NOT NULL,
        record_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE versions (
        workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL,
        name TEXT NOT NULL,
        format_version INTEGER NOT NULL,
        graph_json TEXT NOT NULL,
        at REAL NOT NULL,
        by TEXT NOT NULL,
        PRIMARY KEY (workflow_id, revision)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE runs (
        id TEXT NOT NULL PRIMARY KEY,
        workflow_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        mode TEXT NOT NULL,
        status TEXT NOT NULL,
        format_version INTEGER NOT NULL,
        started_at REAL NOT NULL,
        ended_at REAL,
        record_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX runs_workflow_idx ON runs(workflow_id, started_at)",
    "CREATE INDEX runs_status_idx ON runs(status)",
    """
    CREATE TABLE steps (
        run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        node_id TEXT NOT NULL,
        attempt INTEGER NOT NULL CHECK (attempt >= 1),
        status TEXT NOT NULL,
        started_at REAL,
        ended_at REAL,
        record_json TEXT NOT NULL,
        PRIMARY KEY (run_id, node_id, attempt)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE waits (
        id TEXT NOT NULL PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        node_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        asked_at REAL NOT NULL,
        answered_at REAL,
        record_json TEXT NOT NULL
    ) WITHOUT ROWID
    """,
    "CREATE INDEX waits_run_idx ON waits(run_id)",
)

# The statements that bring a file from the version before to this one.
_MIGRATIONS: dict[int, tuple[str, ...]] = {
    2: (
        "ALTER TABLE runs ADD COLUMN seq INTEGER NOT NULL DEFAULT 1 CHECK (seq >= 1)",
        """
        CREATE TABLE create_requests (
            request_id TEXT NOT NULL PRIMARY KEY,
            workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
            at REAL NOT NULL
        ) WITHOUT ROWID
        """,
        "CREATE INDEX create_requests_workflow_idx ON create_requests(workflow_id)",
    ),
    # ``values_json`` comes last: a long mail in it then costs nothing to the
    # reads that only count or compare.
    3: (
        """
        CREATE TABLE trigger_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
            node_id TEXT NOT NULL,
            key TEXT NOT NULL,
            item TEXT NOT NULL DEFAULT '',
            at REAL NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('waiting', 'started', 'dropped')),
            started_at REAL,
            values_json TEXT NOT NULL,
            UNIQUE (workflow_id, node_id, key)
        )
        """,
        "CREATE INDEX trigger_events_waiting_idx ON trigger_events(workflow_id, seq) WHERE state = 'waiting'",
        "CREATE INDEX trigger_events_started_idx ON trigger_events(workflow_id, started_at) "
        "WHERE started_at IS NOT NULL",
        """
        CREATE TABLE trigger_state (
            workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
            node_id TEXT NOT NULL,
            state_json TEXT NOT NULL,
            PRIMARY KEY (workflow_id, node_id)
        ) WITHOUT ROWID
        """,
    ),
    # No reference to ``runs``: runs are pruned by number, and what a pruned
    # run made still counts. ``made`` is NULL until the try is settled.
    4: (
        """
        CREATE TABLE media_spends (
            workflow_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            attempt INTEGER NOT NULL CHECK (attempt >= 1),
            kind TEXT NOT NULL CHECK (kind IN ('image', 'video')),
            asked INTEGER NOT NULL CHECK (asked >= 0),
            made INTEGER CHECK (made IS NULL OR made >= 0),
            at REAL NOT NULL,
            PRIMARY KEY (run_id, node_id, attempt)
        ) WITHOUT ROWID
        """,
        "CREATE INDEX media_spends_flow_idx ON media_spends(workflow_id, kind, at)",
        "CREATE INDEX media_spends_at_idx ON media_spends(at)",
    ),
}

_Record = TypeVar("_Record", Workflow, Run, Step, Wait)


class StoreError(RuntimeError):
    """The workflow database cannot be trusted, read or updated."""


class UnreadableRecord(StoreError):  # noqa: N818 - an outcome its callers go on from
    """One saved record cannot be read: it is damaged, or of a Flowly newer than its format says."""


class RevisionConflict(StoreError):  # noqa: N818 - the name the plan gives other tasks
    """The flow was saved by someone else since ``base_revision`` was read."""

    def __init__(self, current: int) -> None:
        super().__init__(
            f"The flow changed since it was loaded (it is now at revision {current}); "
            "load it again and repeat the change."
        )
        self.current = current


class NotFoundError(StoreError):
    """The flow or run a change names is not in the store."""


class EventGone(StoreError):  # noqa: N818 - an outcome the queue goes on from
    """The event a run was to answer does not wait any more; nothing was saved."""


@dataclass(frozen=True)
class MediaReservation:
    """The answer to ``reserve_media``.

    ``used`` is what the flow made (or may have made) of the kind in the
    window before this try. A refused try has ``frees_at``: the time from
    which it would fit.
    """

    granted: bool
    used: int
    frees_at: float | None = None


@dataclass(frozen=True)
class WorkflowVersion:
    """A flow as it was at one earlier revision, saved at ``at`` by ``by``."""

    workflow_id: str
    revision: int
    name: str
    graph: Graph
    at: float
    by: str


@dataclass(frozen=True)
class VersionSummary:
    """A kept version as a list shows it, its graph left unread."""

    revision: int
    name: str
    at: float
    by: str
    steps: int


@dataclass(frozen=True)
class TriggerEvent:
    """Something that arrived for an event start. ``values``: ``{"text", "fields", "files"}``."""

    seq: int
    workflow_id: str
    node_id: str
    key: str
    item: str
    at: float
    values: dict[str, Any]
    state: str


def listens_to(node: Node | None) -> tuple[str, ...] | None:
    """What an event start listens to, without its filters; ``None`` for any other step.

    Read from the settings as they are, so a web address survives the moment
    its step's settings are half written.
    """
    event = node.config.get("event") if node is not None and node.kind == "when" else None
    if not isinstance(event, dict) or event.get("kind") not in EVENT_KINDS:
        return None
    if event["kind"] == WEBHOOK:
        return (WEBHOOK,)
    return (event["kind"], *(str(event.get(key) or "").strip().lower() for key in ("profile", "channel", "repo")))


def _keeps_version(*, by: str, now: float, changed_at: float, changed_by: str, newest: float | None) -> bool:
    """Whether the state an edit replaces is kept.

    It is left out only inside a burst: the same author changed it under
    ``BURST_GAP_SECONDS`` ago, and the newest version (``newest``, the time
    of the state it holds) is under ``BURST_VERSION_SECONDS`` old. So the
    state before a burst, and the other author's last one, are always kept.
    A clock that was set back reads as no burst.
    """
    in_burst = changed_by == by and 0 <= now - changed_at < BURST_GAP_SECONDS
    return not (in_burst and newest is not None and 0 <= now - newest < BURST_VERSION_SECONDS)


class WorkflowStore:
    """The workflows database. Every method is one transaction."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_name(f".{self.path.name}.lock")
        self._clock = clock
        self._open()

    # ── opening ─────────────────────────────────────────────────────

    def _open(self) -> None:
        """Create the file and schema, or check an existing file is ours.

        An existing file is inspected with a plain connection that only
        reads, before WAL or anything else is set on it, so a file of another
        application or of a newer Flowly is refused byte for byte untouched.
        """
        parent = self.path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                parent.chmod(0o700)
            except OSError:
                pass
        with self._process_lock():
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            except OSError as exc:
                raise StoreError(f"The workflow database could not be created ({exc}).") from exc
            else:
                os.close(descriptor)

            application_id, version, objects = self._inspect()
            if application_id == APPLICATION_ID and version == SCHEMA_VERSION:
                pass
            elif application_id == 0 and version == 0 and objects == 0:
                self._create_schema()
            elif application_id == APPLICATION_ID and 1 <= version < SCHEMA_VERSION:
                self._check_integrity()
                self._migrate()
            elif application_id != APPLICATION_ID:
                raise StoreError(
                    f"{self.path} is not a Flowly workflow database; it was left as it is."
                )
            elif version > SCHEMA_VERSION:
                raise StoreError(
                    "The workflow database was written by a newer version of Flowly. "
                    "Update Flowly to use it; it was left as it is."
                )
            else:
                raise StoreError(
                    f"The workflow database has an unknown schema ({version}); it was left as it is."
                )
            try:
                self.path.chmod(0o600)
            except OSError as exc:
                raise StoreError(f"The workflow database could not be made private ({exc}).") from exc
            self._check_integrity()

    @contextmanager
    def _process_lock(self) -> Iterator[None]:
        try:
            with FileLock(str(self.lock_path), timeout=LOCK_TIMEOUT_SECONDS):
                try:
                    self.lock_path.chmod(0o600)
                except OSError:
                    pass
                yield
        except FileLockTimeout as exc:
            raise StoreError(
                "Timed out waiting for another Flowly process to open the workflow database."
            ) from exc

    def _inspect(self) -> tuple[int, int, int]:
        """``(application_id, user_version, schema objects)``, reading only."""
        try:
            connection = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        except sqlite3.Error as exc:
            raise StoreError("The workflow database could not be opened.") from exc
        try:
            application_id = int(connection.execute("PRAGMA application_id").fetchone()[0])
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            objects = int(connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0])
        except sqlite3.DatabaseError as exc:
            raise StoreError(
                f"{self.path} is not a readable database; it was left as it is."
            ) from exc
        finally:
            connection.close()
        return application_id, version, objects

    def _create_schema(self) -> None:
        with self._write() as connection:
            # Checked again inside the write lock: a process that does not
            # take the file lock may have created something meanwhile.
            if int(connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]):
                raise StoreError("The workflow database changed while its schema was being created.")
            for statement in _SCHEMA_1:
                connection.execute(statement)
            connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            connection.execute("PRAGMA user_version = 1")
        self._migrate()

    def _migrate(self) -> None:
        """Bring the file up to ``SCHEMA_VERSION``, one transaction per version."""
        while True:
            with self._write() as connection:
                # Read inside the write lock: another process may have
                # upgraded the file since it was inspected.
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version >= SCHEMA_VERSION:
                    return
                target = version + 1
                steps = _MIGRATIONS.get(target)
                if steps is None:
                    raise StoreError(
                        f"The workflow database cannot be upgraded from schema {version}; it was left as it is."
                    )
                for statement in steps:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version = {target}")
            logger.info("[Workflows] The workflow database was upgraded to schema {}", target)

    def _check_integrity(self) -> None:
        with self._read() as connection:
            result = connection.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise StoreError("The workflow database failed its integrity check.")

    def _connect(self) -> sqlite3.Connection:
        try:
            connection = sqlite3.connect(
                self.path,
                timeout=BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
        except sqlite3.Error as exc:
            raise StoreError("The workflow database could not be opened.") from exc
        try:
            connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA synchronous = FULL")
            selected = str(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]).upper()
            if selected != "WAL":
                raise StoreError("The workflow database could not enable WAL journaling.")
            connection.execute("PRAGMA wal_autocheckpoint = 1000")
        except sqlite3.Error as exc:
            connection.close()
            raise StoreError("The workflow database could not be opened safely.") from exc
        except StoreError:
            connection.close()
            raise
        return connection

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One ``BEGIN IMMEDIATE`` transaction: committed whole or not at all."""
        connection = self._connect()
        try:
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.execute("COMMIT")
            except BaseException as exc:
                if connection.in_transaction:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if isinstance(exc, sqlite3.Error):
                    raise StoreError(
                        f"The workflow database could not commit a change "
                        f"({type(exc).__name__}: {exc})."
                    ) from exc
                raise
        finally:
            connection.close()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        """A read in one snapshot, so a run and its steps agree."""
        connection = self._connect()
        try:
            try:
                connection.execute("BEGIN")
                yield connection
            except sqlite3.Error as exc:
                raise StoreError(
                    f"The workflow database could not be read ({type(exc).__name__}: {exc})."
                ) from exc
            finally:
                if connection.in_transaction:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
        finally:
            connection.close()

    # ── records ─────────────────────────────────────────────────────

    @staticmethod
    def _dump(value: Any, what: str) -> str:
        try:
            text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"The {what} holds a value that is not plain JSON.") from exc
        if len(text.encode("utf-8")) > MAX_RECORD_BYTES:
            raise ValueError(
                f"The {what} is larger than {MAX_RECORD_BYTES // (1024 * 1024)} MiB and was not saved."
            )
        return text

    @classmethod
    def _encode(cls, record: _Record, what: str) -> str:
        """The record's JSON text, after proving ``from_json`` reads it back."""
        raw = record.to_json()
        type(record).from_json(raw)
        return cls._dump(raw, what)

    @staticmethod
    def _decode(kind: type[_Record], text: str, what: str) -> _Record:
        try:
            return kind.from_json(json.loads(text))
        except GraphError as exc:
            if exc.code == "FORMAT_NEWER":
                raise
            raise UnreadableRecord(f"A saved {what} holds a flow that cannot be read ({exc.message}).") from exc
        except (TypeError, ValueError) as exc:
            raise UnreadableRecord(f"A saved {what} cannot be read ({exc}).") from exc

    @staticmethod
    def _need_id(value: Any, what: str) -> None:
        if not isinstance(value, str) or not ID_PATTERN.match(value):
            raise ValueError(f"The {what} must be 1 to 64 letters, digits, '-' or '_'.")

    # ── workflows ───────────────────────────────────────────────────

    def list_workflows(self) -> list[Workflow]:
        """Every flow this Flowly can read, oldest first."""
        with self._read() as connection:
            rows = connection.execute(
                "SELECT record_json FROM workflows WHERE format_version <= ? "
                "ORDER BY created_at ASC, rowid ASC",
                (FORMAT_VERSION,),
            ).fetchall()
            newer = int(
                connection.execute(
                    "SELECT COUNT(*) FROM workflows WHERE format_version > ?",
                    (FORMAT_VERSION,),
                ).fetchone()[0]
            )
        if newer:
            logger.warning(
                "[Workflows] {} flow(s) were saved by a newer Flowly and are left out", newer
            )
        return [self._decode(Workflow, row[0], "flow") for row in rows]

    def workflow_ids(self) -> list[str]:
        """The id of every stored flow, oldest first, of any format.

        Unlike ``list_workflows`` this names the flows a newer Flowly saved
        too, so whatever belongs to them (their schedules) is kept.
        """
        with self._read() as connection:
            rows = connection.execute(
                "SELECT id FROM workflows ORDER BY created_at ASC, rowid ASC"
            ).fetchall()
        return [str(row[0]) for row in rows]

    def workflow_for_request(self, request_id: str) -> Workflow | None:
        """The flow a create with ``request_id`` made, or ``None``."""
        if not isinstance(request_id, str) or not ID_PATTERN.match(request_id):
            return None
        with self._read() as connection:
            row = connection.execute(
                "SELECT w.record_json FROM create_requests r JOIN workflows w ON w.id = r.workflow_id "
                "WHERE r.request_id = ?",
                (request_id,),
            ).fetchone()
        return None if row is None else self._decode(Workflow, row[0], "flow")

    def get_workflow(self, workflow_id: str) -> Workflow | None:
        """The flow, or ``None``. A flow of a newer format raises ``GraphError``."""
        with self._read() as connection:
            row = connection.execute(
                "SELECT record_json FROM workflows WHERE id = ?", (workflow_id,)
            ).fetchone()
        return None if row is None else self._decode(Workflow, row[0], "flow")

    def put_workflow(
        self,
        wf: Workflow,
        *,
        base_revision: int | None,
        by: str,
        request_id: str | None = None,
        keep_previous: bool = False,
    ) -> Workflow:
        """Create (``base_revision=None``) or edit a flow; returns it as saved.

        Creating refuses an id that exists (``RevisionConflict``). A create
        with ``request_id`` that was already made returns the flow it made,
        unchanged, and saves nothing (only creates take one). Editing is
        a compare-and-swap: ``base_revision`` must equal the saved revision,
        else ``RevisionConflict`` with the current one. The edit saves the
        flow at revision + 1 and keeps the state it replaces in ``versions``
        (with the time and author of its last change), unless it changed
        nothing a version is kept for or came inside a burst
        (``_keeps_version``); the newest ``MAX_VERSIONS`` stay.
        ``keep_previous`` keeps it unless the two are equal, places and marks
        included: for an edit that replaces the flow as a whole.

        The store sets the times and ``content_revision``: the new revision
        when more than places and marks changed, else the one before. A
        change of name or state alone is not such a change.

        A flow saved in another state than ``on`` drops its waiting events and
        forgets where its sources were, in the same transaction.
        """
        self._need_id(wf.id, "flow id")
        if wf.state not in WORKFLOW_STATES:
            raise ValueError(f"A flow's state must be one of {', '.join(WORKFLOW_STATES)}.")
        if not isinstance(wf.name, str):
            raise ValueError("A flow's name must be text.")
        if not isinstance(by, str) or not by:
            raise ValueError("A saved flow must say who saved it.")
        if base_revision is not None and (
            not isinstance(base_revision, int) or isinstance(base_revision, bool)
        ):
            raise ValueError("A flow's base revision must be a whole number.")
        if request_id is not None:
            self._need_id(request_id, "create request id")
            if base_revision is not None:
                raise ValueError("Only creating a flow takes a request id.")
        graph = parse_graph(graph_json(wf.graph))
        now = float(self._clock())

        with self._write() as connection:
            row = connection.execute(
                "SELECT revision, format_version, record_json, updated_by "
                "FROM workflows WHERE id = ?",
                (wf.id,),
            ).fetchone()
            if base_revision is None:
                if request_id is not None:
                    made = connection.execute(
                        "SELECT w.record_json FROM create_requests r "
                        "JOIN workflows w ON w.id = r.workflow_id WHERE r.request_id = ?",
                        (request_id,),
                    ).fetchone()
                    if made is not None:
                        return self._decode(Workflow, made[0], "flow")
                if row is not None:
                    raise RevisionConflict(int(row[0]))
                saved = replace(wf, graph=graph, revision=1, content_revision=1, created_at=now, updated_at=now)
                connection.execute(
                    "INSERT INTO workflows(id, name, state, revision, format_version, "
                    "created_at, updated_at, updated_by, record_json) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    self._workflow_row(saved, by, changed_at=now, changed_by=by),
                )
                if request_id is not None:
                    connection.execute(
                        "INSERT INTO create_requests(request_id, workflow_id, at) VALUES(?, ?, ?)",
                        (request_id, saved.id, now),
                    )
                return saved

            if row is None:
                raise NotFoundError(f'There is no flow "{wf.id}"; it may have been deleted.')
            current, stored_format, record_json, previous_by = int(row[0]), int(row[1]), row[2], row[3]
            if stored_format > FORMAT_VERSION:
                raise GraphError(
                    "FORMAT_NEWER",
                    "This flow was saved by a newer version of Flowly. Update Flowly to run or edit it.",
                )
            if current != base_revision:
                raise RevisionConflict(current)
            previous = self._decode(Workflow, record_json, "flow")
            changed_at, changed_by = self._last_change(record_json, previous, previous_by)
            same_content = only_places_changed(previous.graph, graph)
            changed = not same_content or wf.name != previous.name
            if keep_previous:
                keeps = changed or graph != previous.graph
            else:
                keeps = changed and _keeps_version(
                    by=by, now=now, changed_at=changed_at, changed_by=changed_by,
                    newest=self._newest_version_at(connection, wf.id),
                )
            if keeps:
                self._keep_version(connection, previous, at=changed_at, by=changed_by)
            if changed:
                changed_at, changed_by = now, by
            saved = replace(
                wf,
                graph=graph,
                revision=current + 1,
                content_revision=previous.content_revision if same_content else current + 1,
                created_at=previous.created_at,
                updated_at=now,
            )
            connection.execute(
                "UPDATE workflows SET name = ?, state = ?, revision = ?, format_version = ?, "
                "created_at = ?, updated_at = ?, updated_by = ?, record_json = ? WHERE id = ?",
                (*self._workflow_row(saved, by, changed_at=changed_at, changed_by=changed_by)[1:], saved.id),
            )
            self._settle_triggers(connection, previous, saved)
            return saved

    @staticmethod
    def _last_change(record_json: str, wf: Workflow, saved_by: str) -> tuple[float, str]:
        """When and by whom the saved flow was last changed in what a version is kept for."""
        raw = json.loads(record_json)
        at, by = raw.get("changedAt"), raw.get("changedBy")
        if isinstance(at, (int, float)) and not isinstance(at, bool) and isinstance(by, str) and by:
            return float(at), by
        return wf.updated_at, saved_by

    @staticmethod
    def _newest_version_at(connection: sqlite3.Connection, workflow_id: str) -> float | None:
        row = connection.execute(
            "SELECT at FROM versions WHERE workflow_id = ? ORDER BY revision DESC LIMIT 1", (workflow_id,)
        ).fetchone()
        return None if row is None else float(row[0])

    def _keep_version(self, connection: sqlite3.Connection, wf: Workflow, *, at: float, by: str) -> None:
        """Keep ``wf`` as a version, and only the newest ``MAX_VERSIONS`` of its flow."""
        connection.execute(
            "INSERT OR REPLACE INTO versions(workflow_id, revision, name, format_version, "
            "graph_json, at, by) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (
                wf.id,
                wf.revision,
                wf.name,
                wf.graph.format_version,
                self._dump(graph_json(wf.graph), "flow version"),
                at,
                by,
            ),
        )
        connection.execute(
            "DELETE FROM versions WHERE workflow_id = ? AND revision NOT IN ("
            "SELECT revision FROM versions WHERE workflow_id = ? "
            "ORDER BY revision DESC LIMIT ?)",
            (wf.id, wf.id, MAX_VERSIONS),
        )

    def _workflow_row(self, wf: Workflow, by: str, *, changed_at: float, changed_by: str) -> tuple[Any, ...]:
        raw = wf.to_json()
        Workflow.from_json(raw)
        return (
            wf.id,
            wf.name,
            wf.state,
            wf.revision,
            wf.graph.format_version,
            wf.created_at,
            wf.updated_at,
            by,
            self._dump({**raw, "changedAt": changed_at, "changedBy": changed_by}, "flow"),
        )

    def version_summaries(self, workflow_id: str) -> list[VersionSummary]:
        """The flow's earlier revisions, newest first, their graphs left unread.

        SQLite counts the steps: fifty graphs read back for a list would hold
        the loop for longer than the list is worth. One of a newer format is
        in the list too; reading it is refused.
        """
        with self._read() as connection:
            rows = connection.execute(
                "SELECT revision, name, at, by, json_array_length(graph_json, '$.nodes') FROM versions "
                "WHERE workflow_id = ? ORDER BY revision DESC",
                (workflow_id,),
            ).fetchall()
        return [
            VersionSummary(revision=int(revision), name=str(name), at=float(at), by=str(by), steps=int(steps or 0))
            for revision, name, at, by, steps in rows
        ]

    def get_version(self, workflow_id: str, revision: int) -> WorkflowVersion | None:
        """One earlier revision, or ``None``. One of a newer format raises ``GraphError``."""
        if not 1 <= revision <= _MAX_SQLITE_INTEGER:
            return None
        with self._read() as connection:
            row = connection.execute(
                "SELECT revision, name, graph_json, at, by FROM versions WHERE workflow_id = ? AND revision = ?",
                (workflow_id, revision),
            ).fetchone()
        return None if row is None else self._version_of(workflow_id, row)

    def list_versions(self, workflow_id: str) -> list[WorkflowVersion]:
        """The flow's earlier revisions with their graphs, oldest first (at most ``MAX_VERSIONS``)."""
        with self._read() as connection:
            rows = connection.execute(
                "SELECT revision, name, graph_json, at, by FROM versions "
                "WHERE workflow_id = ? ORDER BY revision ASC",
                (workflow_id,),
            ).fetchall()
        return [self._version_of(workflow_id, row) for row in rows]

    @staticmethod
    def _version_of(workflow_id: str, row: Any) -> WorkflowVersion:
        revision, name, graph_text, at, by = row
        try:
            graph = parse_graph(graph_text)
        except GraphError as exc:
            if exc.code == "FORMAT_NEWER":
                raise
            raise StoreError(f"A saved flow version cannot be read ({exc.message}).") from exc
        return WorkflowVersion(
            workflow_id=workflow_id,
            revision=int(revision),
            name=str(name),
            graph=graph,
            at=float(at),
            by=str(by),
        )

    def delete_workflow(self, workflow_id: str) -> bool:
        """Delete the flow, its versions and the create request that made it.

        Its runs are left, as an open one may still be ending; the service
        deletes the finished ones next (``forget_runs_of_gone_flows``).
        """
        with self._write() as connection:
            cursor = connection.execute("DELETE FROM workflows WHERE id = ?", (workflow_id,))
            connection.execute("DELETE FROM media_spends WHERE workflow_id = ?", (workflow_id,))
            return cursor.rowcount > 0

    # ── pictures and videos a flow made ─────────────────────────────

    def reserve_media(
        self,
        *,
        workflow_id: str,
        run_id: str,
        node_id: str,
        attempt: int,
        kind: str,
        asked: int,
        limit: int,
        at: float,
        window: float = MEDIA_WINDOW_SECONDS,
    ) -> MediaReservation:
        """Count ``asked`` against the flow's ``limit`` of ``kind`` for the ``window`` before ``at``.

        Granted: the try's row is written (a row of the same try is replaced).
        Refused: nothing is written. One transaction either way.
        """
        if kind not in MEDIA_KINDS:
            raise ValueError("A media reservation is for pictures or videos.")
        for label, value, least in (("attempt", attempt, 1), ("asked", asked, 0), ("limit", limit, 0)):
            if isinstance(value, bool) or not isinstance(value, int) or value < least:
                raise ValueError(f"A media reservation's {label} must be a whole number of at least {least}.")
        if not math.isfinite(at) or not math.isfinite(window) or window <= 0:
            raise ValueError("A media reservation needs a time and a window.")
        with self._write() as connection:
            self._forget_media(connection, at)
            counted = connection.execute(
                "SELECT at, COALESCE(made, asked) FROM media_spends WHERE workflow_id = ? AND kind = ? "
                "AND at > ? AND NOT (run_id = ? AND node_id = ? AND attempt = ?) ORDER BY at ASC",
                (workflow_id, kind, at - window, run_id, node_id, attempt),
            ).fetchall()
            used = sum(int(row[1]) for row in counted)
            if used + asked > limit:
                need = used + asked - limit
                freed = 0
                frees_at: float | None = None
                for when, number in counted:
                    freed += int(number)
                    if freed >= need:
                        frees_at = float(when) + window
                        break
                return MediaReservation(granted=False, used=used, frees_at=frees_at)
            connection.execute(
                "INSERT INTO media_spends(workflow_id, run_id, node_id, attempt, kind, asked, made, at) "
                "VALUES(?, ?, ?, ?, ?, ?, NULL, ?) ON CONFLICT(run_id, node_id, attempt) DO UPDATE SET "
                "workflow_id = excluded.workflow_id, kind = excluded.kind, asked = excluded.asked, "
                "made = NULL, at = excluded.at",
                (workflow_id, run_id, node_id, attempt, kind, asked, at),
            )
            return MediaReservation(granted=True, used=used)

    def settle_media(
        self, run_id: str, node_id: str, attempt: int, *, made: int, at: float, submitted: bool = True,
    ) -> None:
        """Say what a reserved try made; a try with no row is left alone.

        A try whose request was ``submitted`` to the provider may be paid for
        whatever came of it: it counts at least what it asked for.
        """
        if isinstance(made, bool) or not isinstance(made, int) or made < 0:
            raise ValueError("What a try made is a whole number of at least 0.")
        with self._write() as connection:
            connection.execute(
                "UPDATE media_spends SET made = CASE WHEN ? THEN MAX(asked, ?) ELSE ? END "
                "WHERE run_id = ? AND node_id = ? AND attempt = ?",
                (1 if submitted else 0, made, made, run_id, node_id, attempt),
            )
            self._forget_media(connection, at)

    def media_made(self, workflow_id: str, kind: str, *, since: float) -> int:
        """What the flow made (or may have made) of ``kind`` after ``since``."""
        with self._read() as connection:
            row = connection.execute(
                "SELECT COALESCE(SUM(COALESCE(made, asked)), 0) FROM media_spends "
                "WHERE workflow_id = ? AND kind = ? AND at > ?",
                (workflow_id, kind, since),
            ).fetchone()
        return int(row[0])

    @staticmethod
    def _forget_media(connection: sqlite3.Connection, now: float) -> None:
        """Drop rows older than two days that no wrong clock could make count again."""
        if not math.isfinite(now):
            return
        cut = now - KEEP_MEDIA_SECONDS
        connection.execute(
            "WITH ranked AS ("
            " SELECT run_id, node_id, attempt, ROW_NUMBER() OVER ("
            "  PARTITION BY workflow_id, kind ORDER BY at DESC, run_id DESC, node_id DESC, attempt DESC"
            " ) AS place FROM media_spends WHERE at < ? AND COALESCE(made, asked) > 0"
            ") "
            "DELETE FROM media_spends WHERE at < ? AND (COALESCE(made, asked) = 0 "
            "OR (run_id, node_id, attempt) IN (SELECT run_id, node_id, attempt FROM ranked WHERE place > ?))",
            (cut, cut, KEEP_MEDIA_ROWS),
        )

    # ── runs ────────────────────────────────────────────────────────

    def create_run(self, run: Run, steps: list[Step], *, event: int | None = None) -> int:
        """Save a new run (``seq`` 1) and its first steps, then prune the flow's old runs.

        Returns how many old runs were pruned (their long outputs are the
        engine's to delete).

        ``event`` is the ``seq`` of the waiting event the run answers: it is
        marked in the same transaction, ``dropped`` by a ``skipped`` run and
        ``started`` by any other. ``EventGone`` when it does not wait any more.
        """
        self._need_id(run.id, "run id")
        steps = list(steps)
        self._check_owner(run, steps, ())
        with self._write() as connection:
            exists = connection.execute("SELECT 1 FROM runs WHERE id = ?", (run.id,)).fetchone()
            if exists is not None:
                raise StoreError(f'A run with the id "{run.id}" already exists.')
            connection.execute(
                "INSERT INTO runs(id, workflow_id, revision, mode, status, format_version, "
                "started_at, ended_at, record_json, seq) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                self._run_row(run),
            )
            for step in steps:
                self._write_step(connection, step)
            if event is not None:
                state = "dropped" if run.status == "skipped" else "started"
                if not self._move_event(connection, event, state, at=run.started_at, workflow_id=run.workflow_id):
                    raise EventGone("This event was already taken, or dropped when its flow was turned off.")
            return self._prune(connection, run.workflow_id, KEEP_RUNS)

    def run_ids(self) -> set[str]:
        """The id of every run the store holds."""
        with self._read() as connection:
            return {row[0] for row in connection.execute("SELECT id FROM runs")}

    def forget_runs_of_gone_flows(self, workflow_id: str | None = None) -> int:
        """Delete the finished runs of a flow that is gone (of every such flow, with no id).

        A deleted flow's runs are seen nowhere any more; an open one is left
        to end first. Returns how many were deleted.
        """
        marks = ", ".join("?" for _ in FINISHED_RUN_STATUSES)
        only = " AND workflow_id = ?" if workflow_id is not None else ""
        with self._write() as connection:
            cursor = connection.execute(
                f"DELETE FROM runs WHERE status IN ({marks}) "
                f"AND workflow_id NOT IN (SELECT id FROM workflows){only}",
                (*FINISHED_RUN_STATUSES, *((workflow_id,) if workflow_id is not None else ())),
            )
            return cursor.rowcount

    def save_progress(self, run: Run, steps: Iterable[Step] = (), waits: Iterable[Wait] = ()) -> None:
        """Save the run, upsert steps by (run, node, attempt) and waits by id, in one transaction.

        A wait that is already answered in the store keeps its answer: an
        unanswered copy saved later never reopens it. The run's ``seq`` goes
        up by one, whatever ``run.seq`` says.
        """
        steps = list(steps)
        waits = list(waits)
        self._check_owner(run, steps, waits)
        with self._write() as connection:
            row = self._run_row(run)
            cursor = connection.execute(
                "UPDATE runs SET workflow_id = ?, revision = ?, mode = ?, status = ?, "
                "format_version = ?, started_at = ?, ended_at = ?, record_json = ?, "
                "seq = seq + 1 WHERE id = ?",
                (*row[1:], run.id),
            )
            if cursor.rowcount != 1:
                raise NotFoundError(f'There is no run "{run.id}".')
            for step in steps:
                self._write_step(connection, step)
            for wait in waits:
                self._write_wait(connection, wait)

    @staticmethod
    def _check_owner(run: Run, steps: Iterable[Step], waits: Iterable[Wait]) -> None:
        for step in steps:
            if step.run_id != run.id:
                raise ValueError(f'Step "{step.node_id}" belongs to run "{step.run_id}", not "{run.id}".')
        for wait in waits:
            if wait.run_id != run.id:
                raise ValueError(f'Wait "{wait.id}" belongs to run "{wait.run_id}", not "{run.id}".')

    def _run_row(self, run: Run) -> tuple[Any, ...]:
        return (
            run.id,
            run.workflow_id,
            run.revision,
            run.mode,
            run.status,
            run.graph.format_version,
            run.started_at,
            run.ended_at,
            self._encode(run, "run"),
        )

    def _write_step(self, connection: sqlite3.Connection, step: Step) -> None:
        connection.execute(
            "INSERT INTO steps(run_id, node_id, attempt, status, started_at, ended_at, record_json) "
            "VALUES(?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, node_id, attempt) DO UPDATE SET "
            "status = excluded.status, started_at = excluded.started_at, "
            "ended_at = excluded.ended_at, record_json = excluded.record_json",
            (
                step.run_id,
                step.node_id,
                step.attempt,
                step.status,
                step.started_at,
                step.ended_at,
                self._encode(step, "step"),
            ),
        )

    def _write_wait(self, connection: sqlite3.Connection, wait: Wait) -> None:
        self._need_id(wait.id, "wait id")
        held = connection.execute("SELECT run_id FROM waits WHERE id = ?", (wait.id,)).fetchone()
        if held is not None and held[0] != wait.run_id:
            raise ValueError(f'Wait "{wait.id}" already belongs to run "{held[0]}".')
        connection.execute(
            "INSERT INTO waits(id, run_id, node_id, kind, asked_at, answered_at, record_json) "
            "VALUES(?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "node_id = excluded.node_id, kind = excluded.kind, asked_at = excluded.asked_at, "
            "answered_at = excluded.answered_at, record_json = excluded.record_json "
            "WHERE waits.answered_at IS NULL",
            (
                wait.id,
                wait.run_id,
                wait.node_id,
                wait.kind,
                wait.asked_at,
                wait.answered_at,
                self._encode(wait, "wait"),
            ),
        )

    def get_run(self, run_id: str) -> tuple[Run, list[Step], list[Wait]] | None:
        """The run, every attempt of every step (by node, then attempt) and its waits."""
        with self._read() as connection:
            row = connection.execute(
                "SELECT record_json, seq FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row is None:
                return None
            step_rows = connection.execute(
                "SELECT record_json FROM steps WHERE run_id = ? ORDER BY node_id ASC, attempt ASC",
                (run_id,),
            ).fetchall()
            wait_rows = connection.execute(
                "SELECT record_json FROM waits WHERE run_id = ? ORDER BY asked_at ASC, id ASC",
                (run_id,),
            ).fetchall()
        run = self._run_of(row)
        steps = [self._decode(Step, item[0], "step") for item in step_rows]
        waits = [self._decode(Wait, item[0], "wait") for item in wait_rows]
        return run, steps, waits

    def list_runs(self, workflow_id: str, limit: int = 20) -> list[Run]:
        """The flow's runs, newest first. Runs of a newer format, or not readable, are left out."""
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("A list of runs needs a limit of 1 or more.")
        with self._read() as connection:
            rows = connection.execute(
                "SELECT record_json, seq FROM runs WHERE workflow_id = ? AND format_version <= ? "
                "ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (workflow_id, FORMAT_VERSION, limit),
            ).fetchall()
        return self._readable(rows)

    def _readable(self, rows: Iterable[Any]) -> list[Run]:
        runs: list[Run] = []
        for row in rows:
            try:
                runs.append(self._run_of(row))
            except UnreadableRecord as exc:
                logger.warning("[Workflows] A run is left out: {}", exc)
        return runs

    def set_aside_run(self, run_id: str, *, at: float) -> None:
        """End an open run that cannot be read, without reading it.

        It counts as failed, and its format as one no Flowly reads, so nothing
        meets it again; its flow is free. It goes with the flow's older runs.
        """
        marks = ", ".join("?" for _ in OPEN_RUN_STATUSES)
        with self._write() as connection:
            connection.execute(
                f"UPDATE runs SET status = 'failed', ended_at = ?, format_version = ? "
                f"WHERE id = ? AND status IN ({marks})",
                (float(at), _SET_ASIDE_FORMAT, run_id, *OPEN_RUN_STATUSES),
            )

    def newest_open_run(self, workflow_id: str) -> Run | None:
        """The flow's newest run that is running or waiting; one not readable is left out."""
        with self._read() as connection:
            rows = connection.execute(
                "SELECT record_json, seq FROM runs WHERE workflow_id = ? AND status IN (?, ?) "
                "AND format_version <= ? ORDER BY started_at DESC, rowid DESC",
                (workflow_id, *OPEN_RUN_STATUSES, FORMAT_VERSION),
            ).fetchall()
        return next(iter(self._readable(rows)), None)

    def open_run_ids(self, *, workflow_id: str | None = None) -> list[str]:
        """Runs still running or waiting (of one flow, if given), oldest first.

        A newer format's are left out.
        """
        query = "SELECT id FROM runs WHERE status IN (?, ?) AND format_version <= ?"
        args: tuple[Any, ...] = (*OPEN_RUN_STATUSES, FORMAT_VERSION)
        if workflow_id is not None:
            query += " AND workflow_id = ?"
            args += (workflow_id,)
        with self._read() as connection:
            rows = connection.execute(query + " ORDER BY started_at ASC, rowid ASC", args).fetchall()
        return [str(row[0]) for row in rows]

    def _run_of(self, row: Any) -> Run:
        """A run read back from ``(record_json, seq)``: the record with the store's count."""
        return replace(self._decode(Run, row[0], "run"), seq=int(row[1]))

    def prune_runs(self, workflow_id: str, keep: int = 200) -> int:
        """Delete the flow's finished runs beyond the newest ``keep``, with their steps and waits.

        Running and waiting runs are never deleted nor counted. Returns how
        many runs were deleted.
        """
        if not isinstance(keep, int) or isinstance(keep, bool) or keep < 0:
            raise ValueError("The number of runs to keep must be 0 or more.")
        with self._write() as connection:
            return self._prune(connection, workflow_id, keep)

    @staticmethod
    def _prune(connection: sqlite3.Connection, workflow_id: str, keep: int) -> int:
        marks = ", ".join("?" for _ in FINISHED_RUN_STATUSES)
        cursor = connection.execute(
            "DELETE FROM runs WHERE id IN ("
            f"SELECT id FROM runs WHERE workflow_id = ? AND status IN ({marks}) "
            "ORDER BY started_at DESC, rowid DESC LIMIT -1 OFFSET ?)",
            (workflow_id, *FINISHED_RUN_STATUSES, keep),
        )
        return cursor.rowcount

    # ── waits ───────────────────────────────────────────────────────

    def find_wait(self, wait_id: str) -> Wait | None:
        """One wait by id, answered or not, whatever its run's status; ``None`` if unknown.

        A run that ended is not among the open runs, so this is how an answer
        that arrives after its run ended (or after a restart that left nothing
        in memory) finds out it came too late.
        """
        if not isinstance(wait_id, str) or not wait_id:
            return None
        with self._read() as connection:
            row = connection.execute(
                "SELECT record_json FROM waits WHERE id = ?", (wait_id,)
            ).fetchone()
        return None if row is None else self._decode(Wait, row[0], "wait")

    def answer_wait(self, wait_id: str, *, answer: str, text: str, by: str, at: float) -> Wait | None:
        """Answer an open wait once. ``None`` when it is already answered or gone.

        The answer lands through ``UPDATE ... WHERE answered_at IS NULL``, so
        of two answers at once (phone and Desktop) exactly one changes the row.
        The answer that lands counts up its run's ``seq``.
        """
        for name, value in (("answer", answer), ("text", text), ("by", by)):
            if not isinstance(value, str):
                raise ValueError(f"A wait's {name} must be text.")
        if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
            raise ValueError("A wait's answer time must be a number.")
        with self._write() as connection:
            row = connection.execute(
                "SELECT record_json FROM waits WHERE id = ? AND answered_at IS NULL", (wait_id,)
            ).fetchone()
            if row is None:
                return None
            wait = self._decode(Wait, row[0], "wait")
            answered = replace(wait, answered_at=float(at), answer=answer, text=text, by=by)
            cursor = connection.execute(
                "UPDATE waits SET answered_at = ?, record_json = ? "
                "WHERE id = ? AND answered_at IS NULL",
                (answered.answered_at, self._encode(answered, "wait"), wait_id),
            )
            if cursor.rowcount != 1:
                return None
            connection.execute("UPDATE runs SET seq = seq + 1 WHERE id = ?", (answered.run_id,))
            return answered

    # ── events that start flows ─────────────────────────────────────

    def add_event(
        self,
        workflow_id: str,
        node_id: str,
        *,
        key: str,
        values: dict[str, Any],
        at: float,
        item: str = "",
        state: str = "waiting",
    ) -> bool:
        """Remember something that arrived for a start. False: ``key`` was seen before.

        ``state`` is ``dropped`` for what is only remembered, so that it is not
        taken again. ``NotFoundError`` when there is no such flow.
        """
        self._need_id(node_id, "step id")
        if not isinstance(key, str) or not 0 < len(key) <= MAX_EVENT_KEY:
            raise ValueError(f"An event's key must be 1 to {MAX_EVENT_KEY} characters.")
        if not isinstance(item, str) or state not in ("waiting", "dropped"):
            raise ValueError("An event's item must be text, and a new event waits or is dropped.")
        if not isinstance(values, dict):
            raise ValueError("An event's values must be an object.")
        text = self._dump(values, "event")
        with self._write() as connection:
            if connection.execute("SELECT 1 FROM workflows WHERE id = ?", (workflow_id,)).fetchone() is None:
                raise NotFoundError(f'There is no flow "{workflow_id}"; it may have been deleted.')
            cursor = connection.execute(
                "INSERT INTO trigger_events(workflow_id, node_id, key, item, at, state, values_json) "
                "VALUES(?, ?, ?, ?, ?, ?, ?) ON CONFLICT(workflow_id, node_id, key) DO NOTHING",
                (workflow_id, node_id, key, item, float(at), state, text),
            )
            if cursor.rowcount != 1:
                return False
            self._prune_events(connection, workflow_id)
            return True

    def next_event(self, workflow_id: str) -> TriggerEvent | None:
        """The oldest event of the flow that waits."""
        return self._one_event("workflow_id = ? AND state = 'waiting' ORDER BY seq ASC", (workflow_id,))

    def last_event(self, workflow_id: str, node_id: str) -> TriggerEvent | None:
        """The newest event of a start, whatever became of it."""
        return self._one_event("workflow_id = ? AND node_id = ? ORDER BY seq DESC", (workflow_id, node_id))

    def _one_event(self, where: str, args: tuple[Any, ...]) -> TriggerEvent | None:
        with self._read() as connection:
            row = connection.execute(
                "SELECT seq, workflow_id, node_id, key, item, at, values_json, state FROM trigger_events "
                f"WHERE {where} LIMIT 1",
                args,
            ).fetchone()
        if row is None:
            return None
        values = json.loads(row[6])
        return TriggerEvent(
            seq=int(row[0]), workflow_id=row[1], node_id=row[2], key=row[3], item=row[4], at=float(row[5]),
            values=values if isinstance(values, dict) else {}, state=row[7],
        )

    def mark_event(self, seq: int, state: str) -> bool:
        """Move a waiting event to ``started`` or ``dropped``. False: it does not wait any more.

        An event that gets a run is moved by ``create_run`` instead, with it.
        """
        if state not in ("started", "dropped"):
            raise ValueError("An event that waits is either started or dropped.")
        with self._write() as connection:
            return self._move_event(connection, seq, state, at=float(self._clock()))

    @staticmethod
    def _move_event(
        connection: sqlite3.Connection, seq: int, state: str, *, at: float, workflow_id: str | None = None
    ) -> bool:
        query = "UPDATE trigger_events SET state = ?, started_at = ? WHERE seq = ? AND state = 'waiting'"
        args: tuple[Any, ...] = (state, at if state == "started" else None, seq)
        if workflow_id is not None:
            query += " AND workflow_id = ?"
            args += (workflow_id,)
        return connection.execute(query, args).rowcount == 1

    def waiting_events(self, workflow_id: str) -> int:
        """How many events of the flow wait their turn."""
        with self._read() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM trigger_events WHERE workflow_id = ? AND state = 'waiting'", (workflow_id,)
            ).fetchone()
        return int(row[0])

    def drop_events(self, workflow_id: str) -> int:
        """Drop what waits for the flow; returns how many events that were."""
        with self._write() as connection:
            return self._drop_waiting(connection, workflow_id)

    @staticmethod
    def _drop_waiting(connection: sqlite3.Connection, workflow_id: str) -> int:
        return connection.execute(
            "UPDATE trigger_events SET state = 'dropped' WHERE workflow_id = ? AND state = 'waiting'",
            (workflow_id,),
        ).rowcount

    def flows_with_waiting_events(self) -> list[str]:
        """The flows something waits for, the one that waits longest first."""
        with self._read() as connection:
            rows = connection.execute(
                "SELECT workflow_id FROM trigger_events WHERE state = 'waiting' "
                "GROUP BY workflow_id ORDER BY MIN(seq) ASC"
            ).fetchall()
        return [str(row[0]) for row in rows]

    def event_starts(
        self, workflow_id: str, *, since: float, until: float = math.inf, item: str | None = None
    ) -> list[float]:
        """When events started the flow after ``since`` up to ``until``, oldest first (about one ``item``, if given)."""
        query = "SELECT started_at FROM trigger_events WHERE workflow_id = ? AND started_at > ? AND started_at <= ?"
        args: tuple[Any, ...] = (workflow_id, since, until)
        if item is not None:
            query += " AND item = ?"
            args += (item,)
        with self._read() as connection:
            rows = connection.execute(query + " ORDER BY started_at ASC", args).fetchall()
        return [float(row[0]) for row in rows]

    def event_counts(self, workflow_id: str) -> dict[str, tuple[float, int]]:
        """For each start something arrived for: when the newest came, and how many wait."""
        with self._read() as connection:
            rows = connection.execute(
                "SELECT node_id, MAX(at), SUM(state = 'waiting') FROM trigger_events "
                "WHERE workflow_id = ? GROUP BY node_id",
                (workflow_id,),
            ).fetchall()
        return {str(node_id): (float(at), int(waiting)) for node_id, at, waiting in rows}

    @staticmethod
    def _prune_events(connection: sqlite3.Connection, workflow_id: str) -> None:
        """Keep the newest ``KEEP_EVENTS``, what waits, the newest of each start, and the recent starts.

        What an event said is read again only while it waits or is its start's
        newest: of the others only the key and the times stay.
        """
        newest = "SELECT MAX(seq) FROM trigger_events WHERE workflow_id = ? GROUP BY node_id"
        connection.execute(
            "UPDATE trigger_events SET values_json = '{}' WHERE workflow_id = ? AND state != 'waiting' "
            f"AND values_json != '{{}}' AND seq NOT IN ({newest})",
            (workflow_id, workflow_id),
        )
        connection.execute(
            "DELETE FROM trigger_events WHERE workflow_id = ? AND state != 'waiting' "
            "AND (started_at IS NULL OR started_at < "
            "(SELECT MAX(at) FROM trigger_events WHERE workflow_id = ?) - ?) "
            f"AND seq NOT IN ({newest}) AND seq NOT IN ("
            "SELECT seq FROM trigger_events WHERE workflow_id = ? ORDER BY seq DESC LIMIT ?)",
            (workflow_id, workflow_id, KEEP_STARTS_SECONDS, workflow_id, workflow_id, KEEP_EVENTS),
        )

    # ── what sources keep ───────────────────────────────────────────

    def get_trigger_state(self, workflow_id: str, node_id: str) -> dict[str, Any]:
        """What the start's source saved last; ``{}`` when nothing."""
        with self._read() as connection:
            row = connection.execute(
                "SELECT state_json FROM trigger_state WHERE workflow_id = ? AND node_id = ?", (workflow_id, node_id)
            ).fetchone()
        state = json.loads(row[0]) if row is not None else None
        return state if isinstance(state, dict) else {}

    def set_trigger_state(self, workflow_id: str, node_id: str, state: dict[str, Any]) -> None:
        """Keep a source's state for a start, in place of the one before."""
        self._need_id(node_id, "step id")
        if not isinstance(state, dict):
            raise ValueError("What a source keeps must be an object.")
        text = self._dump(state, "source's state")
        if len(text.encode("utf-8")) > MAX_TRIGGER_STATE_BYTES:
            raise ValueError(f"What a source keeps must be at most {MAX_TRIGGER_STATE_BYTES // 1024} KiB.")
        with self._write() as connection:
            if connection.execute("SELECT 1 FROM workflows WHERE id = ?", (workflow_id,)).fetchone() is None:
                raise NotFoundError(f'There is no flow "{workflow_id}"; it may have been deleted.')
            connection.execute(
                "INSERT INTO trigger_state(workflow_id, node_id, state_json) VALUES(?, ?, ?) "
                "ON CONFLICT(workflow_id, node_id) DO UPDATE SET state_json = excluded.state_json",
                (workflow_id, node_id, text),
            )

    def trigger_state_ids(self, workflow_id: str) -> set[str]:
        """The starts something is kept for, a deleted one whose web address is kept for undo among them."""
        with self._read() as connection:
            rows = connection.execute(
                "SELECT node_id FROM trigger_state WHERE workflow_id = ?", (workflow_id,)
            ).fetchall()
        return {str(row[0]) for row in rows}

    def rest_triggers(self, wf: Workflow) -> None:
        """Drop what waits for the flow and forget its sources' places, as turning it off does."""
        with self._write() as connection:
            self._settle_triggers(connection, wf, replace(wf, state="paused"))

    def _settle_triggers(self, connection: sqlite3.Connection, old: Workflow, new: Workflow) -> None:
        """Bring a flow's events and its sources' states in step with the flow as it is saved now.

        Nothing waits for a flow that is not ``on``. The events of a step that
        no longer listens to the same place go. A source's place is good only
        while the flow stays on and the step listens to the same place. A web
        address stays as long as its step is not made into another start, also
        while the step is deleted: undoing that brings the address back.
        """
        if new.state != "on":
            self._drop_waiting(connection, new.id)
        stays_on = old.state == "on" and new.state == "on"
        rows = connection.execute(
            "SELECT DISTINCT node_id FROM trigger_events WHERE workflow_id = ?", (new.id,)
        ).fetchall()
        for (node_id,) in rows:
            before, after = listens_to(old.graph.node(node_id)), listens_to(new.graph.node(node_id))
            if after is None or before != after:
                connection.execute(
                    "DELETE FROM trigger_events WHERE workflow_id = ? AND node_id = ?", (new.id, node_id)
                )
        rows = connection.execute("SELECT node_id FROM trigger_state WHERE workflow_id = ?", (new.id,)).fetchall()
        for (node_id,) in rows:
            before, after = listens_to(old.graph.node(node_id)), listens_to(new.graph.node(node_id))
            address = (WEBHOOK,)
            keeps = (
                before in (None, address) if after in (None, address)
                else stays_on and before == after
            )
            if not keeps:
                connection.execute(
                    "DELETE FROM trigger_state WHERE workflow_id = ? AND node_id = ?", (new.id, node_id)
                )
