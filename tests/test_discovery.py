"""Exercise the pre-charter model loop with scripted structured responses."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from jsonschema import Draft202012Validator, validate

from tests.test_public_web import OK, URL, NetworkFixture, Wire
from ubc_node.browser.isolation.isolated_browser import PodmanBrowserRuntime
from ubc_node.browser.isolation.snapshot import SnapshotContent, SnapshotLink
from ubc_node.core.contracts import EventKind, JsonValue, RunBudget, RunState
from ubc_node.providers.agent_backend import ModelPricing, ModelResponse, ProposalRequest
from ubc_node.research.catalogue import AdmissionDecision
from ubc_node.research.discovery import ExistingWork, run_discovery
from ubc_node.research.page_reader import PageReader
from ubc_node.research.public_web import FixtureSearch, PublicWebFetcher, SearchHit
from ubc_node.research.supervisor import ResearchProject, ResearchSupervisor

_QUESTION = "How often do negative prices occur?"
_FOLLOWUP = "Where do negative prices occur most often, and when?"
_NOTES: dict[str, JsonValue] = {
    "questions": [_QUESTION],
    "candidates": [{"url": URL, "feasibility": "Open directory", "rights": "Check terms"}],
    "feasibility": "The summary identifies a source with historical observations.",
}
_CHARTER: dict[str, JsonValue] = {
    "programme_objective": "Explain changes in the power market.",
    "question_number": 1,
    "motivation": "Characterize the frequency before investigating causes.",
    "source_criteria": "Public reports with a documented sampling interval",
    "source_hosts": ["example.com"],
    "methods": ["Count negative observations by month."],
    "alternatives": ["Use published monthly summaries."],
    "completion_criteria": ["Publish counts with a denominator for each month."],
    "risks": ["Changes in reporting intervals"],
    "budget": {
        "max_search_queries": 4,
        "max_page_reads": 6,
        "max_web_bytes": 100000,
        "max_model_calls": 6,
        "max_tokens": 50000,
        "max_estimated_cost_usd": 0.50,
        "max_duration_seconds": 100,
    },
}
_SEARCH: dict[str, JsonValue] = {"search": "prices"}
_READ: dict[str, JsonValue] = {"read_page": {"url": URL, "link_query": "csv"}}


class ScriptedProvider:
    pricing = ModelPricing(1, 2)

    def __init__(self, actions: Sequence[dict[str, JsonValue] | str]) -> None:
        self._responses = iter(actions)
        self.requests: list[dict[str, JsonValue]] = []

    async def generate_proposal(self, request: ProposalRequest) -> ModelResponse:
        assert "untrusted evidence" in request.system_instruction
        self.requests.append(cast(dict[str, JsonValue], json.loads(request.user_prompt)))
        item = next(self._responses)
        if isinstance(item, str):
            return ModelResponse(item, 10, 3)
        body = {"action": item}
        validate(body, request.json_schema, cls=Draft202012Validator)
        return ModelResponse(json.dumps(body), 10, 3)


@pytest.fixture
def setup(tmp_path: Path) -> tuple[ResearchProject, ResearchSupervisor]:
    project = ResearchProject(tmp_path / "project")
    browser = Mock(
        render_snapshot=AsyncMock(
            return_value=SnapshotContent(
                "Prices",
                "Market evidence",
                (SnapshotLink("CSV", "/prices.csv"),),
                False,
                False,
            )
        ),
        revoke=AsyncMock(),
    )
    supervisor = ResearchSupervisor(
        project,
        FixtureSearch({"prices": (SearchHit(URL, "Prices", "Monthly prices"),)}),
        lambda: PageReader(
            PublicWebFetcher(),
            cast(PodmanBrowserRuntime, Mock(launch_snapshot=AsyncMock(return_value=browser))),
        ),
    )
    return project, supervisor


@pytest.mark.parametrize("seed", ["Study Australia's NEM", ""])
async def test_discovery_uses_public_tools_and_submits_for_admission(
    seed: str, setup: tuple[ResearchProject, ResearchSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, supervisor = setup
    network = NetworkFixture(monkeypatch)
    network.outcomes = [Wire(OK)]
    records = (
        ExistingWork("programme", URL, "Power market programme", "Tracks market outcomes."),
        ExistingWork("thesis", URL, "A thesis about prices", "Investigates negative prices."),
    ) * 3
    model = ScriptedProvider(
        [
            {"inspect_existing": 0},
            {"inspect_existing": 4},
            _SEARCH,
            _READ,
            {"save_notes": _NOTES},
            {"submit_charter": _CHARTER},
        ]
    )

    result = await run_discovery(
        supervisor,
        model,
        task_id="discovery",
        agent_id="researcher",
        seed=seed,
        existing_work=records,
        max_input_tokens=50_000,
        max_output_tokens=4096,
    )

    assert result.state is RunState.COMPLETED
    assert result.usage.model_calls == 6
    assert result.usage.total_tokens == 78
    assert result.usage.estimated_cost_usd == pytest.approx(0.000096)
    assert result.usage.search_queries == result.usage.page_reads == 1
    assert result.usage.web_bytes > 0
    assert len(network.connections) == 1
    assert model.requests[0]["seed"] == seed
    assert '"next_offset": 4' in json.dumps(model.requests[1])
    assert "A thesis about prices" in json.dumps(model.requests[2])
    assert "Market evidence" in json.dumps(model.requests[4])
    assert "untrusted_evidence" in json.dumps(model.requests[4])
    assert "Check terms" in json.dumps(model.requests[-1]["latest_notes"])
    assert project.catalogue.active_id() is None
    (revision,) = project.catalogue.history()
    assert revision.id == result.output
    assert revision.proposed_by == "researcher"
    assert revision.charter.question == _QUESTION
    assert revision.charter.budget.max_page_reads == 6
    assert project.discovery_event(revision.discovery).payload["data"] == _NOTES
    project.catalogue.decide(
        revision.id,
        AdmissionDecision.RETURN_FOR_REVISION,
        operator="operator",
        reason="Explain bias",
    )
    revised_notes: dict[str, JsonValue] = {**_NOTES, "questions": [_QUESTION, _FOLLOWUP]}
    revised = ScriptedProvider(
        [
            _SEARCH,
            {"save_notes": _NOTES},
            {"save_notes": revised_notes},
            {"submit_charter": {**_CHARTER, "question_number": 2}},
        ]
    )
    replacement = await run_discovery(
        supervisor,
        revised,
        task_id="revision",
        agent_id="researcher",
        seed=seed,
        max_input_tokens=50_000,
        max_output_tokens=4096,
        revises=project.catalogue.history()[-1],
    )
    assert replacement.state is RunState.COMPLETED
    assert "Explain bias" in json.dumps(revised.requests[0]["revision_feedback"])
    latest_notes = revised.requests[-1]["latest_notes"]
    assert isinstance(latest_notes, dict)
    assert latest_notes["question_options"] == [
        {"question_number": 1, "question": _QUESTION},
        {"question_number": 2, "question": _FOLLOWUP},
    ]
    revised_revision = project.catalogue.history()[-1]
    assert revised_revision.revises == revision.id
    assert revised_revision.charter.question == _FOLLOWUP
    assert project.discovery_event(revised_revision.discovery).payload["data"] == revised_notes


async def test_notes_and_evidence_survive_multiple_budget_pauses(
    setup: tuple[ResearchProject, ResearchSupervisor],
) -> None:
    project, supervisor = setup
    first = await run_discovery(
        supervisor,
        ScriptedProvider([_SEARCH, {"save_notes": _NOTES}, _SEARCH]),
        task_id="discovery",
        agent_id="first",
        max_input_tokens=50_000,
        max_output_tokens=4096,
        budget=RunBudget(max_search_queries=1),
    )
    assert first.state is RunState.PAUSED
    assert first.error == "search-query budget exhausted"
    assert project.catalogue.history() == ()
    second = await run_discovery(
        supervisor,
        ScriptedProvider([_SEARCH]),
        task_id="discovery",
        agent_id="second",
        max_input_tokens=50_000,
        max_output_tokens=4096,
        budget=RunBudget(max_model_calls=1),
        resume_from=first.run_id,
    )
    assert second.error == "model-call budget exhausted"
    model = ScriptedProvider([{"submit_charter": _CHARTER}])
    third = await run_discovery(
        supervisor,
        model,
        task_id="discovery",
        agent_id="third",
        max_input_tokens=50_000,
        max_output_tokens=4096,
        resume_from=second.run_id,
    )
    assert third.state is RunState.COMPLETED
    assert first.run_id in json.dumps(model.requests[0]["latest_notes"])
    (revision,) = project.catalogue.history()
    assert revision.discovery.run_id == first.run_id
    assert revision.charter.question == _QUESTION


async def test_rejects_unsupported_actions_and_surfaces_unresolved_work(
    setup: tuple[ResearchProject, ResearchSupervisor],
) -> None:
    project, supervisor = setup
    model = ScriptedProvider(
        [
            '{"action":{"approve":"charter"}}',
            {"submit_charter": _CHARTER},
            {"inspect_existing": -1},
            {"save_notes": _NOTES},
            {"submit_charter": {**_CHARTER, "question_number": 0}},
            {"submit_charter": {**_CHARTER, "question_number": 2}},
            {"submit_charter": _CHARTER},
            {"read_page": {"url": "https://127.0.0.1/", "link_query": ""}},
            {"unresolved": " "},
            {"unresolved": "No accessible source"},
        ]
    )
    result = await run_discovery(
        supervisor,
        model,
        task_id="discovery",
        agent_id="researcher",
        existing_work=(ExistingWork("programme", URL, "Market reports", ""),),
        max_input_tokens=50_000,
        max_output_tokens=4096,
    )
    assert result.state is RunState.COMPLETED and result.output == "No accessible source"
    assert result.usage.model_calls == 10 and result.usage.page_reads == 1
    assert project.catalogue.history() == ()
    events = project.journal(result.run_id).read_all()
    assert events[-2].payload["data"] == {"unresolved": "No accessible source"}
    assert sum(event.kind is EventKind.RESEARCH_CHECKPOINT for event in events) == 9
    assert (
        sum(
            "Select a question_number from the latest notes." in str(event.payload.get("data"))
            for event in events
        )
        == 2
    )


async def test_empty_inventory_and_invalid_host_allow_charter_recovery(
    setup: tuple[ResearchProject, ResearchSupervisor],
) -> None:
    project, supervisor = setup
    model = ScriptedProvider(
        [
            '{"action":{"inspect_existing":0}}',
            _SEARCH,
            {"save_notes": _NOTES},
            {"submit_charter": {**_CHARTER, "source_hosts": ["https://example.com/prices"]}},
            {"submit_charter": _CHARTER},
        ]
    )
    result = await run_discovery(
        supervisor,
        model,
        task_id="discovery",
        agent_id="researcher",
        max_input_tokens=50_000,
        max_output_tokens=4096,
    )
    assert result.state is RunState.COMPLETED
    assert model.requests[0]["existing_work_count"] == 0
    assert "Invalid action" in json.dumps(model.requests[1]["observations"])
    assert "source_hosts[0]" in json.dumps(model.requests[-1]["observations"])
    (revision,) = project.catalogue.history()
    assert revision.charter.source_hosts == ("example.com",)


async def test_checks_inventory_and_model_limits_before_calling(
    setup: tuple[ResearchProject, ResearchSupervisor],
) -> None:
    project, supervisor = setup
    model = ScriptedProvider([])
    with pytest.raises(ValueError, match="short URL"):
        ExistingWork("thesis", URL, "", "")
    with pytest.raises(ValueError, match="agent ID"):
        await run_discovery(
            supervisor,
            model,
            task_id="discovery",
            agent_id="",
            max_input_tokens=1,
            max_output_tokens=1,
        )
    with pytest.raises(ValueError, match="ceilings"):
        await run_discovery(
            supervisor,
            model,
            task_id="discovery",
            agent_id="agent",
            max_input_tokens=1,
            max_output_tokens=0,
        )
    with pytest.raises(ValueError, match="24 records"):
        await run_discovery(
            supervisor,
            model,
            task_id="discovery",
            agent_id="agent",
            max_input_tokens=1,
            max_output_tokens=1,
            existing_work=(ExistingWork("thesis", URL, "A thesis", ""),) * 25,
        )
    assert project.activity() == ()
    paused = await run_discovery(
        supervisor,
        model,
        task_id="discovery",
        agent_id="agent",
        max_input_tokens=50_000,
        max_output_tokens=4096,
        budget=RunBudget(max_estimated_cost_usd=0.01),
    )
    assert paused.error == "cost budget exhausted"
    assert not model.requests
