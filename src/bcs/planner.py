"""BRAIN task planning: turn an objective into a validated dependency graph.

The model proposes a plan, but deterministic validation owns accepted roles,
IDs, dependency integrity, graph ordering, and task creation boundaries.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from .providers import ProviderError, ProviderRegistry


_ALLOWED_ROLES = frozenset({
    "architect", "requirements-analyst", "frontend-developer",
    "backend-developer", "integration-engineer", "qa-engineer",
    "documentation-agent", "builder", "research-helper",
})


@dataclass(frozen=True)
class PlanStep:
    step_id: str
    role: str
    objective: str
    acceptance_criteria: tuple[str, ...]
    depends_on: tuple[str, ...]


@dataclass(frozen=True)
class TaskPlan:
    objective: str
    acceptance_criteria: tuple[str, ...]
    steps: tuple[PlanStep, ...]
    execution_order: tuple[str, ...]


class PlanningError(ValueError):
    """Raised when a model-generated plan is invalid or unsafe."""


class TaskPlanner:
    def __init__(
        self,
        *,
        providers: ProviderRegistry,
        provider_id: str | None = None,
        max_steps: int = 30,
        max_criteria_per_step: int = 20,
        max_tokens: int = 2048,
    ) -> None:
        if not 1 <= max_steps <= 100:
            raise ValueError("max_steps must be between 1 and 100.")
        if not 1 <= max_criteria_per_step <= 50:
            raise ValueError("max_criteria_per_step must be between 1 and 50.")
        if not 1 <= max_tokens <= 32768:
            raise ValueError("max_tokens must be between 1 and 32768.")
        self.providers = providers
        self.provider_id = provider_id
        self.max_steps = max_steps
        self.max_criteria_per_step = max_criteria_per_step
        self.max_tokens = max_tokens

    @staticmethod
    def _topological_order(steps: tuple[PlanStep, ...]) -> tuple[str, ...]:
        by_id = {step.step_id: step for step in steps}
        indegree = {step.step_id: len(step.depends_on) for step in steps}
        followers = {step.step_id: [] for step in steps}
        for step in steps:
            for dependency in step.depends_on:
                if dependency not in by_id:
                    raise PlanningError(f"Step {step.step_id} depends on an unknown step.")
                followers[dependency].append(step.step_id)
        ready = sorted(step_id for step_id, count in indegree.items() if count == 0)
        order = []
        while ready:
            current = ready.pop(0)
            order.append(current)
            for follower in sorted(followers[current]):
                indegree[follower] -= 1
                if indegree[follower] == 0:
                    ready.append(follower)
                    ready.sort()
        if len(order) != len(steps):
            raise PlanningError("The proposed task plan contains a dependency cycle.")
        return tuple(order)

    def _validate(self, raw: str, objective: str, criteria: tuple[str, ...]) -> TaskPlan:
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise PlanningError("Planner response was not valid JSON.") from exc
        if not isinstance(data, dict) or "steps" not in data:
            raise PlanningError("Planner response is missing the required steps array.")
        if set(data) != {"steps"}:
            raise PlanningError("Planner response contains unsupported top-level fields.")
        items = data["steps"]
        if not isinstance(items, list) or not 1 <= len(items) <= self.max_steps:
            raise PlanningError("Plan must contain between 1 and the configured maximum number of steps.")
        # Models often return otherwise-valid IDs containing spaces, underscores,
        # uppercase letters, or punctuation. Canonicalize identifiers deterministically
        # and remap dependency references; keep duplicate source IDs a hard error.
        source_ids = []
        for item in items:
            if not isinstance(item, dict) or "step_id" not in item:
                raise PlanningError("A plan step does not match the required schema.")
            source_id = item["step_id"]
            if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 120:
                raise PlanningError("Plan step IDs must be non-empty bounded strings.")
            source_ids.append(source_id.strip())
        if len(set(source_ids)) != len(source_ids):
            raise PlanningError("Plan step IDs must be unique.")
        id_map = {}
        used_ids = set()
        for source_id in source_ids:
            canonical = re.sub(r"[^a-z0-9-]+", "-", source_id.casefold()).strip("-")
            canonical = re.sub(r"-{2,}", "-", canonical) or "step"
            if not canonical[0].isalpha():
                canonical = "step-" + canonical
            base = canonical[:40].rstrip("-") or "step"
            canonical = base
            suffix = 2
            while canonical in used_ids:
                ending = f"-{suffix}"
                canonical = base[:40 - len(ending)].rstrip("-") + ending
                suffix += 1
            used_ids.add(canonical)
            id_map[source_id] = canonical

        steps = []
        seen = set()
        for item in items:
            if set(item) != {
                "step_id", "role", "objective", "acceptance_criteria", "depends_on"
            }:
                raise PlanningError("A plan step does not match the required schema.")
            step_id = id_map[item["step_id"].strip()]
            role, sub_objective = item["role"], item["objective"]
            if step_id in seen:
                raise PlanningError("Plan step IDs must be unique after normalization.")
            if not isinstance(role, str) or role not in _ALLOWED_ROLES:
                raise PlanningError("Plan contains an unsupported specialist role.")
            if not isinstance(sub_objective, str) or not sub_objective.strip() or len(sub_objective) > 4000:
                raise PlanningError("Each plan step needs a bounded, specific objective.")
            if sub_objective.strip().casefold() in {"specific work", "todo", "tbd", "implement the feature"}:
                raise PlanningError("Planner copied a schema placeholder instead of planning the user's objective.")
            raw_criteria = item["acceptance_criteria"]
            if (
                not isinstance(raw_criteria, list)
                or not 1 <= len(raw_criteria) <= self.max_criteria_per_step
                or any(not isinstance(value, str) or not value.strip() or len(value) > 1000 for value in raw_criteria)
            ):
                raise PlanningError("Each plan step needs explicit acceptance criteria.")
            if any(value.strip().casefold().rstrip(".:; ") in {"observable result", "success criteria", "it works", "done"} for value in raw_criteria):
                raise PlanningError("Planner copied placeholder acceptance criteria instead of defining observable outcomes.")
            dependencies = item["depends_on"]
            if (
                not isinstance(dependencies, list)
                or any(not isinstance(value, str) or not value.strip() for value in dependencies)
            ):
                raise PlanningError("Plan dependencies must be unique, valid, and non-self-referential.")
            dependencies = [
                id_map.get(value.strip(), value.strip()) for value in dependencies
            ]
            if len(set(dependencies)) != len(dependencies) or step_id in dependencies:
                raise PlanningError("Plan dependencies must be unique, valid, and non-self-referential.")
            seen.add(step_id)
            steps.append(PlanStep(
                step_id=step_id,
                role=role,
                objective=sub_objective.strip(),
                acceptance_criteria=tuple(value.strip() for value in raw_criteria),
                depends_on=tuple(dependencies),
            ))
        # Every build receives a QA task, even if the model forgets to propose one.
        qa_indexes = [
            index for index, item in enumerate(steps)
            if item.role == "qa-engineer"
        ]
        if not qa_indexes:
            if len(steps) >= self.max_steps:
                raise PlanningError("Plan has no room for the required QA step.")
            qa_step_id = "qa-review"
            suffix = 2
            while qa_step_id in seen:
                qa_step_id = f"qa-review-{suffix}"
                suffix += 1
            qa_criteria = criteria or (
                "Review every completed deliverable, identify unverified claims, and report blockers.",
            )
            if len(qa_criteria) > self.max_criteria_per_step:
                raise PlanningError("Original acceptance criteria exceed the QA step limit.")
            steps.append(PlanStep(
                step_id=qa_step_id,
                role="qa-engineer",
                objective="Verify the completed work against the user's acceptance criteria and report evidence, failures, and blockers.",
                acceptance_criteria=tuple(qa_criteria),
                depends_on=tuple(item.step_id for item in steps),
            ))
            qa_indexes = [len(steps) - 1]

        plan_steps = tuple(steps)
        # Preserve every original user criterion even when the model paraphrases it.
        planned_text = " ".join(
            [*(step.objective for step in plan_steps),
             *(criterion for step in plan_steps for criterion in step.acceptance_criteria)]
        ).casefold()
        missing = [criterion for criterion in criteria if criterion.casefold() not in planned_text]
        if missing:
            qa_index = qa_indexes[-1]
            qa_step = steps[qa_index]
            merged_criteria = tuple(dict.fromkeys((*qa_step.acceptance_criteria, *missing)))
            if len(merged_criteria) > self.max_criteria_per_step:
                raise PlanningError(
                    "The QA step cannot hold all original acceptance criteria."
                )
            steps[qa_index] = PlanStep(
                step_id=qa_step.step_id,
                role=qa_step.role,
                objective=qa_step.objective,
                acceptance_criteria=merged_criteria,
                depends_on=qa_step.depends_on,
            )
            plan_steps = tuple(steps)
        order = self._topological_order(plan_steps)
        return TaskPlan(objective, criteria, plan_steps, order)

    def plan(
        self,
        objective: str,
        acceptance_criteria: tuple[str, ...] | list[str] = (),
    ) -> TaskPlan:
        if not isinstance(objective, str) or not objective.strip() or len(objective) > 20_000:
            raise ValueError("A non-empty objective of at most 20000 characters is required.")
        if isinstance(acceptance_criteria, (str, bytes)) or not isinstance(acceptance_criteria, (tuple, list)):
            raise ValueError("Acceptance criteria must be a list of strings.")
        if len(acceptance_criteria) > 50 or any(
            not isinstance(value, str) or not value.strip() or len(value) > 2000
            for value in acceptance_criteria
        ):
            raise ValueError("Acceptance criteria must contain at most 50 non-empty strings.")
        criteria = tuple(value.strip() for value in acceptance_criteria)
        prompt = {
            "objective": objective.strip(),
            "acceptance_criteria": list(criteria),
            "max_steps": self.max_steps,
            "allowed_roles": sorted(_ALLOWED_ROLES),
        }
        try:
            response = self.providers.complete(
                [
                    {
                        "role": "system",
                        "content": (
                            "You are BRAIN, the task planning coordinator for a software-building team. "
                            "Break the user's objective into the smallest useful specialist work units. "
                            "Parallelize only genuinely independent tasks. Add explicit depends_on edges "
                            "when a task needs another task's output. Preserve every user constraint. "
                            "Copy every original acceptance criterion verbatim into the QA step. "
                            "Do not add unrelated scope. Return JSON only with exactly this schema: "
                            "{\"steps\":[{\"step_id\":\"requirements\",\"role\":\"requirements-analyst\","
                            "\"objective\":\"specific work\",\"acceptance_criteria\":[\"observable result\"],"
                            "\"depends_on\":[]}]}. Each step must have 1-20 acceptance criteria. "
                            "Use unique step_id strings; the system canonicalizes spaces, underscores, and "
                            "uppercase characters into lowercase hyphenated IDs and remaps dependencies. "
                            "Use only allowed_roles supplied by the user message. Include QA as a distinct "
                            "step after implementation, and documentation only when relevant. The JSON schema "
                            "example values are placeholders, NOT valid output: never copy phrases such as "
                            "'specific work' or 'observable result'. Every objective and criterion must name "
                            "concrete work and outcomes derived from the actual user request."
                        ),
                    },
                    {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
                ],
                provider_id=self.provider_id,
                temperature=0.1,
                max_tokens=self.max_tokens,
                json_mode=True,
                capability="planning",
            )
        except ProviderError:
            raise
        try:
            return self._validate(response.content, objective.strip(), criteria)
        except PlanningError as first_error:
            correction = self.providers.complete(
                [
                    {
                        "role": "system",
                        "content": (
                            "You are BRAIN. Correct the supplied invalid plan. Return JSON only "
                            "with exactly one top-level steps array. Each step must contain exactly "
                            "step_id, role, objective, acceptance_criteria, and depends_on. Use only "
                            "the allowed roles, valid acyclic dependencies, and include QA after "
                            "implementation. Preserve the original user objective and criteria. Do not "
                            "copy schema examples or placeholder text; write concrete task objectives "
                            "and measurable outcomes derived from the request."
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps({
                            "objective": objective.strip(),
                            "acceptance_criteria": list(criteria),
                            "allowed_roles": sorted(_ALLOWED_ROLES),
                            "validation_error": str(first_error)[:240],
                            "previous_response": response.content[:12000],
                        }, ensure_ascii=False),
                    },
                ],
                provider_id=self.provider_id,
                temperature=0.0,
                max_tokens=self.max_tokens,
                json_mode=True,
                capability="planning",
                exclude_provider_ids=(response.provider_id,) if response.provider_id else (),
            )
            try:
                return self._validate(correction.content, objective.strip(), criteria)
            except PlanningError as second_error:
                # Only recover from a missing top-level plan envelope. Semantic
                # validation failures (unsafe roles, bad dependencies, cycles,
                # placeholder work, etc.) must remain hard failures.
                recoverable_errors = {
                    "Planner response is missing the required steps array.",
                    "Plan step IDs must be unique.",
                }
                if str(second_error) not in recoverable_errors:
                    raise
                # A bounded deterministic fallback keeps the build queue usable
                # when both model attempts omit the required plan envelope. It does
                # not invent scope: the builder receives the original objective,
                # and the QA step retains the original acceptance criteria.
                if len(criteria) > self.max_criteria_per_step:
                    raise PlanningError(
                        "Planner retries failed and the request has too many acceptance criteria "
                        "for the deterministic fallback."
                    ) from second_error
                if len(objective.strip()) > 3500:
                    raise PlanningError(
                        "Planner retries failed and the request is too long for the deterministic fallback."
                    ) from second_error
                fallback = {
                    "steps": [{
                        "step_id": "implement-request",
                        "role": "builder",
                        "objective": "Implement the user's original request without adding scope: "
                                     + objective.strip(),
                        "acceptance_criteria": [
                            "The requested implementation is present in the assigned workspace "
                            "and can be independently checked by the QA specialist."
                        ],
                        "depends_on": [],
                    }]
                }
                return self._validate(
                    json.dumps(fallback, ensure_ascii=False),
                    objective.strip(),
                    criteria,
                )


__all__ = ["PlanStep", "TaskPlan", "PlanningError", "TaskPlanner"]