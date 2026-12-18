"""Integration tests for assigned manual steps."""

from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe.utils import add_days, today

from ...processes import automatic, deadlines
from ...processes.engine import ProcessEngine
from ..prozess_version.prozess_version import activate_version
from .prozess_instanz import run_task_action


class TestManualTodo(FrappeTestCase):
	def fixture(self, parallel=False, wait=False):
		key = "manual_" + uuid4().hex[:12]
		labels = ("Review text", "Review images") if parallel else ("Pick material", "Dispatch")
		kind = frappe.get_doc({
			"doctype": "Prozess Typ", "name1": key, "label": key,
			"is_active": 1, "default_process_type": "Beide",
		}).insert()
		version = frappe.get_doc({
			"doctype": "Prozess Version", "version_key": key, "titel": key,
			"prozess_typ": kind.name, "runtime_doctype": automatic.INSTANCE, "is_active": 0,
			"schritte": [
				{"step_key": step, "titel": title, "task_type": "manual_check", "pflicht": 1}
				for step, title in zip(("first", "second"), labels)
			],
			"payload_field_specs": [{"fieldname": "revision", "fieldtype": "Data", "label": "Revision"}],
			"schritt_io": [
				{"step_key": "second", "kind": "payload_input", "target": "revision"}
			] if parallel else [
				{"step_key": "second", "kind": "step_input", "target": "first"}
			],
		})
		if wait:
			version.append("payload_field_specs", {"fieldname": "due", "fieldtype": "Date", "label": "Due"})
			version.append("schritte", {
				"step_key": "reminder", "titel": "Reminder", "task_type": "wait_until",
				"deadline_source": "payload", "deadline_reference": "due", "default_faelligkeit_tage": 0,
			})
		version.insert()
		activate_version(version.name)
		doc = frappe.get_doc({
			"doctype": automatic.INSTANCE, "prozess_typ": kind.name,
			"prozess_version": version.name, "orchestrator_backend": "local",
			"payload_json": frappe.as_json({"due": str(add_days(today(), 3))} if wait else {}),
		}).insert()
		for row in doc.aufgaben:
			row.verantwortlich = "Administrator"
		doc.save()
		return automatic.start(doc.name)

	def check_state(self, doc, todo, done):
		doc.reload()
		row = doc.aufgaben[0]
		self.assertEqual(row.todo, todo)
		self.assertEqual(row.status, "Erledigt" if done else "Offen")
		self.assertEqual(row.erfuellt, int(done))
		self.assertEqual(frappe.get_doc("ToDo", todo).status, "Closed" if done else "Open")

	def test_material_dispatch(self):
		doc = self.fixture()
		first, second = doc.aufgaben
		self.assertTrue(first.todo)
		self.assertFalse(second.todo)
		with self.assertRaises(frappe.ValidationError):
			run_task_action(doc.name, second.name, "set_done")
		self.assertTrue(run_task_action(doc.name, first.name, "set_done")["ok"])
		self.check_state(doc, first.todo, True)
		followup = doc.aufgaben[1].todo
		self.assertTrue(followup)
		run_task_action(doc.name, first.name, "reopen")
		self.check_state(doc, first.todo, False)
		self.assertEqual(frappe.get_doc("ToDo", followup).status, "Cancelled")
		with self.assertRaises(frappe.ValidationError):
			run_task_action(doc.name, second.name, "set_done")

	def test_document_review(self):
		doc = self.fixture(parallel=True)
		first, second = doc.aufgaben
		frappe.db.set_value("ToDo", first.todo, "status", "Closed")
		doc.save()
		self.check_state(doc, first.todo, True)
		run_task_action(doc.name, first.name, "reopen")
		self.check_state(doc, first.todo, False)
		frappe.db.set_value("ToDo", second.todo, "status", "Closed")
		run_task_action(doc.name, first.name, "set_done", '{"status":"Offen"}')
		self.check_state(doc, first.todo, True)
		self.assertEqual(doc.aufgaben[1].erfuellt, 1)
		frappe.db.set_value("ToDo", first.todo, "status", "Open")
		doc.save()
		self.check_state(doc, first.todo, False)
		self.assertEqual(frappe.db.count("ToDo", {"reference_type": doc.doctype, "reference_name": doc.name}), 2)

	def test_swapped_duplicate_and_foreign_todos(self):
		doc = self.fixture(parallel=True)
		first, second = doc.aufgaben
		first.todo, second.todo = second.todo, first.todo
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		doc.reload()
		doc.aufgaben[0].todo = doc.aufgaben[1].todo
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		doc.reload()
		foreign = self.fixture(parallel=True).aufgaben[0].todo
		frappe.db.set_value(first.doctype, first.name, "todo", foreign)
		with self.assertRaises(frappe.ValidationError):
			run_task_action(doc.name, first.name, "set_done")
		self.assertEqual(frappe.get_doc("ToDo", foreign).status, "Open")

	def test_conflict_rolls_back_only_action(self):
		doc = self.fixture(parallel=True)
		first, second = doc.aufgaben
		frappe.db.set_value("ToDo", second.todo, "status", "Closed")
		sync = ProcessEngine._sync_todo_from_row

		def conflict(engine, instance, row):
			sync(engine, instance, row)
			if row.name == first.name:
				frappe.db.set_value("ToDo", row.todo, "status", "Open")

		with patch.object(ProcessEngine, "_sync_todo_from_row", conflict):
			with self.assertRaises(frappe.ValidationError):
				run_task_action(doc.name, first.name, "set_done")
		self.check_state(doc, first.todo, False)
		self.assertEqual(doc.aufgaben[1].erfuellt, 0)
		self.assertEqual(frappe.get_doc("ToDo", second.todo).status, "Closed")

	def test_guest_cannot_complete(self):
		doc = self.fixture()
		first = doc.aufgaben[0]
		user = frappe.session.user
		try:
			frappe.set_user("Guest")
			with self.assertRaises(frappe.PermissionError):
				run_task_action(doc.name, first.name, "set_done")
		finally:
			frappe.set_user(user)
		self.check_state(doc, first.todo, False)

	@patch.object(deadlines, "_enqueue")
	def test_parallel_wait_is_unchanged(self, enqueue):
		doc = self.fixture(parallel=True, wait=True)

		def snapshot():
			doc.reload()
			row = next(r for r in doc.aufgaben if r.step_key == "reminder")
			return (row.wait_state, row.wait_generation, row.faellig_am, row.todo,
				frappe.get_doc("ToDo", row.todo).status)

		before = snapshot()
		self.assertEqual(before[0], "waiting")
		for action in ("set_done", "reopen"):
			run_task_action(doc.name, doc.aufgaben[0].name, action)
			self.assertEqual(snapshot(), before)

	def test_reopen_blocked_successor_then_unlock_again(self):
		doc = self.fixture()
		first, second = doc.aufgaben
		run_task_action(doc.name, first.name, "set_done")
		run_task_action(doc.name, second.name, "set_done")
		doc.reload()
		assignment = doc.aufgaben[1].todo
		self.assertEqual(frappe.get_doc("ToDo", assignment).status, "Closed")
		run_task_action(doc.name, first.name, "reopen")
		run_task_action(doc.name, second.name, "reopen")
		doc.reload()
		self.assertFalse(doc.aufgaben[1].erfuellt)
		self.assertFalse(doc.aufgaben[1].todo)
		self.assertEqual(frappe.get_doc("ToDo", assignment).status, "Cancelled")
		run_task_action(doc.name, first.name, "set_done")
		doc.reload()
		self.assertFalse(doc.aufgaben[1].erfuellt)
		self.assertEqual(frappe.get_doc("ToDo", doc.aufgaben[1].todo).status, "Open")
		self.assertEqual(frappe.db.count("ToDo", {"reference_name": doc.name, "status": "Open"}), 1)

	def test_cleared_assignee(self):
		doc = self.fixture(parallel=True)
		first = doc.aufgaben[0]
		assignment = first.todo
		first.verantwortlich = None
		doc.save()
		for action in ("set_done", "reopen"):
			run_task_action(doc.name, first.name, action)
			doc.reload()
			self.assertEqual(doc.aufgaben[0].erfuellt, int(action == "set_done"))
			self.assertFalse(doc.aufgaben[0].todo)
			self.assertEqual(frappe.get_doc("ToDo", assignment).status, "Cancelled")

	def test_external_reopen_blocks_unassigned_successor(self):
		doc = self.fixture()
		first, second = doc.aufgaben
		second.verantwortlich = None
		doc.save()
		run_task_action(doc.name, first.name, "set_done")
		frappe.db.set_value("ToDo", first.todo, "status", "Open")
		with self.assertRaises(frappe.ValidationError):
			run_task_action(doc.name, second.name, "set_done")
		doc.reload()
		self.assertFalse(doc.aufgaben[1].erfuellt)
		self.assertEqual(frappe.get_doc("ToDo", first.todo).status, "Open")
		doc.save()
		run_task_action(doc.name, first.name, "set_done")
		doc.reload()
		self.assertFalse(doc.aufgaben[1].erfuellt)
