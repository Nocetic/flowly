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

from flowly.workflows.models import (
    FORMAT_VERSION,
    ID_PATTERN,
    WORKFLOW_STATES,
    Graph,
    GraphError,
    Run,
    Step,
    Wait,
    Workflow,
    graph_json,
    parse_graph,
)

APPLICATION_ID = 0x464C5946  # ``FLYF``: Flowly workflow store.
SCHEMA_VERSION = 1
MAX_VERSIONS = 50
KEEP_RUNS = 200
MAX_RECORD_BYTES = 8 * 1024 * 1024
LOCK_TIMEOUT_SECONDS = 30.0
BUSY_TIMEOUT_MS = 5_000
OPEN_RUN_STATUSES = ("running", "waiting")
FINISHED_RUN_STATUSES = ("done", "failed", "stopped", "skipped")

_SCHEMA = (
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

_Record = TypeVar("_Record", Workflow, Run, Step, Wait)


class StoreError(RuntimeError):
    """The workflow database cannot be trusted, read or updated."""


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


@dataclass(frozen=True)
class WorkflowVersion:
    """A flow as it was at one earlier revision, saved at ``at`` by ``by``."""

    workflow_id: str
    revision: int
    name: str
    graph: Graph
    at: float
    by: str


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
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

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
            raise StoreError(f"A saved {what} holds a flow that cannot be read ({exc.message}).") from exc
        except (TypeError, ValueError) as exc:
            raise StoreError(f"A saved {what} cannot be read ({exc}).") from exc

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

    def get_workflow(self, workflow_id: str) -> Workflow | None:
        """The flow, or ``None``. A flow of a newer format raises ``GraphError``."""
        with self._read() as connection:
            row = connection.execute(
                "SELECT record_json FROM workflows WHERE id = ?", (workflow_id,)
            ).fetchone()
        return None if row is None else self._decode(Workflow, row[0], "flow")

    def put_workflow(self, wf: Workflow, *, base_revision: int | None, by: str) -> Workflow:
        """Create (``base_revision=None``) or edit a flow; returns it as saved.

        Creating refuses an id that exists (``RevisionConflict``). Editing is
        a compare-and-swap: ``base_revision`` must equal the saved revision,
        else ``RevisionConflict`` with the current one. The edit moves the
        previous graph into ``versions`` (with the time and author of that
        revision), keeps the newest ``MAX_VERSIONS`` of them, and saves the
        flow at revision + 1. The store sets the times.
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
        graph = parse_graph(graph_json(wf.graph))
        now = float(self._clock())

        with self._write() as connection:
            row = connection.execute(
                "SELECT revision, format_version, record_json, updated_by "
                "FROM workflows WHERE id = ?",
                (wf.id,),
            ).fetchone()
            if base_revision is None:
                if row is not None:
                    raise RevisionConflict(int(row[0]))
                saved = replace(wf, graph=graph, revision=1, created_at=now, updated_at=now)
                connection.execute(
                    "INSERT INTO workflows(id, name, state, revision, format_version, "
                    "created_at, updated_at, updated_by, record_json) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    self._workflow_row(saved, by),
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
            connection.execute(
                "INSERT OR REPLACE INTO versions(workflow_id, revision, name, format_version, "
                "graph_json, at, by) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    previous.id,
                    previous.revision,
                    previous.name,
                    previous.graph.format_version,
                    self._dump(graph_json(previous.graph), "flow version"),
                    previous.updated_at,
                    previous_by,
                ),
            )
            connection.execute(
                "DELETE FROM versions WHERE workflow_id = ? AND revision NOT IN ("
                "SELECT revision FROM versions WHERE workflow_id = ? "
                "ORDER BY revision DESC LIMIT ?)",
                (wf.id, wf.id, MAX_VERSIONS),
            )
            saved = replace(
                wf,
                graph=graph,
                revision=current + 1,
                created_at=previous.created_at,
                updated_at=now,
            )
            connection.execute(
                "UPDATE workflows SET name = ?, state = ?, revision = ?, format_version = ?, "
                "created_at = ?, updated_at = ?, updated_by = ?, record_json = ? WHERE id = ?",
                (*self._workflow_row(saved, by)[1:], saved.id),
            )
            return saved

    def _workflow_row(self, wf: Workflow, by: str) -> tuple[Any, ...]:
        return (
            wf.id,
            wf.name,
            wf.state,
            wf.revision,
            wf.graph.format_version,
            wf.created_at,
            wf.updated_at,
            by,
            self._encode(wf, "flow"),
        )

    def list_versions(self, workflow_id: str) -> list[WorkflowVersion]:
        """The flow's earlier revisions, oldest first (at most ``MAX_VERSIONS``)."""
        with self._read() as connection:
            rows = connection.execute(
                "SELECT revision, name, graph_json, at, by FROM versions "
                "WHERE workflow_id = ? ORDER BY revision ASC",
                (workflow_id,),
            ).fetchall()
        versions: list[WorkflowVersion] = []
        for revision, name, graph_text, at, by in rows:
            try:
                graph = parse_graph(graph_text)
            except GraphError as exc:
                if exc.code == "FORMAT_NEWER":
                    raise
                raise StoreError(f"A saved flow version cannot be read ({exc.message}).") from exc
            versions.append(
                WorkflowVersion(
                    workflow_id=workflow_id,
                    revision=int(revision),
                    name=str(name),
                    graph=graph,
                    at=float(at),
                    by=str(by),
                )
            )
        return versions

    def delete_workflow(self, workflow_id: str) -> bool:
        """Delete the flow and its versions. Its runs are kept: each holds its own graph."""
        with self._write() as connection:
            cursor = connection.execute("DELETE FROM workflows WHERE id = ?", (workflow_id,))
            return cursor.rowcount > 0

    # ── runs ────────────────────────────────────────────────────────

    def create_run(self, run: Run, steps: list[Step]) -> None:
        """Save a new run and its first steps, then prune the flow's old runs."""
        self._need_id(run.id, "run id")
        steps = list(steps)
        self._check_owner(run, steps, ())
        with self._write() as connection:
            exists = connection.execute("SELECT 1 FROM runs WHERE id = ?", (run.id,)).fetchone()
            if exists is not None:
                raise StoreError(f'A run with the id "{run.id}" already exists.')
            connection.execute(
                "INSERT INTO runs(id, workflow_id, revision, mode, status, format_version, "
                "started_at, ended_at, record_json) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._run_row(run),
            )
            for step in steps:
                self._write_step(connection, step)
            self._prune(connection, run.workflow_id, KEEP_RUNS)

    def save_progress(self, run: Run, steps: Iterable[Step] = (), waits: Iterable[Wait] = ()) -> None:
        """Save the run, upsert steps by (run, node, attempt) and waits by id, in one transaction.

        A wait that is already answered in the store keeps its answer: an
        unanswered copy saved later never reopens it.
        """
        steps = list(steps)
        waits = list(waits)
        self._check_owner(run, steps, waits)
        with self._write() as connection:
            row = self._run_row(run)
            cursor = connection.execute(
                "UPDATE runs SET workflow_id = ?, revision = ?, mode = ?, status = ?, "
                "format_version = ?, started_at = ?, ended_at = ?, record_json = ? WHERE id = ?",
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
            row = connection.execute("SELECT record_json FROM runs WHERE id = ?", (run_id,)).fetchone()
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
        run = self._decode(Run, row[0], "run")
        steps = [self._decode(Step, item[0], "step") for item in step_rows]
        waits = [self._decode(Wait, item[0], "wait") for item in wait_rows]
        return run, steps, waits

    def list_runs(self, workflow_id: str, limit: int = 20) -> list[Run]:
        """The flow's runs, newest first. Runs of a newer format are left out."""
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("A list of runs needs a limit of 1 or more.")
        with self._read() as connection:
            rows = connection.execute(
                "SELECT record_json FROM runs WHERE workflow_id = ? AND format_version <= ? "
                "ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (workflow_id, FORMAT_VERSION, limit),
            ).fetchall()
        return [self._decode(Run, row[0], "run") for row in rows]

    def open_run_ids(self) -> list[str]:
        """Runs still running or waiting, oldest first; a newer format's are left out."""
        with self._read() as connection:
            rows = connection.execute(
                "SELECT id FROM runs WHERE status IN (?, ?) AND format_version <= ? "
                "ORDER BY started_at ASC, rowid ASC",
                (*OPEN_RUN_STATUSES, FORMAT_VERSION),
            ).fetchall()
        return [str(row[0]) for row in rows]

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
            return answered
