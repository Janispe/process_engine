"""Integration tests for assigned manual steps."""

from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.tests.utils import FrappeTestCase

from ...processes import automatic
from ...processes.engine import ProcessEngine
from ..prozess_version.prozess_version import activate_version
from .prozess_instanz import run_task_action


class TestManualTodo(FrappeTestCase):
	def fixture(self, parallel=False):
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
			"schritt_io": [] if parallel else [
				{"step_key": "second", "kind": "step_input", "target": "first"}
			],
		}).insert()
		activate_version(version.name)
		doc = frappe.get_doc({
			"doctype": automatic.INSTANCE, "prozess_typ": kind.name,
			"prozess_version": version.name, "orchestrator_backend": "local",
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
