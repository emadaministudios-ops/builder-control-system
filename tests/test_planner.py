"""Tests for BRAIN planning and deterministic dependency validation."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bcs.planner import PlanningError, TaskPlanner


class FakeProviders:
    def __init__(self, content):
        self.content = list(content) if isinstance(content, list) else [content]
        self.calls = []

    def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        content = self.content.pop(0) if len(self.content) > 1 else self.content[0]
        class Response:
            provider_id = "fake"
            model = "fake-model"
            def __init__(self, content):
                self.content = content
        return Response(content)


def step(step_id, role, objective, criterion, depends_on=()):
    return {
        "step_id": step_id,
        "role": role,
        "objective": objective,
        "acceptance_criteria": [criterion],
        "depends_on": list(depends_on),
    }


class TaskPlannerTests(unittest.TestCase):
    def planner(self, steps):
        providers = FakeProviders(json.dumps({"steps": steps}))
        return TaskPlanner(providers=providers), providers

    def test_validates_and_orders_dependency_graph(self):
        planner, _ = self.planner([
            step("implement", "frontend-developer", "Implement the modal.", "Modal closes after selection.", ("design",)),
            step("design", "architect", "Design modal state behavior.", "Modal state behavior is documented."),
            step("api", "backend-developer", "Implement independent API changes.", "API contract is implemented."),
        ])
        plan = planner.plan(
            "Fix the modal and API.",
            ["Modal closes after selection."],
        )
        self.assertEqual(plan.execution_order, ("api", "design", "implement", "qa-review"))
        self.assertEqual(plan.steps[0].step_id, "implement")
        self.assertEqual(plan.steps[-1].role, "qa-engineer")

    def test_rejects_dependency_cycle(self):
        planner, _ = self.planner([
            step("first", "architect", "First step.", "First is ready.", ("second",)),
            step("second", "builder", "Second step.", "Second is ready.", ("first",)),
        ])
        with self.assertRaises(PlanningError):
            planner.plan("Build feature.")

    def test_rejects_unknown_dependency(self):
        planner, _ = self.planner([
            step("first", "builder", "Build feature.", "Feature works.", ("missing",)),
        ])
        with self.assertRaises(PlanningError):
            planner.plan("Build feature.")

    def test_rejects_unsupported_role(self):
        planner, _ = self.planner([
            step("first", "super-admin", "Build feature.", "Feature works."),
        ])
        with self.assertRaises(PlanningError):
            planner.plan("Build feature.")

    def test_adds_qa_step_when_model_omits_it_and_preserves_original_criteria(self):
        planner, _ = self.planner([
            step("first", "builder", "Build feature.", "Something else works."),
        ])
        plan = planner.plan("Build feature.", ["The login flow remains intact."])
        qa_step = next(item for item in plan.steps if item.role == "qa-engineer")
        self.assertIn("The login flow remains intact.", qa_step.acceptance_criteria)
        self.assertEqual(qa_step.depends_on, ("first",))
        self.assertEqual(plan.execution_order[-1], qa_step.step_id)

    def test_preserves_original_acceptance_criteria_in_qa_step(self):
        planner, providers = self.planner([
            step("implement", "builder", "Build feature.", "The feature is implemented."),
            step("verify", "qa-engineer", "Review the implementation.", "Review findings are recorded.", ("implement",)),
        ])
        plan = planner.plan(
            "Build feature.",
            ["The login flow remains intact.", "No external dependencies are added."],
        )
        qa_step = next(item for item in plan.steps if item.role == "qa-engineer")
        self.assertIn("The login flow remains intact.", qa_step.acceptance_criteria)
        self.assertIn("No external dependencies are added.", qa_step.acceptance_criteria)
        self.assertTrue(any(kwargs.get("json_mode") for _, kwargs in providers.calls))

    def test_rejects_schema_placeholder_objective_and_criteria(self):
        planner, _ = self.planner([
            step("requirements", "requirements-analyst", "specific work", "observable result."),
        ])
        with self.assertRaises(PlanningError):
            planner.plan("Build a calculator with four arithmetic functions.")

    def test_canonicalizes_model_step_ids_and_dependency_references(self):
        planner, _ = self.planner([
            step("Build_Module", "builder", "Build the requested module.", "The module exists."),
            step("QA Review", "qa-engineer", "Review the requested module.", "The module passes QA.", ("Build_Module",)),
        ])
        plan = planner.plan("Build a module.")
        self.assertEqual([item.step_id for item in plan.steps], ["build-module", "qa-review"])
        self.assertEqual(plan.steps[1].depends_on, ("build-module",))
        self.assertEqual(plan.execution_order, ("build-module", "qa-review"))

    def test_canonical_step_id_collisions_receive_deterministic_suffixes(self):
        planner, _ = self.planner([
            step("Build Module", "builder", "Build the first module.", "The first module exists."),
            step("build_module", "builder", "Build the second module.", "The second module exists."),
        ])
        plan = planner.plan("Build two modules.")
        self.assertEqual([item.step_id for item in plan.steps[:2]], ["build-module", "build-module-2"])
        self.assertEqual(len(set(plan.execution_order)), len(plan.execution_order))

    def test_uses_bounded_fallback_after_duplicate_model_step_ids(self):
        planner, providers = self.planner([
            step("first", "builder", "Build A.", "A works."),
            step("first", "builder", "Build B.", "B works."),
        ])
        plan = planner.plan("Build feature.")
        self.assertEqual(len(providers.calls), 2)
        self.assertEqual(plan.steps[0].step_id, "implement-request")
        self.assertEqual(plan.steps[0].role, "builder")
        self.assertTrue(any(item.role == "qa-engineer" for item in plan.steps))

    def test_requires_a_valid_json_object(self):
        providers = FakeProviders("not json")
        planner = TaskPlanner(providers=providers)
        with self.assertRaises(PlanningError):
            planner.plan("Build feature.")

    def test_retries_once_after_invalid_planner_json(self):
        valid = json.dumps({"steps": [
            step("implement", "builder", "Build the requested feature.", "Feature works.")
        ]})
        providers = FakeProviders(["not json", valid])
        planner = TaskPlanner(providers=providers)
        plan = planner.plan("Build feature.")
        self.assertEqual(plan.steps[0].step_id, "implement")
        self.assertEqual(len(providers.calls), 2)
        self.assertIn("previous_response", providers.calls[1][0][1]["content"])
        self.assertTrue(providers.calls[1][1]["json_mode"])
        self.assertEqual(providers.calls[1][1]["exclude_provider_ids"], ("fake",))

    def test_uses_bounded_builder_and_qa_fallback_after_two_invalid_plans(self):
        providers = FakeProviders(['{"tasks": []}', '{"tasks": []}'])
        planner = TaskPlanner(providers=providers)
        plan = planner.plan(
            "Build a small calculator with add and subtract functions.",
            ["Addition returns the correct sum.", "Subtraction returns the correct difference."],
        )
        self.assertEqual(len(providers.calls), 2)
        self.assertEqual(plan.steps[0].role, "builder")
        self.assertIn("Build a small calculator", plan.steps[0].objective)
        qa = next(item for item in plan.steps if item.role == "qa-engineer")
        self.assertIn("Addition returns the correct sum.", qa.acceptance_criteria)
        self.assertIn("Subtraction returns the correct difference.", qa.acceptance_criteria)
        self.assertEqual(qa.depends_on, ("implement-request",))
        self.assertEqual(plan.execution_order[-1], qa.step_id)

    def test_does_not_fallback_when_acceptance_criteria_exceed_safe_limit(self):
        providers = FakeProviders(['{"tasks": []}', '{"tasks": []}'])
        planner = TaskPlanner(providers=providers)
        criteria = [f"Criterion {index} is satisfied." for index in range(21)]
        with self.assertRaisesRegex(PlanningError, "too many acceptance criteria"):
            planner.plan("Build a feature.", criteria)
        self.assertEqual(len(providers.calls), 2)

    def test_does_not_fallback_when_plan_has_unsupported_top_level_fields(self):
        invalid = '{"steps": [], "extra": "not allowed"}'
        providers = FakeProviders([invalid, invalid])
        planner = TaskPlanner(providers=providers)
        with self.assertRaisesRegex(PlanningError, "unsupported top-level fields"):
            planner.plan("Build a feature.")
        self.assertEqual(len(providers.calls), 2)


if __name__ == "__main__":
    unittest.main()