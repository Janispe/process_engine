import json
import unittest
from datetime import date
from unittest.mock import Mock, patch

import frappe

from ..doctype.prozess_instanz.prozess_instanz import get_task_runtime_actions
from ..doctype.prozess_version.prozess_version import activate_version
from ..patches.post_model_sync import validate_existing_conditions
from . import task_registry, triggers
from .engine import ProcessEngine, ProcessRuntimeConfig, ProcessTrigger

from .conditions import matches, parse


class TestConditions(unittest.TestCase):
	def check(self, op, value=None, *, field="payload.value", expected=True, actual=None):
		rule = {"field": field, "op": op}
		if op not in {"is_empty", "is_not_empty"}:
			rule["value"] = value
		self.assertEqual(matches(parse(json.dumps({"all": [rule]})), {"child": {"value": actual}}, {"value": actual}), expected)

	def test_comparisons(self):
		for op, actual, value in (
			("==", "an", "an"), ("!=", "an", "aus"), ("contains", "Email", "mail"),
			("not_contains", "Email", "x"), ("contains", [1, 2], 2),
			("starts_with", "Email", "Em"), ("ends_with", "Email", "il"), ("in", "DE", ["DE", "AT"]),
			(">", 10, 2), ("<", date(2026, 11, 26), "2026-12-01"),
			(">=", "2026-11-26", "2026-11-26"), ("<=", "a", "b"),
		):
			with self.subTest(op=op):
				self.check(op, value, actual=actual)
		self.check(">", 2, actual="10", expected=False)
		self.check("==", 1, actual=True, expected=False)
		self.check("contains", "Email", actual="mail", expected=False)
		self.check("==", "verschachtelt", field="doc.child.value", actual="verschachtelt")

	def test_missing_and_empty(self):
		self.check("is_empty", actual="")
		self.check("is_empty", field="payload.missing")
		self.check("is_not_empty", actual=0)
		self.check("is_not_empty", field="payload.missing", expected=False)
		self.check("!=", "x", field="payload.missing", expected=False)

	def test_groups_and_validation(self):
		rules = [{"field": "doc.x", "op": "==", "value": 1}, {"field": "doc.x", "op": "==", "value": 2}]
		self.assertTrue(matches(parse(json.dumps({"any": rules})), {"x": 2}, {}))
		self.assertFalse(matches(parse(json.dumps({"all": rules})), {"x": 2}, {}))
		for raw in (None, "  ", '{"all":[]}', '{"any":[]}'):
			self.assertTrue(matches(parse(raw), {}, {}))
		for raw in ("{", "null", "{}", '{"all":[{"field":"payload._private","op":"is_empty"}]}',
			'{"any":[{"field":"doc.value","op":"in","value":"abc"}]}',
			'{"all":[{"field":"doc.value","op":"python","value":"1"}]}'):
			with self.subTest(raw=raw), self.assertRaises(ValueError):
				parse(raw)


def rule(field, op, value):
	return json.dumps({"all": [{"field": field, "op": op, "value": value}]})


class TestConditionRuntime(unittest.TestCase):
	def test_publication_review(self):
		self.exercise("Publication", "edition", "==", "print", "digital", "print")

	def test_device_inspection(self):
		self.exercise("Device", "hours", ">=", 100, 50, 120)

	def exercise(self, source, field, op, threshold, low, high):
		visibility = rule(f"payload.{field}", op, threshold)
		release = rule("doc.approved", "==", 1)
		engine = ProcessEngine(ProcessRuntimeConfig(source, "Prozess Version", "Prozess Schritt", source))
		rows = [
			frappe._dict(name=k, step_key=k, aufgabe=k, pflicht=1, status="Offen", verantwortlich="tester@example.org")
			for k in ("start", "review", "finish")
		]
		start, review, finish = rows
		review.parent_step_key = "start"
		finish.depends_on_json = '["review"]'
		version = frappe._dict(schritte=[
			frappe._dict(step_key="start"),
			frappe._dict(step_key="review", sichtbar_wenn=visibility, freigabe_wenn=release),
			frappe._dict(step_key="finish"),
		])
		doc = frappe._dict(
			doctype=source, name="example", prozess_version="v1", aufgaben=rows, approved=0,
			payload_json=json.dumps({field: low}), check_permission=Mock(), docstatus=0,
		)
		handler = Mock()
		handler.runtime_actions.return_value = [{"key": "complete"}]
		handler.is_fulfilled.side_effect = lambda ctx, doc, row: frappe._dict(fulfilled=row.erfuellt)
		with (
			patch.object(frappe, "get_cached_doc", return_value=version),
			patch.object(engine, "_get_task_handler", return_value=handler),
			patch.object(ProcessEngine, "for_instance", return_value=engine),
			patch.object(frappe, "get_doc", return_value=doc) as get_doc,
		):
			state = get_task_runtime_actions(doc.name, include_state=1)
			self.assertNotIn(review.name, state["actions"])
			self.assertFalse(state["unlocked"][finish.name])
			self.assertTrue(engine.validate_completion(doc, raise_exception=False).blockers)
			get_doc.reset_mock()
			engine._sync_todo_from_row(doc, review)
			engine._sync_todo_from_row(doc, finish)
			get_doc.assert_not_called()
			for row in (start, finish):
				row.status, row.erfuellt = "Erledigt", 1
			self.assertTrue(engine._is_task_unlocked(doc, finish))
			self.assertFalse(engine.validate_completion(doc, raise_exception=False).blockers)

			doc.payload_json = json.dumps({field: high})
			state = get_task_runtime_actions(doc.name, include_state=1)
			self.assertTrue(state["actions"][review.name][0]["disabled"])
			self.assertFalse(state["unlocked"][review.name])
			self.assertTrue(engine.validate_completion(doc, raise_exception=False).blockers)
			get_doc.reset_mock()
			engine._sync_todo_from_row(doc, review)
			get_doc.assert_not_called()
			doc.approved = 1
			todo = Mock(status="Open", allocated_to=review.verantwortlich, reference_type=source, reference_name=doc.name)
			todo.name = "assignment"
			get_doc.return_value = todo
			todo.insert.return_value = todo
			engine._sync_todo_from_row(doc, review)
			self.assertEqual(review.todo, todo.name)
			doc.approved = 0
			with patch.object(frappe.db, "exists", return_value=True):
				engine._sync_todo_from_row(doc, review)
			self.assertEqual(todo.status, "Cancelled")
			self.assertIsNone(review.todo)
			todo.save.assert_called_once()

		mapping = {field: {"kind": "fixed", "value": low}}
		trigger = ProcessTrigger(
			"start", source, "Start", input_mapping=mapping, visibility_condition=parse(visibility),
		)
		with (
			patch.object(triggers, "ensure_process_runtimes_registered"),
			patch.object(triggers, "_iter_triggers", return_value=[("Prozess Instanz", trigger)]),
			patch.object(frappe, "get_doc", return_value=doc),
			patch.object(frappe, "has_permission", return_value=True),
		):
			self.assertFalse(triggers.get_triggers_for_source(source))
			self.assertFalse(triggers.get_triggers_for_source(source, doc.name))
			with self.assertRaises(frappe.PermissionError):
				triggers.build_trigger_payload(f"{source}::start", doc.name)
			mapping[field]["value"] = high
			self.assertTrue(triggers.get_triggers_for_source(source, doc.name))
			self.assertEqual(triggers.build_trigger_payload(f"{source}::start", doc.name), {field: high})

	def test_prefilled_predecessor_requires_release_through_hidden_step(self):
		engine = ProcessEngine(ProcessRuntimeConfig("Device", "Prozess Version", "Prozess Schritt", "Device"))
		first = frappe._dict(step_key="record", task_type="create_linked_doc")
		hidden = frappe._dict(step_key="inspect", parent_step_key="record")
		last = frappe._dict(step_key="dispatch", depends_on_json='["inspect"]', verantwortlich="tester@example.org")
		doc = frappe._dict(
			name="device-1", doctype="Device", prozess_version="v1", approved=0, is_new=lambda: False,
			aufgaben=[first, hidden, last], payload_json='{"record_id":"record-1"}',
		)
		doc.payload = lambda field: json.loads(doc.payload_json).get(field)
		step = frappe._dict(step_key="record", freigabe_wenn=rule("doc.approved", "==", 1))
		version = frappe._dict(schritte=[
			step, frappe._dict(step_key="inspect", sichtbar_wenn=rule("doc.inspect", "==", 1)),
			frappe._dict(step_key="dispatch"),
		])
		linked = task_registry.CreateLinkedDocTaskHandler()
		followup = Mock(is_auto=True)
		followup.is_fulfilled.return_value = frappe._dict(fulfilled=False)
		with (
			patch.object(frappe, "get_cached_doc", return_value=version),
			patch.object(task_registry, "extract_task_config", return_value={"store_in_payload_field": "record_id"}),
			patch.object(engine, "_get_task_handler", side_effect=lambda row: linked if row is first else followup),
		):
			engine._sync_task_fulfillment_state(doc)
			self.assertEqual(first.erfuellt, 1)
			self.assertFalse(engine._is_task_unlocked(doc, last))
			with patch.object(frappe, "get_doc") as get_doc:
				engine._sync_todo_from_row(doc, last)
				get_doc.assert_not_called()
			engine._run_auto_steps(doc)
			followup.run_action.assert_not_called()

			doc.approved = 1
			self.assertTrue(engine._is_task_unlocked(doc, last))
			with patch.object(frappe, "get_doc") as get_doc:
				engine._sync_todo_from_row(doc, last)
				get_doc.return_value.insert.assert_called_once()
			step.freigabe_wenn = "{"
			self.assertFalse(engine._is_task_unlocked(doc, last))

	def test_persisted_task_cannot_change_version_step(self):
		engine = ProcessEngine(ProcessRuntimeConfig("Device", "Prozess Version", "Prozess Schritt", "Device"))
		before = frappe._dict(prozess_version="v1", aufgaben=[frappe._dict(name="task", step_key="review")])
		row = frappe._dict(name="task", step_key="review", task_type="manual_check", aufgabe="Review")
		doc = frappe._dict(
			prozess_version="v1", prozess_typ="Device", aufgaben=[row], is_new=lambda: False,
			get_doc_before_save=lambda: before, approved=0,
		)
		version = frappe._dict(schritte=[
			frappe._dict(step_key="review", freigabe_wenn=rule("doc.approved", "==", 1)),
			frappe._dict(step_key="other"),
		])
		with (
			patch.object(frappe, "get_cached_doc", return_value=version),
			patch.object(engine, "_validate_selected_process_version"),
			patch.object(engine, "_ensure_orchestrator_backend_default"),
			patch.object(engine, "_validate_orchestrator_backend_lock"),
		):
			engine._validate_version_lock(doc)
			self.assertFalse(engine._is_task_unlocked(doc, row))
			for key in ("other", "unknown", "", None):
				row.step_key = key
				with self.subTest(key=key), self.assertRaises(frappe.ValidationError):
					engine.validate(doc)
				if key != "other":
					with self.assertRaises(frappe.ValidationError):
						engine._require_task_unlocked(doc, row, "complete")
					self.assertFalse(engine._task_visible(doc, row))
			row.step_key = "review"
			doc.aufgaben.append(frappe._dict(name="copy", step_key="review"))
			with self.assertRaises(frappe.ValidationError):
				engine.validate(doc)
			doc.aufgaben = []
			with self.assertRaises(frappe.ValidationError):
				engine.validate(doc)

	def test_invalid_draft_cannot_replace_active_version(self):
		for field in ("sichtbar_wenn", "freigabe_wenn"):
			step = frappe._dict(idx=2, step_key="review")
			step[field] = "{"
			draft = frappe._dict(
				name="draft", is_active=0, wurde_aktiviert=0, check_permission=Mock(), db_set=Mock(),
				schritte=[frappe._dict(idx=1, step_key="start"), step],
			)
			with (
				self.subTest(field=field),
				patch.object(frappe, "get_doc", return_value=draft),
				patch.object(frappe, "get_all", return_value=["active"]),
				patch.object(frappe.db, "set_value") as deactivate,
			):
				with self.assertRaises(frappe.ValidationError):
					activate_version(draft.name)
				deactivate.assert_not_called()
				draft.db_set.assert_not_called()
				self.assertFalse(draft.is_active or draft.wurde_aktiviert)

	def test_migration_reports_all_invalid_fields(self):
		step = frappe._dict(parent="v1", idx=1, name="a", sichtbar_wenn="{", freigabe_wenn="{}")
		trigger = frappe._dict(parent="type", idx=2, name="b", visibility_when="[]")
		with patch.object(frappe, "get_all", side_effect=[[step], [trigger]]), patch.object(frappe, "log_error") as log:
			validate_existing_conditions.execute()
		for field in ("sichtbar_wenn", "freigabe_wenn", "visibility_when"):
			self.assertIn(field, log.call_args.kwargs["message"])
