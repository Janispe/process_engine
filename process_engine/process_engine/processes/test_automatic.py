"""Integration tests with real commits and independent database connections."""

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.utils import add_days, add_to_date, now_datetime, today

from . import automatic as jobs
from .engine import ProcessEngine, ProcessPluginRegistry
from .task_registry import PythonActionTaskHandler
from ..doctype.prozess_version.prozess_version import activate_version, duplicate_version


class Checksum(PythonActionTaskHandler):
	supports_background_execution = True

	def declared_inputs(self, config):
		return ["source_text"]

	def declared_outputs(self, config):
		return [{"fieldname": "checksum", "fieldtype": "Data"}]

	def calculate(self, inputs, config):
		return {"checksum": sha256(inputs["source_text"].encode()).hexdigest()}


class ChecksumLength(PythonActionTaskHandler):
	supports_background_execution = True

	def declared_inputs(self, config):
		return ["checksum"]

	def declared_outputs(self, config):
		return [{"fieldname": "checksum_length", "fieldtype": "Int"}]

	def calculate(self, inputs, config):
		return {"checksum_length": len(inputs["checksum"])}


class Average(PythonActionTaskHandler):
	supports_background_execution = True

	def __init__(self, kind):
		self.kind = kind

	def declared_inputs(self, config):
		return ["first_reading", "last_reading"]

	def declared_outputs(self, config):
		return [{"fieldname": "mean_value", "fieldtype": self.kind}]

	def calculate(self, inputs, config):
		return {"mean_value": sum(inputs.values()) / len(inputs)}


class TestAutomatic(TestCase):
	def setUp(self):
		self.original_user = frappe.session.user
		frappe.set_user("Administrator")
		self.created = []
		self.addCleanup(self.cleanup_documents)
		registry = patch.dict(ProcessPluginRegistry._custom_handlers)
		registry.start()
		self.addCleanup(registry.stop)
		queue = patch.object(jobs, "_enqueue")
		self.queue = queue.start()
		self.addCleanup(queue.stop)

	def cleanup_documents(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		try:
			for doctype, name in reversed(self.created):
				if frappe.db.exists(doctype, name):
					frappe.delete_doc(doctype, name, force=True)
			frappe.db.commit()
		finally:
			frappe.set_user(self.original_user)

	def insert(self, data):
		doc = frappe.get_doc(data).insert()
		self.created.append((doc.doctype, doc.name))
		return doc

	def fixture(self, average=False, *, supplied=False, kind="Float", hook=None):
		key = "calc_" + uuid4().hex[:12]
		self.handler = Average(kind) if average else Checksum()
		ProcessPluginRegistry.register_custom_handler(key, self.handler)
		handlers = [{"plugin_key": key}]
		if hook:
			restore = patch.dict(ProcessPluginRegistry._update_hooks)
			restore.start()
			self.addCleanup(restore.stop)
			ProcessPluginRegistry.register_update_hook(key, hook)
			ProcessPluginRegistry.register_custom_handler(key + "_length", ChecksumLength())
			handlers.append({"plugin_key": key + "_length"})
		typ = self.insert({
			"doctype": "Prozess Typ", "name1": key, "label": key, "is_active": 1,
			"default_process_type": "Beide", "custom_task_handlers": handlers,
			"update_hooks": [{"plugin_key": key}] if hook else [],
		})
		step = {
			"step_key": "compute", "titel": "Compute", "task_type": "python_action",
			"handler_key": key, "automatisch": 1, "pflicht": 1, "sichtbar_fuer_prozess_typ": "Beide",
		}
		specs = [
			{"fieldname": field, "fieldtype": kind if average else "Data", "label": field}
			for field in self.handler.declared_inputs({})
		]
		steps, ports = [step], []
		if hook:
			steps.append({**step, "step_key": "length", "titel": "Length", "handler_key": key + "_length"})
		if average:
			step["freigabe_wenn"] = json.dumps({"all": [{"field": "payload.first_reading", "op": ">", "value": 0}]})
			steps.insert(0, {"step_key": "accept", "titel": "Accept", "task_type": "manual_check"})
			ports.append({"step_key": "compute", "kind": "step_input", "target": "accept"})
		version = self.insert({
			"doctype": "Prozess Version", "version_key": key, "titel": key, "prozess_typ": typ.name,
			"runtime_doctype": jobs.INSTANCE, "is_active": 0, "schritte": steps,
			"payload_field_specs": specs, "schritt_io": ports,
		})
		activate_version(version.name)
		payload = {"first_reading": 0, "last_reading": 10} if average else {"source_text": "example"}
		doc = self.insert({
			"doctype": jobs.INSTANCE, "prozess_typ": typ.name, "prozess_version": version.name,
			"payload_json": json.dumps(payload),
			"aufgaben": [{
				"step_key": "compute", "aufgabe": "Compute", "task_type": "python_action",
				"handler_key": key, "pflicht": 0, "status": "Offen",
			}] if supplied else [],
		})
		self.name = doc.name
		self.row_name = next(row.name for row in doc.aufgaben if row.step_key == "compute")
		frappe.db.commit()
		return doc

	def load(self):
		doc = frappe.get_doc(jobs.INSTANCE, self.name)
		return doc, next(row for row in doc.aufgaben if row.name == self.row_name)

	def run_job(self):
		jobs.execute(self.name, self.row_name)
		return self.load()

	def start(self):
		jobs.start(self.name)
		frappe.db.commit()

	def test_only_explicit_committed_start_and_protected_output(self):
		doc = self.fixture()
		self.queue.assert_not_called()
		self.assertFalse(self.run_job()[1].auto_state)
		doc.status = "In Bearbeitung"
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		frappe.db.rollback()
		jobs.start(self.name)
		self.queue.assert_not_called()
		frappe.db.rollback()
		self.queue.assert_not_called()
		self.start()
		self.queue.assert_called_once_with(self.name, self.row_name)
		doc, row = self.load()
		self.assertEqual(doc.started_by, row.auto_actor)
		doc.payload_set("checksum", "forged")
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		frappe.db.rollback()
		doc, row = self.run_job()
		self.assertEqual(row.auto_state, jobs.DONE, row.auto_audit)
		self.assertEqual(doc.payload("checksum"), sha256(b"example").hexdigest())
		self.assertEqual(self.run_job()[1].auto_attempts, 1)

	def test_condition_and_manual_predecessor(self):
		self.fixture(average=True)
		self.start()
		self.queue.assert_not_called()
		doc, row = self.load()
		next(r for r in doc.aufgaben if r.step_key == "accept").status = "Erledigt"
		doc.save()
		frappe.db.commit()
		self.queue.assert_not_called()
		doc.payload_set("first_reading", 4)
		doc.save()
		frappe.db.commit()
		self.queue.assert_called_once_with(self.name, row.name)
		self.assertEqual(self.run_job()[0].payload("mean_value"), 7)

	def race(self, operation):
		site, sites_path = frappe.local.site, frappe.local.sites_path
		barrier = Barrier(2, timeout=30)

		def compete():
			frappe.init(site=site, sites_path=sites_path)
			try:
				frappe.connect()
				frappe.set_user("Administrator")
				connection = frappe.db.sql("select connection_id()")[0][0]
				barrier.wait()
				result = operation()
				frappe.db.commit()
				return connection, result
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			a, b = [future.result(timeout=60) for future in [pool.submit(compete) for _ in range(2)]]
		self.assertNotEqual(a[0], b[0])
		self.assertCountEqual([a[1], b[1]], [True, False])

	def test_concurrent_start_and_claim(self):
		self.fixture()

		def start_once():
			try:
				jobs.start(self.name)
				return True
			except frappe.ValidationError:
				frappe.db.rollback()
				return False

		def claim_once():
			doc = jobs._locked(self.name)
			return bool(jobs._claim(doc, doc.aufgaben[0]))

		self.race(start_once)
		self.queue.assert_called_once()
		self.race(claim_once)
		doc, row = self.load()
		self.assertEqual(row.auto_attempts, 1)
		self.assertEqual(row.auto_state, jobs.RUNNING)
		old_token = row.auto_token
		row.db_set("auto_expires", add_to_date(now_datetime(), minutes=-1))
		frappe.db.commit()
		jobs.sweep()
		self.queue.assert_called_with(self.name, row.name)
		self.assertEqual(self.run_job()[1].auto_state, jobs.DONE)
		self.assertIsNone(jobs._owned(self.name, row.name, old_token)[1])

	def test_queue_recovery_retry_budget_and_explicit_retry(self):
		self.fixture()
		self.start()
		self.queue.reset_mock()
		jobs.sweep()
		self.queue.assert_called_with(self.name, self.row_name)
		with patch.object(self.handler, "calculate", side_effect=RuntimeError):
			for attempt in range(1, jobs.MAX_ATTEMPTS + 1):
				doc, row = self.run_job()
				self.assertEqual(row.auto_attempts, attempt)
				if attempt < jobs.MAX_ATTEMPTS:
					self.assertEqual(self.run_job()[1].auto_attempts, attempt)
					row.db_set("auto_due", add_to_date(now_datetime(), minutes=-1))
					frappe.db.commit()
		self.assertEqual(row.auto_state, jobs.FAILED)
		self.queue.reset_mock()
		jobs.sweep()
		self.queue.assert_not_called()
		jobs.retry(self.name, row.name, "verified")
		frappe.db.commit()
		doc, row = self.run_job()
		self.assertIn("verified", row.auto_audit)
		self.assertEqual(row.auto_state, jobs.DONE)

	def test_invalid_output_and_handler_commit(self):
		self.fixture()
		self.start()
		for effect in (lambda *_: {"foreign": True}, lambda *_: frappe.db.commit()):
			with patch.object(self.handler, "calculate", side_effect=effect):
				doc, row = self.run_job()
			self.assertEqual(row.auto_state, jobs.FAILED)
			self.assertIsNone(doc.payload("foreign"))
			jobs.retry(self.name, row.name, "fixed")
			frappe.db.commit()

	def test_stale_input_does_not_complete(self):
		self.fixture()
		self.start()
		original = jobs._calculate

		def change(*args):
			result = original(*args)
			doc, row = self.load()
			doc.payload_set("source_text", "updated")
			doc.save()
			frappe.db.commit()
			return result

		with patch.object(jobs, "_calculate", side_effect=change):
			doc, row = self.run_job()
		self.assertFalse(row.erfuellt)
		self.assertIsNone(doc.payload("checksum"))
		self.assertEqual(row.auto_state, jobs.WAITING)

	def test_identity_change_and_revocation_before_write(self):
		self.fixture()
		self.start()

		def switch(*args):
			frappe.set_user("Guest")
			return {"checksum": "invalid"}

		with patch.object(self.handler, "calculate", side_effect=switch):
			doc, row = self.run_job()
		self.assertEqual(frappe.session.user, "Administrator")
		self.assertEqual(row.auto_state, jobs.FAILED)
		jobs.retry(self.name, row.name, "checked")
		frappe.db.commit()
		with patch.object(jobs, "_authorize", side_effect=[None, None, frappe.PermissionError]):
			doc, row = self.run_job()
		self.assertIsNone(doc.payload("checksum"))
		self.assertEqual(row.auto_state, jobs.FAILED)

	def test_disabled_starter_and_human_takeover(self):
		self.fixture()
		user = self.insert({
			"doctype": "User", "email": uuid4().hex + "@example.org", "first_name": "Test",
			"send_welcome_email": 0, "roles": [{"role": "System Manager"}],
		})
		frappe.db.commit()
		frappe.set_user(user.name)
		self.start()
		frappe.set_user("Administrator")
		frappe.db.set_value("User", user.name, "enabled", 0)
		frappe.db.commit()
		doc, row = self.run_job()
		self.assertEqual(row.auto_state, jobs.FAILED)
		self.assertEqual(row.auto_actor, user.name)
		with self.assertRaises(frappe.PermissionError):
			jobs.retry(doc.name, row.name, "implicit")
		jobs.retry(doc.name, row.name, "approved", takeover=1)
		frappe.db.commit()
		doc, row = self.run_job()
		self.assertEqual(doc.started_by, user.name)
		self.assertEqual(row.auto_actor, "Administrator")
		self.assertIn(user.name, row.auto_audit)
		self.assertIn("approved", row.auto_audit)
		self.assertEqual(row.auto_state, jobs.DONE)

	def test_marker_and_manual_dispatch_blocked(self):
		doc = self.fixture()
		get_value = frappe.db.get_value

		def marked(doctype, *args, **kwargs):
			if doctype == "Has Role" and args[0].get("role") == "KI-Agent":
				return "marker"
			return get_value(doctype, *args, **kwargs)

		with patch.object(frappe.local.db, "get_value", side_effect=marked):
			with self.assertRaises(frappe.PermissionError):
				jobs.start(self.name)
		self.queue.assert_not_called()
		engine = ProcessEngine.for_instance(doc)
		with self.assertRaises(frappe.PermissionError):
			engine.dispatch_local(doc, "start", actor="Guest")
		with self.assertRaises(frappe.ValidationError):
			engine.dispatch_local(doc, "set_task_status", {"row_name": self.row_name, "status": "Erledigt"})

	def test_definition_requires_opt_in_and_active_flag_is_immutable(self):
		doc = self.fixture()
		version = frappe.get_doc("Prozess Version", doc.prozess_version)
		with patch.object(self.handler, "supports_background_execution", False):
			with self.assertRaises(frappe.ValidationError):
				activate_version(version.name)
		version.schritte[0].automatisch = 0
		with self.assertRaises(frappe.ValidationError):
			version.save()

	def test_write_permission_revoked_on_retry(self):
		self.fixture()
		user = self.insert({
			"doctype": "User", "email": uuid4().hex + "@example.org", "first_name": "Operator",
			"send_welcome_email": 0, "roles": [{"role": "System Manager"}],
		})
		frappe.db.commit()
		frappe.set_user(user.name)
		self.start()
		frappe.set_user("Administrator")
		with patch.object(self.handler, "calculate", side_effect=RuntimeError):
			doc, row = self.run_job()
		self.assertEqual(row.auto_state, jobs.WAITING)
		user.reload()
		user.remove_roles("System Manager")
		row.db_set("auto_due", add_to_date(now_datetime(), minutes=-1))
		frappe.db.commit()
		doc, row = self.run_job()
		self.assertEqual(row.auto_state, jobs.FAILED)
		self.assertEqual(row.auto_actor, user.name)
		self.assertIsNone(doc.payload("checksum"))
		self.assertEqual(frappe.session.user, "Administrator")

	def test_last_abandoned_attempt_is_terminal(self):
		self.fixture()
		self.start()
		for _ in range(jobs.MAX_ATTEMPTS):
			doc = jobs._locked(self.name)
			row = doc.aufgaben[0]
			self.assertTrue(jobs._claim(doc, row))
			row.db_set("auto_expires", add_to_date(now_datetime(), minutes=-1))
			frappe.db.commit()
		doc, row = self.run_job()
		self.assertEqual(row.auto_state, jobs.FAILED)
		self.assertEqual(row.auto_attempts, jobs.MAX_ATTEMPTS)
		self.assertFalse(row.erfuellt)

	def assert_start_rejected(self, name):
		self.queue.reset_mock()
		with self.assertRaisesRegex(frappe.ValidationError, "nicht aktiv oder nicht gültig"):
			jobs.start(name)
		frappe.db.commit()
		self.queue.assert_not_called()
		draft = frappe.get_doc(jobs.INSTANCE, name)
		self.assertEqual(draft.status, "Entwurf")
		self.assertFalse(draft.started_at or draft.started_by)
		self.assertFalse(draft.aufgaben[0].auto_state)

	def test_replaced_version_blocks_draft_but_preserves_running_instance(self):
		running = self.fixture()
		self.start()
		draft = self.insert({
			"doctype": jobs.INSTANCE, "prozess_typ": running.prozess_typ,
			"prozess_version": running.prozess_version, "payload_json": running.payload_json,
		})
		replacement = duplicate_version(running.prozess_version)
		self.created.append(("Prozess Version", replacement))
		activate_version(replacement)
		frappe.db.commit()
		self.assert_start_rejected(draft.name)
		doc, row = self.run_job()
		self.assertEqual(doc.prozess_version, running.prozess_version)
		self.assertEqual(row.auto_state, jobs.DONE)

	def test_start_checks_current_inclusive_date_window(self):
		doc = self.fixture()
		day = today()
		for start, end in ((None, add_days(day, -1)), (add_days(day, 1), None)):
			frappe.db.set_value("Prozess Version", doc.prozess_version, {"gueltig_ab": start, "gueltig_bis": end})
			self.assert_start_rejected(doc.name)
		frappe.db.set_value("Prozess Version", doc.prozess_version, {"gueltig_ab": day, "gueltig_bis": day})
		self.start()
		self.queue.assert_called_once_with(doc.name, self.row_name)

	def test_completed_inputs_are_immutable_but_unrelated_fields_remain_editable(self):
		self.fixture()
		self.start()
		doc, row = self.run_job()
		self.assertEqual(row.auto_state, jobs.DONE)
		for change in ({"source_text": "changed"}, {}):
			doc, row = self.load()
			doc.payload_json = json.dumps({**change, "checksum": doc.payload("checksum")})
			with self.assertRaisesRegex(frappe.ValidationError, "source_text"):
				doc.save()
			frappe.db.rollback()
		doc, row = self.load()
		doc.payload_set("notes", "checked")
		doc.save()
		frappe.db.commit()
		doc, row = self.load()
		self.assertEqual(doc.payload("notes"), "checked")
		self.assertEqual(doc.payload("source_text"), "example")
		self.assertEqual(doc.payload("checksum"), sha256(b"example").hexdigest())
		self.assertTrue(row.erfuellt)

	def test_mandatory_calculation_cannot_be_downgraded_to_complete(self):
		self.fixture(supplied=True)
		self.assertEqual(self.load()[1].pflicht, 1)
		self.start()
		with patch.object(self.handler, "calculate", return_value={}):
			doc, row = self.run_job()
		self.assertEqual(row.auto_state, jobs.FAILED)
		row.pflicht = 0
		doc.save()
		frappe.db.commit()
		doc, row = self.load()
		self.assertEqual(row.pflicht, 1)
		row.pflicht = 0
		doc.status = "Abgeschlossen"
		with self.assertRaisesRegex(frappe.ValidationError, "Pflichtaufgabe"):
			doc.save()
		frappe.db.rollback()
		jobs.retry(self.name, self.row_name, "verified")
		frappe.db.commit()
		doc, row = self.run_job()
		self.assertEqual(row.auto_state, jobs.DONE)
		self.assertFalse(ProcessEngine.for_instance(doc).validate_completion(doc).blockers)

	def test_update_hook_cannot_publish_stale_input(self):
		self.check_hook_rollback("source_text")

	def test_update_hook_cannot_replace_result(self):
		self.check_hook_rollback("checksum")

	def check_hook_rollback(self, field):
		changes = []

		def rewrite_on_completion(doc):
			row = next(r for r in doc.aufgaben if r.step_key == "compute")
			if row.auto_state == jobs.DONE and not changes:
				changes.append(field)
				doc.payload_set(field, "changed by hook")

		self.fixture(hook=rewrite_on_completion)
		self.start()
		self.queue.assert_called_once_with(self.name, self.row_name)
		self.queue.reset_mock()
		doc, row = self.run_job()
		self.assertEqual(changes, [field])
		self.assertEqual(row.auto_state, jobs.FAILED)
		self.assertFalse(row.erfuellt)
		self.assertEqual(doc.payload("source_text"), "example")
		self.assertNotIn("checksum", json.loads(doc.payload_json))
		successor = next(r for r in doc.aufgaben if r.step_key == "length")
		self.assertEqual(successor.auto_state, "Gesperrt")
		self.queue.assert_not_called()

		jobs.retry(self.name, row.name, "verified")
		frappe.db.commit()
		self.queue.reset_mock()
		doc, row = self.run_job()
		self.assertEqual(row.auto_state, jobs.DONE)
		self.assertEqual(doc.payload("checksum"), sha256(b"example").hexdigest())
		self.queue.assert_called_once_with(self.name, successor.name)

	def test_float_round_trip(self):
		self.check_numeric_round_trip("Float")

	def test_currency_round_trip(self):
		self.check_numeric_round_trip("Currency")

	def check_numeric_round_trip(self, kind):
		self.fixture(average=True, kind=kind)
		self.start()
		doc, row = self.load()
		next(r for r in doc.aufgaben if r.step_key == "accept").status = "Erledigt"
		doc.payload_json = json.dumps({"first_reading": 1.0, "last_reading": 13.0})
		doc.save()
		frappe.db.commit()
		doc, row = self.run_job()
		self.assertEqual(row.auto_state, jobs.DONE)
		self.assertIs(type(doc.payload("mean_value")), float)
		# JSON.stringify emits integral numbers without a fractional part.
		payload = {"first_reading": 1, "last_reading": 13, "mean_value": 7, "notes": "edited"}
		doc.payload_json = json.dumps(payload)
		doc.save()
		frappe.db.commit()
		self.assertEqual(json.loads(self.load()[0].payload_json), payload)
		for key in ("first_reading", "mean_value"):
			for value in (None, True, 7.5):
				with self.subTest(key=key, value=value):
					doc, row = self.load()
					changed = payload.copy()
					if value is None:
						del changed[key]
					else:
						changed[key] = value
					doc.payload_json = json.dumps(changed)
					with self.assertRaisesRegex(frappe.ValidationError, key):
						doc.save()
					frappe.db.rollback()

	def test_integer_desk_inputs_reach_automatic_step(self):
		from . import desk, triggers

		draft = self.fixture(average=True, kind="Int")
		typ = frappe.get_doc("Prozess Typ", draft.prozess_typ)
		typ.append("triggers", {
			"source_doctype": "Note", "desk_action": desk.NEW, "button_label": "Compute", "key": typ.name,
			"input_mapping_json": json.dumps({
				"first_reading": {"kind": "fixed", "value": "5"},
				"last_reading": {"kind": "fixed", "value": "9"},
			}),
			"visibility_when": '{"all":[{"field":"payload.first_reading","op":">","value":0}]}',
		})
		typ.save()
		note = self.insert({"doctype": "Note", "title": typ.name, "content": "Sample"})
		button = next(b for b in triggers.get_triggers_for_source("Note", note.name)
			if b["trigger_id"] == "Note::" + typ.name)
		result = desk.execute(button["trigger_id"], note.name, button["revision"], intent=uuid4().hex)
		self.name = result["open"]
		self.created.append((jobs.INSTANCE, self.name))
		doc = frappe.get_doc(jobs.INSTANCE, self.name)
		next(r for r in doc.aufgaben if r.step_key == "accept").status = "Erledigt"
		doc.save()
		row = next(r for r in doc.aufgaben if r.step_key == "compute")
		self.assertEqual(jobs._snapshot(doc, row).values, {"first_reading": 5, "last_reading": 9})
