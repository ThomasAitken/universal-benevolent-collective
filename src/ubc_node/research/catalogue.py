"""Durable charter revisions and operator decisions for one mediated project."""

import json
import os
import sqlite3
import stat
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import cast
from uuid import uuid4

from ubc_node.core.contracts import JsonValue, RunBudget
from ubc_node.research.public_web import WebReadError, public_https_url

_SCHEMA = """
CREATE TABLE IF NOT EXISTS charters (
    sequence INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    proposal TEXT NOT NULL,
    decision TEXT,
    operator TEXT,
    reason TEXT,
    decided_at TEXT
) STRICT
"""


def _text(value: str) -> None:
    if not value.strip() or len(value) > 5000:
        raise ValueError("expected explanatory text of up to 5000 characters")


def _items(values: tuple[str, ...], *, minimum: int = 1) -> None:
    if not minimum <= len(values) <= 24:
        raise ValueError("research lists must contain at most 24 entries")
    for value in values:
        _text(value)


@dataclass(frozen=True, slots=True)
class CandidateSource:
    """An observed lead whose feasibility and usage rights may still be unresolved."""

    url: str
    feasibility: str
    rights: str

    def __post_init__(self) -> None:
        public_https_url(self.url)
        _text(self.feasibility)
        _text(self.rights)


@dataclass(frozen=True, slots=True)
class DiscoveryNotes:
    """A shortlist and evidence assessment recorded during bounded discovery."""

    questions: tuple[str, ...]
    candidates: tuple[CandidateSource, ...]
    feasibility: str

    def __post_init__(self) -> None:
        _items(self.questions, minimum=0)
        if len(self.candidates) > 24:
            raise ValueError("discovery may record at most 24 candidate sources per entry")
        _text(self.feasibility)


@dataclass(frozen=True, slots=True)
class DiscoveryRef:
    run_id: str
    sequence: int


@dataclass(frozen=True, slots=True)
class Charter:
    """The proposed first project and its scope within an open-ended programme."""

    programme_objective: str
    question: str
    motivation: str
    source_criteria: str
    source_hosts: tuple[str, ...]
    methods: tuple[str, ...]
    alternatives: tuple[str, ...]
    completion_criteria: tuple[str, ...]
    risks: tuple[str, ...]
    budget: RunBudget

    def __post_init__(self) -> None:
        for value in (
            self.programme_objective,
            self.question,
            self.motivation,
            self.source_criteria,
        ):
            _text(value)
        _items(self.source_hosts, minimum=0)
        for index, host in enumerate(self.source_hosts):
            try:
                canonical_host = public_https_url(f"https://{host}").host
            except WebReadError:
                canonical_host = None
            if canonical_host != host:
                raise ValueError(
                    f"source_hosts[{index}] must be an exact canonical HTTPS host name "
                    "such as www.example.org, without a scheme, port, path, or wildcard"
                )
        for values in (self.methods, self.alternatives, self.completion_criteria, self.risks):
            _items(values)


class AdmissionDecision(StrEnum):
    APPROVE = "approve"
    RETURN_FOR_REVISION = "return_for_revision"
    DECLINE = "decline"


@dataclass(frozen=True, slots=True)
class CharterRevision:
    id: str
    charter: Charter
    discovery: DiscoveryRef
    proposed_by: str
    run_id: str
    proposed_at: str
    revises: str | None
    decision: AdmissionDecision | None = None
    operator: str | None = None
    reason: str | None = None
    decided_at: str | None = None

    def to_record(self) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], asdict(self))


def _revision(
    row: tuple[str, str, str | None, str | None, str | None, str | None],
) -> CharterRevision:
    revision_id, proposal, decision, operator, reason, decided_at = row
    data = json.loads(proposal)
    charter = data.pop("charter")
    discovery = DiscoveryRef(**data.pop("discovery"))
    budget = RunBudget(**charter.pop("budget"))
    for key in ("source_hosts", "methods", "alternatives", "completion_criteria", "risks"):
        charter[key] = tuple(charter[key])
    return CharterRevision(
        id=revision_id,
        charter=Charter(**charter, budget=budget),
        discovery=discovery,
        decision=AdmissionDecision(decision) if decision is not None else None,
        operator=operator,
        reason=reason,
        decided_at=decided_at,
        **data,
    )


def _has_table(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'charters'"
        ).fetchone()
        is not None
    )


class CharterCatalogue:
    """Store proposal history in the operator-owned project directory."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._path = directory / "charters.sqlite3"

    @contextmanager
    def _connect(self, *, write: bool = False) -> Generator[sqlite3.Connection]:
        if write:
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self._directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ValueError("charter catalogue requires a private operator-owned directory")
        with closing(sqlite3.connect(self._path)) as db, db:
            if write:
                db.execute("PRAGMA synchronous = FULL")
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)
            yield db

    def submit(
        self,
        charter: Charter,
        discovery: DiscoveryRef,
        *,
        proposed_by: str,
        run_id: str,
        revises: str | None,
    ) -> str:
        """Append the next revision, pinning the proposal reviewed most recently."""
        _text(proposed_by)
        proposal = {
            "charter": asdict(charter),
            "discovery": asdict(discovery),
            "proposed_by": proposed_by,
            "run_id": run_id,
            "proposed_at": datetime.now(UTC).isoformat(),
            "revises": revises,
        }
        revision_id = uuid4().hex
        with self._connect(write=True) as db:
            latest = db.execute(
                "SELECT id, decision FROM charters ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            if latest is not None and latest[1] is None:
                raise ValueError("a charter is already awaiting operator decision")
            if revises != (latest[0] if latest is not None else None):
                raise ValueError("proposal must revise the latest decided charter")
            db.execute(
                "INSERT INTO charters (id, proposal) VALUES (?, ?)",
                (revision_id, json.dumps(proposal, allow_nan=False)),
            )
        return revision_id

    def decide(
        self, revision_id: str, decision: AdmissionDecision, *, operator: str, reason: str
    ) -> None:
        """Record exactly one decision against the exact proposed revision."""
        if (self._directory / "stopped").exists():
            raise ValueError("research project is stopped")
        _text(operator)
        _text(reason)
        if not self._path.exists():
            raise ValueError("decision requires a pending charter revision")
        with self._connect(write=True) as db:
            updated = db.execute(
                "UPDATE charters SET decision = ?, operator = ?, reason = ?, decided_at = ? "
                "WHERE id = ? AND decision IS NULL",
                (decision.value, operator, reason, datetime.now(UTC).isoformat(), revision_id),
            )
            if updated.rowcount != 1:
                raise ValueError("decision requires a pending charter revision")

    def history(self) -> tuple[CharterRevision, ...]:
        """Read the proposals and decisions in revision order."""
        if not self._path.exists():
            return ()
        with self._connect() as db:
            if not _has_table(db):
                return ()  # First proposal transaction has yet to commit.
            return tuple(
                _revision(row)
                for row in db.execute(
                    "SELECT id, proposal, decision, operator, reason, decided_at "
                    "FROM charters ORDER BY sequence"
                )
            )

    def active_id(self) -> str | None:
        """Read the current approval, including decisions made by other processes."""
        if not self._path.exists():
            return None
        with self._connect() as db:
            if not _has_table(db):
                return None
            row = db.execute(
                "SELECT id FROM charters WHERE decision = 'approve' ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            return None if row is None else cast(str, row[0])
