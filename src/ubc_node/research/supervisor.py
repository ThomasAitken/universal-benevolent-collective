"""Project-scoped authority and durable audit for mediated research tools."""

import asyncio
import json
import math
import os
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal
from heapq import merge
from pathlib import Path
from time import monotonic
from typing import Literal, Self, cast
from uuid import UUID, uuid4

from ubc_node.core.contracts import (
    ActionProposal,
    BudgetUsage,
    EventKind,
    JsonValue,
    ModelUsage,
    RunEvent,
    RunResult,
    RunState,
    TaskSpec,
)
from ubc_node.core.event_log import JsonlEventLog
from ubc_node.research.catalogue import (
    AdmissionDecision,
    Charter,
    CharterCatalogue,
    CharterRevision,
    DiscoveryNotes,
    DiscoveryRef,
)
from ubc_node.research.page_reader import PageHTTPError, PageReader, PageRetrieval, PageSnapshot
from ubc_node.research.public_web import (
    Redirect,
    SearchHit,
    SearchProvider,
    WebByteBudget,
    WebByteBudgetExhausted,
    WebReadError,
    public_https_url,
)

_AUTHORITY_POLL_SECONDS = 0.1
_MAX_CHECKPOINT_BYTES = 64 * 1024


class _BudgetExhausted(RuntimeError):
    pass


class _AuthorityRevoked(RuntimeError):
    pass


class ResearchProject:
    """Operator-owned directory shared by the project's local run processes."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory.resolve()
        self._stop_marker = self._directory / "stopped"
        self.catalogue = CharterCatalogue(self._directory)

    @property
    def stopped(self) -> bool:
        """Check the durable revocation marker, including other processes' writes."""
        return self._stop_marker.exists()

    def stop(self) -> None:
        """Revoke all active and future runs under this project directory."""
        self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._stop_marker.touch(mode=0o600, exist_ok=True)
        directory = os.open(self._directory, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def activity(self) -> tuple[RunEvent, ...]:
        """Read committed activity from every run, including retained snapshots."""
        journals = (
            JsonlEventLog(journal).read_all(allow_incomplete_tail=True)
            for journal in self._directory.glob("*.jsonl")
        )
        return tuple(
            merge(*journals, key=lambda event: (event.occurred_at, event.run_id, event.sequence))
        )

    def journal(self, run_id: str) -> JsonlEventLog:
        """Locate one run's journal within this project."""
        return JsonlEventLog(self._directory / f"{UUID(run_id).hex}.jsonl")

    def discovery_event(self, reference: DiscoveryRef) -> RunEvent:
        """Read the exact discovery entry that a charter cites."""
        events = self.journal(reference.run_id).read_all(allow_incomplete_tail=True)
        if 1 <= reference.sequence <= len(events):
            event = events[reference.sequence - 1]
            if event.kind is EventKind.RESEARCH_DISCOVERY and event.sequence == reference.sequence:
                return event
        raise ValueError("charter must cite a saved discovery entry from this project")

    def new_run(self) -> tuple[str, JsonlEventLog]:
        """Reserve a new private journal, with one writer per run."""
        self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_id = uuid4().hex
        journal = self.journal(run_id)
        journal.path.touch(mode=0o600, exist_ok=False)
        return run_id, journal


class ResearchRun:
    """Only the owning workflow can invoke these tools."""

    def __init__(
        self,
        project: ResearchProject,
        search: SearchProvider,
        page_reader: PageReader,
        task: TaskSpec,
        previous: tuple[RunEvent, ...],
        admission: CharterRevision | None,
    ) -> None:
        self.previous_events = previous
        self._task = task
        self._admission = admission
        self._project = project
        self._search = search
        self._page_reader = page_reader
        self._run_id, self._journal = self._project.new_run()
        self._owner: asyncio.Task[str] | None = None
        self._sequence = 0
        self._state = RunState.RUNNING
        self._started = monotonic()
        self._web = WebByteBudget(task.budget.max_web_bytes)
        self._exhausted: str | None = None
        self._usage = BudgetUsage()
        self._spend = Decimal(0)

    @property
    def charter(self) -> Charter | None:
        """Return the charter pinned to this run, if it is a research run."""
        return self._admission.charter if self._admission is not None else None

    async def _execute(
        self, workflow: Callable[[Self], Awaitable[str]], resume_from: str | None
    ) -> RunResult:
        budget = self._task.budget
        self._emit(
            EventKind.RUN_CREATED,
            {
                "objective": self._task.objective,
                "limits": {
                    "search_queries": budget.max_search_queries,
                    "page_reads": budget.max_page_reads,
                    "web_bytes": budget.max_web_bytes,
                    "model_calls": budget.max_model_calls,
                    "tokens": budget.max_tokens,
                    "estimated_cost_usd": budget.max_estimated_cost_usd,
                    "duration_seconds": budget.max_duration_seconds,
                },
                "resume_from": resume_from,
                "charter_id": self._admission.id if self._admission is not None else None,
            },
        )
        deadline = asyncio.timeout(budget.max_duration_seconds)
        try:
            async with deadline:
                self._check_authority()
                self._owner = asyncio.create_task(self._work(workflow))
                watcher = asyncio.create_task(self._watch_authority(self._owner))
                try:
                    output = await self._owner
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, self._owner, return_exceptions=True)
            self._check_authority()
            return self._finish(RunState.COMPLETED, output=output)
        except TimeoutError as error:
            if not deadline.expired():
                return self._finish(RunState.FAILED, error=type(error).__name__)
            return self._finish(RunState.PAUSED, error="duration budget exhausted")
        except _BudgetExhausted as error:
            return self._finish(RunState.PAUSED, error=str(error))
        except _AuthorityRevoked as error:
            return self._finish(RunState.CANCELLED, error=str(error))
        except asyncio.CancelledError:
            revoked = self._revocation()
            if revoked is not None:
                return self._finish(RunState.CANCELLED, error=revoked)
            self._finish(RunState.CANCELLED, error="run cancelled")
            raise
        except Exception as error:
            return self._finish(RunState.FAILED, error=type(error).__name__)
        finally:
            await self._page_reader.stop()

    async def _watch_authority(self, workflow: asyncio.Task[str]) -> None:
        while self._revocation() is None:  # noqa: ASYNC110 - authority is shared across processes
            await asyncio.sleep(_AUTHORITY_POLL_SECONDS)
        if not workflow.cancelling():
            workflow.cancel()

    async def _work(self, workflow: Callable[[Self], Awaitable[str]]) -> str:
        self._check_authority()
        output = await workflow(self)
        self._check_authority()
        return output

    def _revocation(self) -> str | None:
        if self._project.stopped:
            return "project stopped"
        if self._admission is not None:
            try:
                active = self._project.catalogue.active_id()
            except (OSError, sqlite3.Error, ValueError):
                return "charter approval unavailable"
            if active != self._admission.id:
                return "charter approval superseded"
        return None

    def _check_authority(self) -> None:
        revoked = self._revocation()
        if revoked is not None:
            raise _AuthorityRevoked(revoked)
        if monotonic() - self._started >= self._task.budget.max_duration_seconds:
            self._pause("duration")
        if self._exhausted is not None:
            raise _BudgetExhausted(self._exhausted)

    def _check_owner(self) -> None:
        if asyncio.current_task() is not self._owner:
            raise RuntimeError("research tools require the owning workflow")
        self._check_authority()

    def save_checkpoint(self, data: Mapping[str, JsonValue]) -> None:
        """Commit workflow progress that a fresh attempt can restore."""
        self._check_owner()
        self._save_record(EventKind.RESEARCH_CHECKPOINT, dict(data))

    def events(self) -> tuple[RunEvent, ...]:
        """Read the committed trail for this attempt and its paused predecessors."""
        self._check_owner()
        return self.previous_events + self._journal.read_all()

    def save_discovery(self, notes: DiscoveryNotes) -> DiscoveryRef:
        """Commit a discovery entry that can be cited after a pause or restart."""
        self._check_owner()
        self._save_record(EventKind.RESEARCH_DISCOVERY, cast(dict[str, JsonValue], asdict(notes)))
        return DiscoveryRef(self._run_id, self._sequence)

    def submit_charter(
        self,
        charter: Charter,
        discovery: DiscoveryRef,
        *,
        proposed_by: str,
        revises: str | None = None,
    ) -> str:
        """Submit a proposal for operator review without granting any authority."""
        self._check_owner()
        self._project.discovery_event(discovery)
        revision_id = self._project.catalogue.submit(
            charter, discovery, proposed_by=proposed_by, run_id=self._run_id, revises=revises
        )
        self._emit(
            EventKind.RESEARCH_CHARTER_PROPOSED,
            {
                "revision_id": revision_id,
                "proposed_by": proposed_by,
                "revises": revises,
                "discovery": asdict(discovery),
                "question": charter.question,
                "source_hosts": list(charter.source_hosts),
            },
        )
        return revision_id

    def _save_record(self, kind: EventKind, record: dict[str, JsonValue]) -> None:
        if len(json.dumps(record, allow_nan=False).encode("utf-8")) > _MAX_CHECKPOINT_BYTES:
            raise ValueError("research checkpoint exceeds the byte limit")
        self._emit(kind, {"data": record})

    def _pause(self, resource: str) -> None:
        self._exhausted = f"{resource} budget exhausted"
        raise _BudgetExhausted(self._exhausted)

    def _emit(self, kind: EventKind, payload: Mapping[str, JsonValue]) -> None:
        self._sequence += 1
        self._usage = replace(
            self._usage,
            web_bytes=self._web.used,
            duration_seconds=monotonic() - self._started,
            estimated_cost_usd=float(self._spend),
        )
        self._journal.append(
            RunEvent(
                self._sequence,
                self._run_id,
                self._task.task_id,
                kind,
                self._state,
                datetime.now(UTC),
                {**payload, "usage": cast(dict[str, JsonValue], asdict(self._usage))},
            )
        )

    def _finish(
        self, state: RunState, *, output: str | None = None, error: str | None = None
    ) -> RunResult:
        self._state = state
        self._emit(EventKind.RUN_FINISHED, {"output": output, "error": error})
        return RunResult(
            self._run_id,
            self._task.task_id,
            state,
            self._usage,
            self._sequence,
            output=output,
            error=error,
        )

    async def _tool[T](
        self,
        name: str,
        counter: Literal["search_queries", "page_reads", "model_calls"],
        limit: int,
        details: Mapping[str, JsonValue],
        invoke: Callable[[], Awaitable[T]],
        record: Callable[[T], Mapping[str, JsonValue]],
        *,
        cost: Decimal = Decimal(0),
    ) -> T:
        self._check_owner()
        used = getattr(self._usage, counter)
        if used >= limit:
            self._pause(name)
        if counter != "model_calls" and not self._web.remaining:
            self._pause("web byte")
        if counter == "model_calls" and self._usage.total_tokens >= self._task.budget.max_tokens:
            self._pause("token")
        reserved_cost = self._spend + cost
        if reserved_cost > Decimal(str(self._task.budget.max_estimated_cost_usd)):
            self._pause("cost")
        self._usage = replace(self._usage, **{counter: used + 1})
        self._spend = reserved_cost
        self._emit(EventKind.RESEARCH_TOOL_STARTED, {"tool": name, **details})
        try:
            self._check_authority()
            result = await invoke()
            data = record(result)
        except asyncio.CancelledError:
            self._emit(EventKind.RESEARCH_TOOL_FINISHED, {"tool": name, "outcome": "cancelled"})
            raise
        except Exception as error:
            # Provider exceptions can include secrets. Web HTTP metadata is structured.
            failure: dict[str, JsonValue] = {"error": type(error).__name__}
            if isinstance(error, PageHTTPError):
                failure["retrieval"] = _retrieval_record(error.retrieval)
                failure["challenge_required"] = error.challenge_required
            self._emit(
                EventKind.RESEARCH_TOOL_FINISHED, {"tool": name, "outcome": "error", **failure}
            )
            if isinstance(error, WebByteBudgetExhausted):
                self._pause("web byte")
            raise
        self._emit(EventKind.RESEARCH_TOOL_FINISHED, {"tool": name, "outcome": "ok", **data})
        self._check_authority()
        return result

    async def search(self, query: str, *, count: int = 10) -> tuple[SearchHit, ...]:
        """Search the configured provider and retain its bounded hits as evidence."""
        return await self._tool(
            "search-query",
            "search_queries",
            self._task.budget.max_search_queries,
            {"query": query[:600], "count": count},
            lambda: self._search.search(query, count=count, byte_budget=self._web),
            lambda hits: {"hits": [asdict(hit) for hit in hits], "untrusted": True},
        )

    async def read_page(self, url: str, *, link_query: str = "") -> PageSnapshot:
        """Read one page through the mediator and retain the sanitized snapshot."""

        def check_source(target: str) -> None:
            charter = self.charter
            if charter is not None and public_https_url(target).host not in charter.source_hosts:
                raise WebReadError("page host is outside the approved charter")

        def redirect(hop: Redirect) -> None:
            self._check_authority()
            self._emit(EventKind.RESEARCH_REDIRECT, asdict(hop))
            check_source(hop.target_url)

        async def read() -> PageSnapshot:
            check_source(url)
            return await self._page_reader.read(
                url, link_query=link_query, byte_budget=self._web, on_redirect=redirect
            )

        return await self._tool(
            "page-read",
            "page_reads",
            self._task.budget.max_page_reads,
            {"url": url[:600], "link_query": link_query[:600]},
            read,
            lambda page: {
                "snapshot": {
                    **asdict(page),
                    "retrieval": _retrieval_record(page.retrieval),
                    "links": [asdict(link) for link in page.links],
                },
            },
        )

    async def propose(
        self, invoke: Callable[[], Awaitable[ActionProposal]], *, max_cost_usd: float
    ) -> ActionProposal:
        """Run one model call with a cost ceiling derived by the trusted adapter."""
        return await self.model_call(
            invoke,
            max_cost_usd=max_cost_usd,
            usage_of=lambda proposal: proposal.usage,
            label_of=lambda proposal: proposal.kind.value,
        )

    async def model_call[T](
        self,
        invoke: Callable[[], Awaitable[T]],
        *,
        max_cost_usd: float,
        usage_of: Callable[[T], ModelUsage | None],
        label_of: Callable[[T], str],
    ) -> T:
        """Account for a model response before the workflow can act on it."""
        if not math.isfinite(max_cost_usd) or max_cost_usd < 0:
            raise ValueError("model cost ceiling must be finite and non-negative")
        old_cost = self._spend
        ceiling = Decimal(str(max_cost_usd))

        def record(response: T) -> Mapping[str, JsonValue]:
            usage = usage_of(response)
            if usage is not None:
                self._usage = replace(
                    self._usage,
                    input_tokens=self._usage.input_tokens + usage.input_tokens,
                    output_tokens=self._usage.output_tokens + usage.output_tokens,
                    total_tokens=self._usage.total_tokens + usage.total_tokens,
                )
                actual_cost = Decimal(str(usage.estimated_cost_usd))
                self._spend = old_cost + actual_cost
                if actual_cost > ceiling:
                    self._exhausted = "cost budget exhausted"
                elif self._usage.total_tokens > self._task.budget.max_tokens:
                    self._exhausted = "token budget exhausted"
            return {"proposal_kind": label_of(response)}

        return await self._tool(
            "model-call",
            "model_calls",
            self._task.budget.max_model_calls,
            {"reserved_cost_usd": max_cost_usd},
            invoke,
            record,
            cost=ceiling,
        )


class ResearchSupervisor:
    """Run trusted workflows with per-run budgets and project-level revocation."""

    def __init__(
        self,
        project: ResearchProject,
        search: SearchProvider,
        page_reader_factory: Callable[[], PageReader],
    ) -> None:
        self._project = project
        self._search = search
        self._page_reader_factory = page_reader_factory

    async def run(
        self,
        task: TaskSpec,
        workflow: Callable[[ResearchRun], Awaitable[str]],
        *,
        resume_from: str | None = None,
    ) -> RunResult:
        """Run a discovery workflow with a budget set by the trusted caller."""
        return await self._run(task, workflow, resume_from, None)

    async def run_research(
        self,
        charter_id: str,
        task_id: str,
        workflow: Callable[[ResearchRun], Awaitable[str]],
        *,
        resume_from: str | None = None,
    ) -> RunResult:
        """Start a task under the current approval, using its exact run budget."""
        admission = next(
            (
                revision
                for revision in reversed(self._project.catalogue.history())
                if revision.decision is AdmissionDecision.APPROVE
            ),
            None,
        )
        if admission is None or admission.id != charter_id:
            raise ValueError("research requires the current operator-approved charter")
        task = TaskSpec(task_id, admission.charter.question, admission.charter.budget)
        return await self._run(task, workflow, resume_from, admission)

    async def _run(
        self,
        task: TaskSpec,
        workflow: Callable[[ResearchRun], Awaitable[str]],
        resume_from: str | None,
        admission: CharterRevision | None,
    ) -> RunResult:
        attempts: list[tuple[RunEvent, ...]] = []
        visited: set[str] = set()
        ancestor = resume_from
        while ancestor is not None:
            run_id = UUID(ancestor).hex
            previous = self._project.journal(run_id).read_all()
            if (
                run_id in visited
                or not previous
                or previous[-1].kind is not EventKind.RUN_FINISHED
                or previous[-1].state is not RunState.PAUSED
                or previous[-1].task_id != task.task_id
                or previous[0].payload.get("charter_id")
                != (admission.id if admission is not None else None)
            ):
                raise ValueError("resume requires a paused run for the same task")
            visited.add(run_id)
            attempts.append(previous)
            parent = previous[0].payload.get("resume_from")
            ancestor = parent if isinstance(parent, str) else None

        run = ResearchRun(
            self._project,
            self._search,
            self._page_reader_factory(),
            task,
            tuple(event for attempt in reversed(attempts) for event in attempt),
            admission,
        )
        return await run._execute(workflow, resume_from)  # pyright: ignore[reportPrivateUsage]


def _retrieval_record(retrieval: PageRetrieval) -> dict[str, JsonValue]:
    record = asdict(retrieval)
    record["retrieved_at"] = retrieval.retrieved_at.isoformat()
    record["redirects"] = [asdict(hop) for hop in retrieval.redirects]
    return cast(dict[str, JsonValue], record)
