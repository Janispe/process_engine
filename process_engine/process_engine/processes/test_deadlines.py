"""Synthetic local date and wait integration cases."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.utils import add_days, getdate, today
from frappe.utils.background_jobs import get_redis_conn
from rq.job import Job

from . import automatic, deadlines
from .engine import ProcessEngine, ProcessPluginRegistry
from ..doctype.prozess_instanz.prozess_instanz import run_task_action
from ..doctype.prozess_version.prozess_version import activate_version, duplicate_version


class TestDeadlines(TestCase):
	def setUp(self):
		self.user = frappe.session.user
		frappe.set_user("Administrator")
		self.created = []
		self.addCleanup(self.cleanup)
		queue = patch.object(deadlines, "_enqueue")
		self.queue = queue.start()
		self.addCleanup(queue.stop)

	def cleanup(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		try:
			for doctype, name in reversed(self.created):
				if frappe.db.exists(doctype, name):
					frappe.delete_doc(doctype, name, force=True)
			frappe.db.commit()
		finally:
			frappe.set_user(self.user)

	def insert(self, data):
		doc = frappe.get_doc(data).insert()
		self.created.append((doc.doctype, doc.name))
		return doc

	def fixture(self, payment=False, relative=False, reference=None, backend="local", hook=None, flag=False, reopen=False, creation=False):
		key = "wait_" + uuid4().hex[:12]
		if hook:
			restore = patch.dict(ProcessPluginRegistry._update_hooks, {key: hook})
			restore.start()
			self.addCleanup(restore.stop)
		typ = self.insert({"doctype": "Prozess Typ", "name1": key, "label": key,
			"is_active": 1, "default_process_type": "Beide",
			"update_hooks": [{"plugin_key": key}] if hook else []})
		wait = {"step_key": "check", "titel": "Payment" if payment else "Maintenance",
			"task_type": "wait_until", "pflicht": 1, "deadline_source": "payload",
			"deadline_reference": "scheduled", "default_faelligkeit_tage": 0}
		if payment:
			wait["wait_when"] = '{"all":[{"field":"payload.amount","op":">=","value":100}]}'
		steps = [wait, {"step_key": "finish", "titel": "Finish", "task_type": "manual_check"}]
		if flag:
			wait["wait_when"] = '{"all":[{"field":"payload.ready","op":"==","value":true}]}'
		if hook:
			steps[1].update(task_type="wait_until", deadline_source="payload", deadline_reference="scheduled")
		ports = [{"step_key": "finish", "kind": "step_input", "target": "check"}]
		if reopen:
			wait.update(titel="Device release", reopen_on_false=1,
				wait_when='{"all":[{"field":"payload.ready","op":"==","value":1}]}',
				freigabe_wenn='{"all":[{"field":"payload.amount","op":">","value":0}]}')
			ports = [{"step_key": "check", "kind": "payload_input", "target": "ready"}]
			self.ready = 1
			restore = patch.dict(ProcessPluginRegistry._wait_checkers)
			restore.start()
			self.addCleanup(restore.stop)
			ProcessPluginRegistry.register_wait_checker(typ.name, "check", lambda doc: {"ready": self.ready})
		if creation:
			wait.update(deadline_source="", deadline_reference="", default_faelligkeit_tage=5)
		if relative:
			wait.update(deadline_source="predecessor", deadline_reference=reference, default_faelligkeit_tage=2)
			for parent in ("first", "second"):
				steps.append({"step_key": parent, "titel": parent, "task_type": "manual_check"})
				ports.append({"step_key": "check", "kind": "step_input", "target": parent})
		self.version = self.insert({"doctype": "Prozess Version", "version_key": key,
			"titel": key, "prozess_typ": typ.name, "runtime_doctype": automatic.INSTANCE,
			"is_active": 0, "schritte": steps, "schritt_io": ports,
			"payload_field_specs": [
				{"fieldname": "scheduled", "fieldtype": "Date", "label": "Scheduled"},
				{"fieldname": "ready", "fieldtype": "Check", "label": "Ready"},
				{"fieldname": "amount", "fieldtype": "Int", "label": "Amount"},
			]})
		activate_version(self.version.name)
		doc = self.insert({"doctype": automatic.INSTANCE, "prozess_typ": typ.name,
			"prozess_version": self.version.name, "orchestrator_backend": backend,
			"payload_json": json.dumps({"scheduled": today(), "amount": 20, "ready": 1})})
		self.name = doc.name
		row = doc.aufgaben[0]
		self.row_name = row.name
		row.verantwortlich = "Administrator"
		doc.save()
		frappe.db.commit()
		return automatic.start(doc.name)

	def load(self):
		return frappe.get_doc(automatic.INSTANCE, self.name)

	def job(self, row):
		return (self.name, row.name, row.wait_generation)

	def action(self, key, **values):
		run_task_action(self.name, self.row_name, key, json.dumps({"user_values": values}))

	def test_partial_payment_then_early_completion(self):
		doc = self.fixture(payment=True)
		self.queue.assert_not_called()
		frappe.db.commit()
		job = self.job(doc.aufgaben[0])
		self.queue.assert_called_once_with(*job)
		deadlines.execute(*job)
		row = self.load().aufgaben[0]
		self.assertEqual(row.wait_state, "review")
		self.assertFalse(row.erfuellt)
		future = add_days(today(), 10)
		self.action("reschedule", due=future)
		deadlines.execute(*job)
		doc = self.load()
		row = doc.aufgaben[0]
		self.assertEqual(row.wait_state, "waiting")
		todo = frappe.get_doc("ToDo", row.todo)
		self.assertEqual((todo.status, todo.allocated_to, str(todo.date)), ("Open", "Administrator", future))
		deadlines.execute(*self.job(row))
		doc = self.load()
		doc.payload_json = json.dumps({"scheduled": today(), "amount": 100})
		doc.save()
		frappe.db.commit()
		deadlines.execute(*self.job(doc.aufgaben[0]))
		doc = self.load()
		self.assertTrue(doc.aufgaben[0].erfuellt)
		self.assertEqual(frappe.db.get_value("ToDo", todo.name, "status"), "Closed")
		self.assertTrue(ProcessEngine.for_instance(doc)._is_task_unlocked(doc, doc.aufgaben[1]))

	def test_hook_cannot_publish_stale_completion(self):
		def rewrite(doc):
			if doc.aufgaben[0].wait_state == "done":
				doc.payload_set("amount", 20)

		doc = self.fixture(payment=True, hook=rewrite)
		doc.payload_set("amount", 100)
		doc.save()
		frappe.db.commit()
		self.queue.reset_mock()
		with self.assertRaisesRegex(frappe.ValidationError, "Bedingung"):
			deadlines.execute(*self.job(doc.aufgaben[0]))
		frappe.db.commit()
		self.queue.assert_not_called()
		doc = self.load()
		self.assertFalse(doc.aufgaben[0].erfuellt)
		self.assertEqual(frappe.db.get_value("ToDo", doc.aufgaben[0].todo, "status"), "Open")
		self.assertEqual(doc.aufgaben[1].wait_state, "blocked")

	def test_check_input_type_change_from_review(self):
		doc = self.fixture(flag=True)
		frappe.db.commit()
		deadlines.execute(*self.job(doc.aufgaben[0]))
		doc = self.load()
		self.assertEqual(doc.aufgaben[0].wait_state, "review")
		doc.payload_set("ready", True)
		doc.save()
		frappe.db.commit()
		deadlines.execute(*self.job(doc.aufgaben[0]))
		self.assertTrue(self.load().aufgaben[0].erfuellt)

	def test_wait_handler_requires_wait_type(self):
		self.fixture()
		key = duplicate_version(self.version.name)
		self.created.append(("Prozess Version", key))
		draft = frappe.get_doc("Prozess Version", key)
		draft.schritte[1].handler_key = "wait_until"
		with self.assertRaisesRegex(frappe.ValidationError, "Aufgabentyp wait_until"):
			draft.save()

	def test_cancel_required_then_stale_job_and_manual_close(self):
		doc = self.fixture()
		job = self.job(doc.aufgaben[0])
		todo = doc.aufgaben[0].todo
		self.action("cancel_wait", confirm=1)
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value("ToDo", todo, "status"), "Cancelled")
		frappe.db.set_value("ToDo", todo, "status", "Closed")
		doc = self.load()
		row = doc.aufgaben[0]
		row.status, row.wait_state, row.erfuellt, row.pflicht = "Erledigt", "done", 1, 0
		doc.save()
		deadlines.execute(*job)
		doc = self.load()
		engine = ProcessEngine.for_instance(doc)
		self.assertFalse(doc.aufgaben[0].erfuellt)
		self.assertEqual(doc.aufgaben[0].wait_state, "cancelled")
		self.assertFalse(engine._is_task_unlocked(doc, doc.aufgaben[1]))
		with self.assertRaises(frappe.ValidationError):
			engine.validate_completion(doc)
		self.assertEqual(frappe.db.get_value("ToDo", todo, "status"), "Cancelled")
		with self.assertRaises(frappe.ValidationError):
			self.action("reschedule", due=today())

	def test_dates_assignment_and_manual_todo(self):
		doc = self.fixture()
		todo = doc.aufgaben[0].todo
		for status in ("Closed", "Cancelled"):
			frappe.db.set_value("ToDo", todo, "status", status)
			doc = self.load()
			doc.payload_json = "{}"
			doc.save()
			self.assertFalse(doc.aufgaben[0].erfuellt)
			self.assertEqual(frappe.db.get_value("ToDo", todo, ["status", "date"]), ("Open", None))
		doc = self.load()
		doc.aufgaben[0].verantwortlich = None
		doc.save()
		self.assertEqual(frappe.db.get_value("ToDo", todo, "status"), "Cancelled")
		doc.payload_json = '{"scheduled":"2031-02-29"}'
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_date_type_and_plain_task_deadline(self):
		self.fixture()
		key = duplicate_version(self.version.name)
		self.created.append(("Prozess Version", key))
		draft = frappe.get_doc("Prozess Version", key)
		step = draft.schritte[0]
		step.task_type = "manual_check"
		step.deadline_reference = "amount"
		with self.assertRaisesRegex(frappe.ValidationError, "Datumsfeld"):
			draft.save()
		draft.reload()
		step = draft.schritte[0]
		step.task_type = "manual_check"
		step.default_faelligkeit_tage = 3
		draft.save()
		activate_version(key)
		doc = self.insert({"doctype": automatic.INSTANCE, "prozess_typ": draft.prozess_typ,
			"prozess_version": key, "payload_json": '{"scheduled":"2032-02-28"}'})
		self.assertEqual(str(doc.aufgaben[0].faellig_am), "2032-03-02")
		doc.payload_json = '{"scheduled":"2032-03-01"}'
		doc.save()
		self.assertEqual(str(doc.aufgaben[0].faellig_am), "2032-03-04")

	def test_multiple_predecessors_need_reference(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Vorgänger"):
			self.fixture(relative=True)

	def test_first_selected_release_stays_fixed(self):
		doc = self.fixture(relative=True, reference="first")
		self.assertFalse(doc.aufgaben[0].faellig_am)
		doc.aufgaben[2].status = "Erledigt"
		doc.save()
		self.assertFalse(doc.aufgaben[0].todo)
		self.assertEqual(str(doc.aufgaben[0].faellig_am), add_days(today(), 2))
		with patch.object(deadlines, "getdate", side_effect=lambda d=None: getdate(d or add_days(today(), 1))):
			doc.aufgaben[3].status = "Erledigt"
			doc.save()
			self.assertEqual(str(doc.aufgaben[0].faellig_am), add_days(today(), 2))
			self.assertTrue(doc.aufgaben[0].todo)

	def test_site_calendar_and_overdue_recovery(self):
		self.fixture()
		self.action("reschedule", due=add_days(today(), 1))
		frappe.db.commit()
		job = self.job(self.load().aufgaben[0])
		self.queue.reset_mock()
		deadlines.sweep()
		self.assertNotIn(job, [call.args for call in self.queue.call_args_list])
		self.assertIsNone(deadlines.execute(*job))
		with patch.object(deadlines, "getdate", side_effect=lambda d=None: getdate(d or add_days(today(), 2))):
			deadlines.sweep()
			self.queue.assert_any_call(*job)
			self.assertTrue(deadlines.execute(*job))
			self.assertIsNone(deadlines.execute(*job))

	def test_temporal_rejected(self):
		with self.assertRaisesRegex(frappe.ValidationError, "lokale Backend"):
			self.fixture(backend="temporal")

	def test_rollback_sweep_and_permission_recheck(self):
		doc = self.fixture()
		frappe.db.rollback()
		self.queue.assert_not_called()
		doc = automatic.start(self.name)
		frappe.db.commit()
		job = self.job(doc.aufgaben[0])
		self.queue.reset_mock()
		deadlines.sweep()
		self.queue.assert_any_call(*job)
		with patch.object(frappe.model.document.Document, "check_permission", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				deadlines.execute(*job)
			with self.assertRaises(frappe.PermissionError):
				deadlines.change(self.name, self.row_name, "cancel_wait", {"confirm": 1})
		self.assertEqual(self.load().aufgaben[0].wait_state, "waiting")

	def test_maintenance_rescheduled_and_concurrent_on_pinned_version(self):
		doc = self.fixture()
		old = self.job(doc.aufgaben[0])
		self.action("reschedule", due=add_days(today(), 1))
		deadlines.execute(*old)
		self.assertFalse(self.load().aufgaben[0].erfuellt)
		self.action("reschedule", due=add_days(today(), -1))
		job = self.job(self.load().aufgaben[0])
		new = duplicate_version(self.version.name)
		self.created.append(("Prozess Version", new))
		activate_version(new)
		frappe.db.commit()
		site, sites_path = frappe.local.site, frappe.local.sites_path
		barrier = Barrier(2, timeout=30)

		def compete():
			frappe.init(site=site, sites_path=sites_path)
			try:
				frappe.connect()
				frappe.set_user("Administrator")
				barrier.wait()
				result = deadlines.execute(*job)
				frappe.db.commit()
				return result
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			results = [f.result(timeout=60) for f in [pool.submit(compete) for _ in range(2)]]
		self.assertCountEqual(results, [True, None])
		self.assertTrue(self.load().aufgaben[0].erfuellt)

	def release(self, generation):
		return deadlines.wake(self.name, "check", {"ready": 1}, expected_generation=generation)

	def test_device_cycles(self):
		doc = self.fixture(reopen=True)
		frappe.db.commit()
		for cycle in range(2):
			job = self.job(doc.aufgaben[0])
			self.ready = 1
			self.assertIsNone(deadlines.wake(self.name, "check", {"ready": 1}))
			self.assertEqual(self.release(job[-1]), self.name)
			doc = self.load()
			row = doc.aufgaben[0]
			generation, todo = row.wait_generation, row.todo
			self.assertTrue(row.erfuellt)
			self.assertEqual(frappe.db.get_value("ToDo", todo, "status"), "Closed")
			self.assertTrue(deadlines.recheck_wait(doc))
			doc.save()
			self.assertEqual(row.wait_state, "done")
			self.ready = 0
			self.assertFalse(deadlines.recheck_wait(doc, expected_generation=job[-1]))
			self.assertTrue(deadlines.recheck_wait(doc))
			self.assertTrue(deadlines.recheck_wait(doc))
			doc.save()
			doc = self.load()
			row = doc.aufgaben[0]
			self.assertEqual((row.wait_state, row.wait_generation), ("waiting", generation + 1))
			self.assertFalse(row.erfuellt or row.erfuellt_am or row.erfuellt_von)
			self.assertEqual(json.loads(row.wait_inputs), {"ready": 0})
			self.assertEqual(len(json.loads(row.wait_audit)), cycle + 1)
			self.assertEqual(frappe.db.get_value("ToDo", todo, "status"), "Open")
			self.assertIsNone(self.release(row.wait_generation))
			self.ready = 1
			self.assertIsNone(self.release(job[-1]))
			deadlines.execute(*job)
			deadlines.execute(*self.job(row))
			doc = self.load()
			self.assertFalse(doc.aufgaben[0].erfuellt)
			with self.assertRaises(frappe.ValidationError):
				ProcessEngine.for_instance(doc).validate_completion(doc)

	def test_device_block_cancel_and_rollback(self):
		doc = self.fixture(reopen=True)
		self.release(doc.aufgaben[0].wait_generation)
		frappe.db.commit()
		self.ready = 0
		doc = self.load()
		frappe.set_user("Guest")
		try:
			with self.assertRaises(frappe.PermissionError):
				deadlines.recheck_wait(doc)
		finally:
			frappe.set_user("Administrator")
		deadlines.recheck_wait(doc)
		doc.save()
		frappe.db.rollback()
		doc = self.load()
		row = doc.aufgaben[0]
		self.assertTrue(row.erfuellt)
		self.assertFalse(row.wait_audit)
		self.assertEqual(frappe.db.get_value("ToDo", row.todo, "status"), "Closed")
		doc.payload_set("amount", 0)
		deadlines.recheck_wait(doc)
		doc.save()
		self.assertEqual(row.wait_state, "blocked")
		self.assertFalse(row.erfuellt)
		self.assertEqual(frappe.db.get_value("ToDo", row.todo, "status"), "Cancelled")
		doc.payload_set("amount", 20)
		doc.save()
		self.assertEqual(row.wait_state, "waiting")
		self.action("cancel_wait", confirm=1, wait_generation=row.wait_generation)
		doc = self.load()
		self.assertFalse(deadlines.recheck_wait(doc))
		self.assertEqual(doc.aufgaben[0].wait_state, "cancelled")
		with self.assertRaises(frappe.ValidationError):
			ProcessEngine.for_instance(doc).validate_completion(doc)

	def test_concurrent_rechecks(self):
		doc = self.fixture(reopen=True)
		self.release(doc.aufgaben[0].wait_generation)
		frappe.db.commit()
		self.ready = 0
		site, sites_path = frappe.local.site, frappe.local.sites_path
		barrier = Barrier(2, timeout=30)

		def compete():
			frappe.init(site=site, sites_path=sites_path)
			try:
				frappe.connect()
				frappe.set_user("Administrator")
				instance = self.load()
				barrier.wait()
				generation = instance.aufgaben[0].wait_generation
				try:
					staged = deadlines.recheck_wait(instance)
				except frappe.QueryDeadlockError:
					# MariaDB can reject the losing snapshot (1020). Retry at
					# the transaction boundary with the original generation.
					frappe.db.rollback()
					instance = self.load()
					staged = deadlines.recheck_wait(instance, expected_generation=generation)
				if staged:
					instance.save()
				frappe.db.commit()
				return staged
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			results = [f.result(timeout=60) for f in [pool.submit(compete) for _ in range(2)]]
		self.assertCountEqual(results, [True, False])
		self.assertEqual(len(json.loads(self.load().aufgaben[0].wait_audit)), 1)

	def test_legacy_and_invalid_successor(self):
		doc = self.fixture(payment=True)
		deadlines.wake(self.name, "check", {"amount": 100})
		doc = self.load()
		doc.payload_set("amount", 0)
		self.assertFalse(deadlines.recheck_wait(doc))
		doc.save()
		self.assertTrue(doc.aufgaben[0].erfuellt)
		self.version.schritte[0].reopen_on_false = 1
		with self.assertRaises(frappe.ValidationError):
			deadlines.validate_definition(self.version)
		self.version.schritte[0].reopen_on_false = 0
		self.version.schritte[1].reopen_on_false = 1
		with self.assertRaises(frappe.ValidationError):
			deadlines.validate_definition(self.version)

	def test_missing_or_changed_evidence(self):
		doc = self.fixture(reopen=True)
		self.release(doc.aufgaben[0].wait_generation)
		frappe.db.commit()
		for value in (None, {}, {"ready": "0"}):
			doc = self.load()
			ProcessPluginRegistry.register_wait_checker(doc.prozess_typ, "check", lambda doc: value)
			deadlines.recheck_wait(doc)
			if value is None:
				doc.save()
			else:
				with self.assertRaises(frappe.ValidationError):
					doc.save()
			frappe.db.rollback()
			self.assertTrue(self.load().aufgaben[0].erfuellt)
		values = iter([{"ready": 0}, {"ready": 1}])
		ProcessPluginRegistry.register_wait_checker(doc.prozess_typ, "check", lambda doc: next(values))
		doc = self.load()
		deadlines.recheck_wait(doc)
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		frappe.db.rollback()
		self.assertTrue(self.load().aufgaben[0].erfuellt)

	def test_stale_dialog_and_creation_deadline(self):
		doc = self.fixture(reopen=True, creation=True)
		row = doc.aufgaben[0]
		original = add_days(today(), 5)
		self.assertEqual(str(row.faellig_am), original)
		self.action("reschedule", due=add_days(today(), 12), wait_generation=row.wait_generation)
		row = self.load().aufgaben[0]
		self.assertEqual(str(row.faellig_am), add_days(today(), 12))
		stale = row.wait_generation
		self.assertEqual(self.release(stale), doc.name)
		doc = self.load()
		self.ready = 0
		deadlines.recheck_wait(doc)
		doc.save()
		generation = doc.aufgaben[0].wait_generation
		for action, values in (("cancel_wait", {"confirm": 1}), ("reschedule", {"due": today()})):
			with self.assertRaises(frappe.ValidationError):
				self.action(action, wait_generation=stale, **values)
			with self.assertRaises(frappe.ValidationError):
				self.action(action, **values)
			current = self.load().aufgaben[0]
			self.assertEqual((current.wait_state, current.wait_generation), ("waiting", generation))
			self.assertEqual(str(current.faellig_am), original)
			todo = frappe.get_doc("ToDo", current.todo)
			self.assertEqual((todo.status, str(todo.date)), ("Open", original))

	def test_reopen_preserves_predecessor_anchor(self):
		doc = self.fixture(reopen=True, relative=True, reference="first")
		for parent in doc.aufgaben[2:]:
			parent.status = "Erledigt"
		doc.save()
		row = doc.aufgaben[0]
		self.assertEqual(str(row.deadline_anchor), today())
		self.action("reschedule", due=add_days(today(), 12), wait_generation=row.wait_generation)
		self.assertEqual(self.release(self.load().aufgaben[0].wait_generation), doc.name)
		self.ready = 0
		doc = self.load()
		with patch.object(deadlines, "getdate", side_effect=lambda d=None: getdate(d or add_days(today(), 1))):
			deadlines.recheck_wait(doc)
			doc.save()
		row = self.load().aufgaben[0]
		self.assertEqual(str(row.deadline_anchor), today())
		self.assertEqual(str(row.faellig_am), add_days(today(), 2))
		self.assertEqual(str(frappe.db.get_value("ToDo", row.todo, "date")), add_days(today(), 2))

	def test_normalized_terminal_references(self):
		self.fixture(reopen=True)
		for table, values in (
			("schritt_io", {"step_key": "finish", "kind": "step_input", "target": "check "}),
			("schritt_io", {"step_key": " check", "kind": "payload_output ", "target": "ready"}),
			("schritt_kanten", {"step_key": "finish", "depends_on_step_key": " check "}),
		):
			ref = self.version.append(table, values)
			with self.assertRaises(frappe.ValidationError):
				deadlines.validate_definition(self.version)
			self.version.remove(ref)
		self.version.schritte[1].parent_step_key = " check "
		with self.assertRaises(frappe.ValidationError):
			deadlines.validate_definition(self.version)

	def test_checkers_on_two_pinned_versions(self):
		first = self.fixture(reopen=True)
		key = duplicate_version(self.version.name)
		self.created.append(("Prozess Version", key))
		version = frappe.get_doc("Prozess Version", key)
		version.schritte[0].step_key = "confirm"
		version.schritt_io[0].step_key = "confirm"
		version.save()
		activate_version(key)
		second = self.insert({"doctype": automatic.INSTANCE, "prozess_typ": first.prozess_typ,
			"prozess_version": key, "orchestrator_backend": "local", "payload_json": first.payload_json})
		second = automatic.start(second.name)
		confirmed = 1
		ProcessPluginRegistry.register_wait_checker(first.prozess_typ, "confirm", lambda doc: {"ready": confirmed})
		for instance, step in ((first, "check"), (second, "confirm")):
			self.assertEqual(deadlines.wake(instance.name, step, {"ready": 1},
				expected_generation=instance.aufgaben[0].wait_generation), instance.name)
		self.ready = 0
		for instance, expected in ((first, "waiting"), (second, "done")):
			doc = automatic._locked(instance.name)
			self.assertTrue(deadlines.recheck_wait(doc))
			doc.save()
			self.assertEqual(doc.aufgaben[0].wait_state, expected)
		confirmed = 0
		doc = automatic._locked(second.name)
		deadlines.recheck_wait(doc)
		doc.save()
		self.assertEqual(doc.aufgaben[0].wait_state, "waiting")

	def worker(self, row):
		# Exercise the actual RQ and Frappe entry points on a separate connection.
		name, row_name, generation = self.job(row)
		job = Job.create("frappe.utils.background_jobs.execute_job", connection=get_redis_conn(),
			kwargs=dict(site=frappe.local.site, method=deadlines._JOB, event=None, job_name=deadlines._JOB,
				user="Guest", is_async=True, kwargs=dict(name=name, row_name=row_name, generation=generation)))
		pool = ThreadPoolExecutor(max_workers=1)
		self.addCleanup(pool.shutdown)
		return pool.submit(job.perform)

	def test_maintenance_lock_wait(self):
		doc = self.fixture()
		frappe.db.commit()
		automatic._locked(doc.name)
		timed_out, released = Event(), Event()
		locked = deadlines._locked
		users = []

		def lock(*args):
			users.append(frappe.session.user)
			frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 1")
			try:
				return locked(*args)
			except frappe.QueryTimeoutError as exc:
				self.assertEqual(exc.__cause__.args[0], 1205)
				timed_out.set()
				raise

		def pause(attempt):
			self.assertTrue(released.wait(10))

		with patch.object(deadlines, "_locked", lock), patch.object(deadlines, "_pause", pause):
			future = self.worker(doc.aufgaben[0])
			try:
				if not timed_out.wait(5):
					future.result(timeout=2)
					self.fail("Expected a lock timeout")
			finally:
				frappe.db.rollback()
				released.set()
			self.assertTrue(future.result(timeout=20))
		self.assertEqual(users, ["Guest", "Guest"])
		self.assertTrue(self.load().aufgaben[0].erfuellt)

	def test_maintenance_snapshot_conflict(self):
		if not frappe.db.sql("SHOW VARIABLES LIKE 'innodb_snapshot_isolation'"):
			self.skipTest("Snapshot isolation unavailable")
		doc = self.fixture()
		frappe.db.commit()
		snapshot, updated = Event(), Event()
		locked = deadlines._locked
		conflicts = []

		def lock(*args):
			if not snapshot.is_set():
				frappe.db.sql("SET SESSION innodb_snapshot_isolation = ON")
				frappe.db.sql("SELECT name FROM `tabProzess Instanz` WHERE name=%s", doc.name)
				snapshot.set()
				self.assertTrue(updated.wait(10))
			try:
				return locked(*args)
			except frappe.QueryDeadlockError as exc:
				conflicts.append(exc.__cause__.args[0])
				raise

		with patch.object(deadlines, "_locked", lock):
			future = self.worker(doc.aufgaben[0])
			try:
				self.assertTrue(snapshot.wait(10))
				frappe.db.set_value(automatic.INSTANCE, doc.name, "modified", frappe.utils.now_datetime())
				frappe.db.commit()
			finally:
				updated.set()
			self.assertTrue(future.result(timeout=20))
		self.assertEqual(conflicts, [1020])

	def test_payment_hook_and_verification_restart(self):
		effects, attempts = [], []

		def hook(doc):
			if doc.aufgaben[0].wait_state != "done":
				return
			attempts.append(frappe.session.user)
			number = len(attempts)
			frappe.db.after_commit.add(lambda: effects.append(("commit", number)))
			frappe.local.job.after_job.add(lambda: effects.append(("job", number)))
			if number == 1:
				frappe.db.set_value("ToDo", doc.aufgaben[0].todo, "status", "Closed")
				raise frappe.QueryDeadlockError(frappe.db.OperationalError(1213, "deadlock"))

		def pause(attempt):
			self.assertEqual(frappe.session.user, "Guest")
			self.assertFalse(effects)
			row = self.load().aufgaben[0]
			self.assertFalse(row.erfuellt)
			self.assertEqual(frappe.db.get_value("ToDo", row.todo, "status"), "Open")

		doc = self.fixture(payment=True, hook=hook)
		doc.payload_set("amount", 100)
		doc.save()
		frappe.db.commit()
		self.queue.reset_mock()
		verify = deadlines._verify_completion

		def check(*args):
			verify(*args)
			if len(attempts) == 2:
				raise frappe.db.OperationalError(1213, "deadlock")

		with patch.object(deadlines, "_verify_completion", check), patch.object(deadlines, "_pause", pause):
			self.assertTrue(self.worker(doc.aufgaben[0]).result(timeout=30))
		self.assertEqual(attempts, ["Administrator"] * 3)
		self.assertEqual(effects, [("commit", 3), ("job", 3)])
		self.queue.assert_called_once()
		self.assertIsNone(self.worker(doc.aufgaben[0]).result(timeout=20))
		self.assertTrue(self.load().aufgaben[0].erfuellt)

	def test_worker_exhaustion_and_sweep(self):
		doc = self.fixture()
		frappe.db.commit()
		self.queue.reset_mock()
		with patch.object(deadlines, "_locked", side_effect=frappe.db.InternalError(1020, "snapshot")) as lock, \
			patch.object(frappe, "log_error"), self.assertRaises(frappe.QueryDeadlockError) as caught:
			self.worker(doc.aufgaben[0]).result(timeout=20)
		self.assertEqual(lock.call_count, 3)
		self.assertEqual(caught.exception.__cause__.args[0], 1020)
		deadlines.sweep()
		self.queue.assert_any_call(*self.job(doc.aufgaben[0]))
		self.assertTrue(self.worker(doc.aufgaben[0]).result(timeout=20))

	def test_worker_rechecks_permission(self):
		doc = self.fixture()
		frappe.db.commit()
		authorize = automatic._authorize
		actors = []

		def check(instance, actor):
			actors.append((actor, frappe.session.user))
			authorize(instance, actor)
			if len(actors) == 1:
				raise frappe.QueryDeadlockError(frappe.db.OperationalError(1020, "snapshot"))
			raise frappe.PermissionError

		with patch.object(automatic, "_authorize", check), patch.object(frappe, "log_error"), \
			self.assertRaises(frappe.PermissionError):
			self.worker(doc.aufgaben[0]).result(timeout=20)
		self.assertEqual(actors, [("Administrator", "Administrator")] * 2)
		self.assertFalse(self.load().aufgaben[0].erfuellt)

	def test_embedded_conflict_preserves_caller(self):
		doc = self.fixture()
		frappe.db.commit()
		effects = []
		frappe.db.set_value("ToDo", doc.aufgaben[0].todo, "description", "caller")
		frappe.db.after_commit.add(lambda: effects.append("caller"))

		def fail(*args):
			frappe.db.after_commit.add(lambda: effects.append("failed"))
			raise frappe.db.OperationalError(1205, "timeout")

		with patch.object(deadlines, "_verify_completion", side_effect=fail) as verify, \
			self.assertRaises(frappe.db.OperationalError):
			deadlines.execute(*self.job(doc.aufgaben[0]))
		verify.assert_called_once()
		self.assertFalse(effects)
		frappe.db.commit()
		self.assertEqual(effects, ["caller"])
		self.assertEqual(frappe.db.get_value("ToDo", doc.aufgaben[0].todo, "description"), "caller")
		self.assertFalse(self.load().aufgaben[0].erfuellt)

	def test_worker_stale_after_conflict(self):
		doc = self.fixture()
		frappe.db.commit()
		retry, changed = Event(), Event()
		locked = deadlines._locked

		def lock(*args):
			if not retry.is_set():
				raise frappe.QueryDeadlockError(frappe.db.OperationalError(1020, "snapshot"))
			return locked(*args)

		def pause(attempt):
			retry.set()
			self.assertTrue(changed.wait(10))

		with patch.object(deadlines, "_locked", lock), patch.object(deadlines, "_pause", pause):
			future = self.worker(doc.aufgaben[0])
			try:
				self.assertTrue(retry.wait(10))
				# Keep it due so only the generation prevents processing.
				self.action("reschedule", due=add_days(today(), -1))
				frappe.db.commit()
			finally:
				changed.set()
			self.assertIsNone(future.result(timeout=20))
		row = self.load().aufgaben[0]
		self.assertGreater(row.wait_generation, doc.aufgaben[0].wait_generation)
		self.assertFalse(row.erfuellt)

	def test_worker_never_retries_business_errors(self):
		doc = self.fixture()
		frappe.db.commit()
		for error in (frappe.ValidationError("1213"), frappe.QueryTimeoutError("1205"),
			frappe.db.OperationalError(9999, "1020")):
			with self.subTest(error=error), patch.object(deadlines, "_locked", side_effect=error) as lock, \
				patch.object(frappe, "log_error"), self.assertRaises(type(error)):
				self.worker(doc.aufgaben[0]).result(timeout=20)
			lock.assert_called_once()

	def test_worker_with_preexisting_work_does_not_restart(self):
		doc = self.fixture()
		frappe.db.commit()
		execute = deadlines.execute
		effects = []

		def before(**kwargs):
			frappe.db.after_commit.add(lambda: effects.append("caller"))
			frappe.db.set_value("ToDo", doc.aufgaben[0].todo, "description", "caller")
			with self.assertRaises(frappe.QueryTimeoutError):
				execute(**kwargs)
			self.assertFalse(effects)
			self.assertEqual(frappe.db.get_value("ToDo", doc.aufgaben[0].todo, "description"), "caller")

		error = frappe.QueryTimeoutError(frappe.db.OperationalError(1205, "timeout"))
		with patch.object(deadlines, "execute", before), patch.object(deadlines, "_locked", side_effect=error) as lock:
			self.worker(doc.aufgaben[0]).result(timeout=20)
		lock.assert_called_once()
		self.assertEqual(effects, ["caller"])

	def test_embedded_transaction_lost(self):
		doc = self.fixture()
		frappe.db.commit()
		effects = []
		todo = doc.aufgaben[0].todo
		frappe.db.set_value("ToDo", todo, "description", "caller")
		frappe.db.after_commit.add(lambda: effects.append("commit"))
		frappe.db.after_rollback.add(lambda: effects.append("rollback"))
		error = frappe.db.OperationalError(1213, "deadlock")

		def victim(*args):
			# Destroy the transaction and savepoint without Frappe's callback cleanup.
			frappe.db.sql("ROLLBACK")
			raise frappe.QueryDeadlockError(error) from error

		with patch.object(deadlines, "_verify_completion", side_effect=victim) as verify, \
			self.assertRaises(frappe.QueryDeadlockError) as caught:
			deadlines.execute(*self.job(doc.aufgaben[0]))
		verify.assert_called_once()
		self.assertIs(caught.exception.__cause__, error)
		self.assertEqual(frappe.db.transaction_writes, 0)
		frappe.db.commit()
		self.assertEqual(effects, ["rollback"])
		self.assertNotEqual(frappe.db.get_value("ToDo", todo, "description"), "caller")

	def test_embedded_realtime_messages(self):
		doc = self.fixture()
		frappe.db.commit()

		def fail(*args):
			frappe.publish_realtime("discard", after_commit=True)
			raise frappe.ValidationError

		for pending in (False, True):
			with self.subTest(pending=pending), patch("frappe.realtime.emit_via_redis") as emit:
				if pending:
					frappe.publish_realtime("before", after_commit=True)
				with patch.object(deadlines, "_verify_completion", fail), self.assertRaises(frappe.ValidationError):
					deadlines.execute(*self.job(doc.aufgaben[0]))
				frappe.publish_realtime("after", after_commit=True)
				frappe.db.commit()
				self.assertEqual([call.args[0] for call in emit.call_args_list],
					["before", "after"] if pending else ["after"])
