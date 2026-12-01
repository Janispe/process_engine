import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime
from rq.timeouts import JobTimeoutException

from . import automatic
from .engine import ProcessEngine, ProcessPluginRegistry
from .task_registry import EmailDraftTaskHandler, PaperlessExportTaskHandler, PythonActionTaskHandler
from .triggers import build_trigger_payload, get_triggers_for_source


class TestAutomaticProcessSteps(FrappeTestCase):
	def setUp(self):
		super().setUp()
		identifier = uuid4().hex[:8]
		self.typ = frappe.get_doc({
			"doctype": "Prozess Typ", "name1": f"auto-{identifier}", "label": "Automatik", "is_active": 1,
			"default_process_type": "Beide",
		}).insert()
		self.version = None
		self.instance = None
		self.added_role = None
		self.created_todos = []
		# Queue callbacks are recorded locally. execute still uses real commits and locks.
		self.jobs = []
		self.enqueue = patch.object(frappe, "enqueue", side_effect=self.capture_job)
		self.enqueue.start()
		self.addCleanup(self.enqueue.stop)
		self.addCleanup(self.clean_data)

	def capture_job(self, method, **kwargs):
		if method == automatic.JOB:
			self.assertTrue(kwargs["enqueue_after_commit"])
			frappe.db.after_commit.add(lambda: self.jobs.append((kwargs["doctype"], kwargs["name"], kwargs["row_name"])))

	def clean_data(self):
		frappe.db.rollback()
		if self.instance:
			frappe.db.delete("Notification Log", {"document_name": self.instance.name})
			frappe.db.delete("Prozess E-Mail Entwurf", {"prozess_instanz": self.instance.name})
			frappe.db.delete("Prozess Aufgabe Datei", {"prozess_name": self.instance.name})
			frappe.db.delete("Prozess Aufgabe", {"parent": self.instance.name})
			frappe.db.delete("ToDo", {"reference_name": self.instance.name, "reference_type": self.instance.doctype})
			frappe.db.delete("Prozess Instanz", {"name": self.instance.name})
		if self.version:
			for field in self.version.meta.get_table_fields():
				frappe.db.delete(field.options, {"parent": self.version.name})
			frappe.db.delete("Prozess Version", {"name": self.version.name})
		for name in self.created_todos:
			frappe.db.delete("ToDo", {"name": name})
		for df in self.typ.meta.get_table_fields():
			frappe.db.delete(df.options, {"parent": self.typ.name})
		frappe.db.delete("Prozess Typ", {"name": self.typ.name})
		if self.added_role:
			frappe.db.delete("Has Role", {"name": self.added_role})
		frappe.db.commit()

	def make_version(self, error=None, *, role=None, task_type="paperless_export", config=None, handler_key=None):
		steps = [
			{"step_key": "derive", "titel": "Datei ableiten", "task_type": "derive",
			 "konfig_json": json.dumps({"source_field": "source_user", "input_doctype": "User",
				"derivations": [{"path": "first_name", "field": "derived_name"}]})},
			{"step_key": "export", "titel": "Export", "task_type": task_type, "automatisch": 1,
			 "standard_verantwortlich_rolle": role,
			 "konfig_json": json.dumps({"dokument_typ_tag": "Test", "file_url_field": "attachment"}),
			 "freigabe_wenn": error or '{"all":[{"field":"payload.derived_name","op":"is_not_empty"}]}'},
			{"step_key": "manual", "titel": "Prüfen", "task_type": "manual_check", "pflicht": 1},
			{"step_key": "hidden", "titel": "Überspringen", "task_type": "manual_check", "pflicht": 1,
			 "sichtbar_wenn": '{"all":[{"field":"payload.missing","op":"is_not_empty"}]}'},
		]
		specs = [
			{"fieldname": "source_user", "label": "Quelle", "fieldtype": "Link", "options": "User"},
			{"fieldname": "attachment", "label": "Datei", "fieldtype": "Data"},
		]
		io = [
			{"step_key": "export", "kind": "payload_input", "target": "derived_name"},
			{"step_key": "manual", "kind": "step_input", "target": "export"},
		]
		if config:
			steps[1]["konfig_json"] = json.dumps(config)
		if handler_key:
			steps[1]["handler_key"] = handler_key
		if task_type == "email_draft":
			steps[1]["konfig_json"] = json.dumps({
				"recipient_field": "recipient", "subject": "Testentwurf", "body": "Entwurf ohne Versand",
			})
			specs.append({"fieldname": "recipient", "label": "Empfänger", "fieldtype": "Data"})
		self.version = frappe.get_doc({
			"doctype": "Prozess Version", "version_key": f"v1-{self.typ.name}", "titel": "Automatik",
			"prozess_typ": self.typ.name, "runtime_doctype": "Prozess Instanz", "is_active": 1,
			"schritte": steps, "payload_field_specs": specs, "schritt_io": io,
		}).insert()
		return self.version

	def make_instance(self, **version_options):
		self.make_version(**version_options)
		self.instance = frappe.get_doc({
			"doctype": "Prozess Instanz", "prozess_typ": self.typ.name, "orchestrator_backend": "local",
			"payload_json": json.dumps({"source_user": "Administrator", "attachment": "/private/files/test.pdf", "recipient": "test@example.org"}),
		}).insert()
		return self.instance

	def task(self, key="export"):
		return next(row for row in self.instance.reload().aufgaben if row.step_key == key)

	def run_export(self):
		automatic.execute(self.instance.doctype, self.instance.name, self.task().name)

	def test_commit_chain_lost_job_and_reopen(self):
		with patch.object(PaperlessExportTaskHandler, "_request_export", return_value={"link": "https://paperless.example/documents/1"}) as export:
			instance = self.make_instance()
			self.assertEqual(self.jobs, [])
			export.assert_not_called()
			frappe.db.commit()
			self.assertEqual(len(self.jobs), 1)
			self.jobs.clear()  # Redis lost the job before any worker could claim it.
			automatic.sweep()
			frappe.db.commit()
			self.assertEqual(len(self.jobs), 1)
			automatic.execute(*self.jobs[0])
			automatic.execute(*self.jobs[0])
			instance.reload().save()
			frappe.db.commit()
			automatic.sweep()
			frappe.db.commit()
			self.assertEqual(export.call_count, 1)
			first_key = self.task().ausfuehrung_key
			self.assertEqual(self.task().status, "Erledigt")
			manual = self.task("manual")
			engine = ProcessEngine.for_instance(instance)
			self.assertEqual(manual.status, "Offen")
			self.assertTrue(engine._is_task_unlocked(instance, manual))
			self.assertFalse(engine._task_visible(instance, self.task("hidden")))
			self.assertFalse(any("Überspringen" in blocker for blocker in engine.validate_completion(instance, raise_exception=False).blockers))
			row = self.task()
			row.status = "Offen"
			instance.save()
			frappe.db.commit()
			self.run_export()
			self.assertEqual(self.task().ausfuehrungsstatus, automatic.DONE)
			self.assertEqual(self.task().status, "Offen")
			self.assertEqual(export.call_count, 1)
			automatic.retry(instance.doctype, instance.name, row.name)
			frappe.db.commit()
			self.run_export()
			self.assertEqual(export.call_count, 2)
			self.assertNotEqual(self.task().ausfuehrung_key, first_key)

	def _committed_change(self, action):
		site, sites_path = frappe.local.site, frappe.local.sites_path

		def change():
			frappe.init(site=site, sites_path=sites_path)
			try:
				frappe.connect()
				frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 3")
				result = action()
				frappe.db.commit()
				return result
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=1) as pool:
			return pool.submit(change).result(timeout=10)

	def test_claim_does_not_dispatch_after_process_release_is_revoked(self):
		instance = self.make_instance()
		frappe.db.commit()
		row = self.task()
		derive = self.task("derive")
		initial_payload = json.loads(instance.payload_json)
		dispatch = automatic._dispatch
		for change in ("condition", "predecessor", "finished"):
			with self.subTest(change=change):
				def revoke():
					claim = frappe.db.get_value(row.doctype, row.name, [
						"ausfuehrungsstatus", "ausfuehrung_dispatch_am",
					], as_dict=True)
					if change == "condition":
						frappe.db.set_value(instance.doctype, instance.name, "payload_json",
							json.dumps(initial_payload | {"derived_name": ""}))
					elif change == "predecessor":
						frappe.db.set_value(derive.doctype, derive.name, "erfuellt", 0)
					else:
						frappe.db.set_value(instance.doctype, instance.name, "status", "Abgeschlossen")
					return claim

				def before_dispatch(*args):
					claim = self._committed_change(revoke)
					self.assertEqual(claim.ausfuehrungsstatus, automatic.RUNNING)
					self.assertIsNone(claim.ausfuehrung_dispatch_am)
					return dispatch(*args)

				with (
					patch.object(automatic, "_dispatch", side_effect=before_dispatch),
					patch.object(PaperlessExportTaskHandler, "_request_export") as export,
				):
					automatic.execute(instance.doctype, instance.name, row.name)
					export.assert_not_called()
				current = self.task()
				self.assertEqual(current.ausfuehrungsstatus, automatic.WAITING)
				self.assertIsNone(current.ausfuehrung_dispatch_am)
				self.assertEqual(current.ausfuehrung_versuche, 0)
				frappe.db.set_value(instance.doctype, instance.name, {
					"payload_json": json.dumps(initial_payload), "status": "Entwurf",
				})
				frappe.db.set_value(derive.doctype, derive.name, "erfuellt", 1)
				frappe.db.commit()

	def test_committed_dispatch_orders_concurrent_edit_and_rejects_stale_result(self):
		instance = self.make_instance()
		frappe.db.commit()
		row = self.task()
		initial_payload = json.loads(instance.payload_json)
		dispatch = automatic._dispatch
		reconciled = {"link": "https://paperless.example/documents/5"}

		def change_input_and_read_dispatch():
			stored = frappe.db.get_value(row.doctype, row.name, [
				"ausfuehrung_dispatch_am", "ausfuehrung_effect_key", "ausfuehrung_input",
			], as_dict=True)
			frappe.db.set_value(instance.doctype, instance.name, "payload_json",
				json.dumps(initial_payload | {"attachment": "/private/files/changed.pdf"}))
			return stored

		def immediately_after_dispatch(*args):
			approved = dispatch(*args)
			stored = self._committed_change(change_input_and_read_dispatch)
			self.assertTrue(stored.ausfuehrung_dispatch_am)
			self.assertEqual(stored.ausfuehrung_effect_key, approved[1].ausfuehrung_effect_key)
			self.assertEqual(stored.ausfuehrung_input, initial_payload["attachment"])
			return approved

		with (
			patch.object(automatic, "_dispatch", side_effect=immediately_after_dispatch),
			patch.object(PaperlessExportTaskHandler, "_request_export", return_value=reconciled) as export,
		):
			automatic.execute(instance.doctype, instance.name, row.name)
			export.assert_called_once()
			self.assertEqual(export.call_args.args[-1], initial_payload["attachment"])
		failed = self.task()
		self.assertEqual(failed.ausfuehrungsstatus, automatic.FAILED)
		self.assertTrue(failed.ausfuehrung_ungeklaert)
		self.assertFalse(failed.result_json)
		self.assertEqual(instance.payload("attachment"), "/private/files/changed.pdf")

		frappe.db.set_value(instance.doctype, instance.name, "payload_json", json.dumps(initial_payload))
		automatic.retry(instance.doctype, instance.name, row.name)
		frappe.db.commit()
		with patch.object(PaperlessExportTaskHandler, "_request_export", return_value=reconciled) as export:
			self.run_export()
			self.assertTrue(export.call_args.kwargs["reconcile_only"])
			self.assertEqual(export.call_args.kwargs["attempt_key"], failed.ausfuehrung_effect_key)
		self.assertEqual(self.task().ausfuehrungsstatus, automatic.DONE)

	def test_attachment_detail_is_locked_until_dispatch_commit(self):
		instance = self.make_instance()
		frappe.db.commit()
		row = self.task()
		detail = frappe.db.get_value("Prozess Aufgabe Datei", {"aufgabe_row_name": row.name}, "name")
		frappe.db.set_value("Prozess Aufgabe Datei", detail, "file_url", "/private/files/approved.pdf")
		frappe.db.commit()
		capture = PaperlessExportTaskHandler.capture_automatic_input
		dispatch = automatic._dispatch

		def change_detail():
			frappe.db.set_value("Prozess Aufgabe Datei", detail, "file_url", "/private/files/new.pdf")

		def prove_capture_lock(handler, *args):
			ready, value = capture(handler, *args)
			if not args[2].ausfuehrung_dispatch_am:
				self.assertEqual(value, "/private/files/approved.pdf")
				with self.assertRaisesRegex(Exception, "(?i)lock wait timeout"):
					self._committed_change(change_detail)
			return ready, value

		def after_dispatch(*args):
			authorized = dispatch(*args)
			self.assertTrue(authorized[1].ausfuehrung_dispatch_am)
			self._committed_change(change_detail)
			return authorized

		with (
			patch.object(automatic, "_dispatch", side_effect=after_dispatch),
			patch.object(PaperlessExportTaskHandler, "capture_automatic_input", prove_capture_lock),
			patch.object(PaperlessExportTaskHandler, "_request_export", return_value={"link": "https://paperless.example/documents/8"}) as export,
		):
			self.run_export()
			export.assert_called_once()
			self.assertEqual(export.call_args.args[-1], "/private/files/approved.pdf")
		failed = self.task()
		self.assertEqual(failed.ausfuehrungsstatus, automatic.FAILED)
		self.assertTrue(failed.ausfuehrung_ungeklaert)
		self.assertEqual(frappe.db.get_value("Prozess Aufgabe Datei", detail, "file_url"), "/private/files/new.pdf")
		self.assertFalse(frappe.db.get_value("Prozess Aufgabe Datei", detail, "paperless_link"))

	def test_email_draft_is_not_persisted_for_a_superseded_recipient(self):
		instance = self.make_instance(task_type="email_draft")
		frappe.db.commit()
		execute = EmailDraftTaskHandler.execute_automatic

		def build_draft_then_change_recipient(handler, *args):
			draft = execute(handler, *args)
			self.assertEqual(draft["recipient"], "test@example.org")

			def change():
				payload = json.loads(frappe.db.get_value(instance.doctype, instance.name, "payload_json"))
				payload["recipient"] = "new@example.org"
				frappe.db.set_value(instance.doctype, instance.name, "payload_json", json.dumps(payload))

			self._committed_change(change)
			return draft

		with patch.object(EmailDraftTaskHandler, "execute_automatic", build_draft_then_change_recipient):
			self.run_export()
		row = self.task()
		self.assertEqual(row.ausfuehrungsstatus, automatic.FAILED)
		self.assertFalse(row.ausfuehrung_ungeklaert)
		self.assertFalse(frappe.db.exists("Prozess E-Mail Entwurf", {"prozess_instanz": instance.name}))
		automatic.retry(instance.doctype, instance.name, row.name)
		frappe.db.commit()
		self.run_export()
		self.assertEqual(self.task().ausfuehrungsstatus, automatic.DONE)
		self.assertEqual(frappe.db.get_value("Prozess E-Mail Entwurf", {"prozess_instanz": instance.name}, "recipient"),
			"new@example.org")

	def test_rq_timeout_only_reconciles_the_original_attempt(self):
		instance = self.make_instance()
		frappe.db.commit()
		with patch.object(PaperlessExportTaskHandler, "_request_export", side_effect=[
			JobTimeoutException("Worker timeout while dispatching"),
			{"link": "https://paperless.example/documents/6"},
		]) as export:
			self.run_export()
			failed = self.task()
			self.assertTrue(failed.ausfuehrung_ungeklaert)
			automatic.retry(instance.doctype, instance.name, failed.name)
			frappe.db.commit()
			self.run_export()
		first, second = [call.kwargs for call in export.call_args_list]
		self.assertFalse(first["reconcile_only"])
		self.assertTrue(second["reconcile_only"])
		self.assertEqual(first["attempt_key"], second["attempt_key"])
		self.assertEqual(first["execution_key"], second["execution_key"])
		self.assertEqual(self.task().ausfuehrungsstatus, automatic.DONE)

	def test_automatic_save_does_not_run_legacy_manual_exports(self):
		instance = self.make_instance()
		frappe.db.set_value(instance.doctype, instance.name, "status", "Abschlusspruefung")
		frappe.db.commit()
		with (
			patch.object(PaperlessExportTaskHandler, "_request_export", return_value={"link": "https://paperless.example/documents/3"}),
			patch.object(ProcessEngine, "trigger_paperless_export_for_files") as manual_exports,
		):
			self.run_export()
			self.assertEqual(self.task().ausfuehrungsstatus, automatic.DONE)
			manual_exports.assert_not_called()

	def test_error_backoff_notification_and_manual_retry(self):
		with (
			patch.object(PaperlessExportTaskHandler, "_request_export", side_effect=ValueError("Testfehler")) as export,
			patch.object(automatic, "_notify", wraps=automatic._notify) as notify,
		):
			instance = self.make_instance(role="System Manager")
			recipients = set(frappe.get_all("Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent"))
			if not recipients:
				# Administrator receives every role implicitly on a fresh Frappe site.
				role = frappe.get_doc({"doctype": "Has Role", "parent": "Administrator", "parenttype": "User",
					"parentfield": "roles", "role": "System Manager"})
				role.db_insert()
				self.added_role = role.name
				recipients = {"Administrator"}
			frappe.db.commit()
			recipients = {user for user in recipients if frappe.db.get_value("User", user, "enabled")}
			self.assertTrue(recipients)
			for attempt in range(1, 4):
				self.run_export()
				row = self.task()
				self.assertEqual(row.ausfuehrungsstatus, automatic.FAILED)
				self.assertFalse(row.erfuellt)
				self.assertEqual(row.status, "Offen")
				self.assertEqual(row.ausfuehrungsfehler, "Testfehler")
				self.assertEqual(row.ausfuehrung_versuche, attempt)
				if attempt < 3:
					self.assertTrue(row.ausfuehrung_faellig)
					notify.assert_not_called()
					frappe.db.set_value(row.doctype, row.name, "ausfuehrung_faellig", now_datetime())
					frappe.db.commit()
			notify.assert_called_once()
			self.assertEqual(set(frappe.get_all("Notification Log", filters={
				"document_name": instance.name, "document_type": instance.doctype,
			}, pluck="for_user")), recipients)
			self.assertFalse(row.ausfuehrung_faellig)
			key = row.ausfuehrung_key
			export.side_effect = None
			export.return_value = {"link": "https://paperless.example/documents/2"}
			automatic.retry(instance.doctype, instance.name, row.name)
			frappe.db.commit()
			self.run_export()
			self.assertEqual(self.task().ausfuehrungsstatus, automatic.DONE)
			self.assertEqual(self.task().ausfuehrung_key, key)

	def test_email_draft_is_saved_without_sending(self):
		instance = self.make_instance(task_type="email_draft")
		frappe.db.commit()
		with patch.object(frappe, "sendmail") as send:
			self.run_export()
			self.run_export()
			send.assert_not_called()
		draft = frappe.get_doc("Prozess E-Mail Entwurf", json.loads(self.task().result_json)["draft"])
		self.assertEqual(draft.prozess_instanz, instance.name)
		self.assertEqual(draft.recipient, "test@example.org")
		self.assertEqual(draft.subject, "Testentwurf")
		self.assertEqual(frappe.db.count(draft.doctype, {"prozess_instanz": instance.name}), 1)

	def test_lease_without_dispatch_blocks_live_worker_but_reclaims_expired_reservation(self):
		instance = self.make_instance()
		frappe.db.commit()
		task = self.task()
		engine, doc, row = automatic._load(instance.doctype, instance.name, task.name, lock=True)
		self.assertTrue(automatic._claim(engine, doc, row))
		frappe.db.commit()
		reservation_key = row.ausfuehrung_effect_key
		with patch.object(PaperlessExportTaskHandler, "_request_export", return_value={"link": "https://paperless.example/documents/7"}) as export:
			self.run_export()
			export.assert_not_called()
			self.assertEqual(self.task().ausfuehrung_effect_key, reservation_key)
			self.assertIsNone(self.task().ausfuehrung_dispatch_am)

			frappe.db.set_value(row.doctype, row.name, "ausfuehrung_ablauf", add_to_date(now_datetime(), minutes=-1))
			frappe.db.commit()
			self.run_export()
			export.assert_called_once()
			self.assertFalse(export.call_args.kwargs["reconcile_only"])
			self.assertNotEqual(export.call_args.kwargs["attempt_key"], reservation_key)
		self.assertEqual(self.task().ausfuehrungsstatus, automatic.DONE)
		self.assertEqual(self.task().ausfuehrung_versuche, 1)

	def test_lease_after_dispatch_blocks_live_worker_and_only_reconciles_after_expiry(self):
		instance = self.make_instance()
		frappe.db.commit()
		task = self.task()
		engine, doc, row = automatic._load(instance.doctype, instance.name, task.name, lock=True)
		self.assertTrue(automatic._claim(engine, doc, row))
		frappe.db.commit()
		approved = automatic._dispatch(instance.doctype, instance.name, row.name, row.ausfuehrung_token, frappe.session.user)
		self.assertTrue(approved[1].ausfuehrung_dispatch_am)
		with patch.object(PaperlessExportTaskHandler, "_request_export", side_effect=automatic.UncertainEffect("Offen")) as export:
			self.run_export()
			export.assert_not_called()
			frappe.db.set_value(row.doctype, row.name, "ausfuehrung_ablauf", add_to_date(now_datetime(), minutes=-1))
			frappe.db.commit()
			self.jobs.clear()
			automatic.sweep()
			frappe.db.commit()
			self.assertEqual(len(self.jobs), 1)
			automatic.execute(*self.jobs[0])
			self.assertTrue(export.call_args.kwargs["reconcile_only"])
			self.assertEqual(export.call_args.kwargs["execution_key"], row.ausfuehrung_key)
			self.assertEqual(export.call_args.kwargs["attempt_key"], row.ausfuehrung_effect_key)
			self.assertEqual(self.task().ausfuehrungsstatus, automatic.FAILED)

	def test_linked_creation_uses_the_checked_result_path(self):
		description = f"Automatic ToDo {self.typ.name}"
		instance = self.make_instance(task_type="create_linked_doc", config={
			"target_doctype": "ToDo", "store_in_payload_field": "linked_result",
			"prefill_mapping": {"description": description},
		})
		frappe.db.commit()
		self.run_export()
		self.run_export()
		self.created_todos = frappe.get_all("ToDo", filters={"description": description}, pluck="name")
		row = self.task()
		self.assertEqual(row.ausfuehrungsstatus, automatic.DONE, row.ausfuehrungsfehler)
		self.assertEqual(self.created_todos, [instance.payload("linked_result")])
		self.assertEqual(json.loads(row.result_json), {"created": self.created_todos[0]})

	def test_registered_python_action_publishes_outputs_once(self):
		calls = []

		class Handler(PythonActionTaskHandler):
			supports_background_execution = True

			def execute_automatic(self, context, doc, row, execution_key, reconcile):
				calls.append((execution_key, reconcile))
				return {"outputs": {"python_result": "erzeugt"}, "result": {"ok": True}}

		with patch.dict(ProcessPluginRegistry._custom_handlers, {"test_auto_python": Handler()}):
			self.typ.append("custom_task_handlers", {"plugin_key": "test_auto_python"})
			self.typ.save()
			instance = self.make_instance(task_type="python_action", handler_key="test_auto_python", config={
				"outputs": [{"fieldname": "python_result", "fieldtype": "Data"}],
			})
			frappe.db.commit()
			self.assertEqual(calls, [])
			self.run_export()
			self.run_export()
			row = self.task()
			self.assertEqual(row.ausfuehrungsstatus, automatic.DONE, row.ausfuehrungsfehler)
			self.assertEqual(calls, [(row.ausfuehrung_key, False)])
			self.assertEqual(instance.payload("python_result"), "erzeugt")

	def test_rejects_automatic_ai_proposal(self):
		with self.assertRaisesRegex(frappe.ValidationError, "KI-Vorschläge und automatische Ausführung"):
			self.make_version(task_type="create_linked_doc", config={
				"target_doctype": "ToDo", "store_in_payload_field": "ai_result", "allow_ai_proposals": True,
			})

	def test_rejects_invalid_version_and_trigger_conditions(self):
		with self.assertRaisesRegex(frappe.ValidationError, "freigabe_wenn"):
			self.make_version(error="{")
		self.typ.append("triggers", {
			"key": "test", "source_doctype": "ToDo", "button_label": "Start", "visibility_when": "{",
		})
		with self.assertRaisesRegex(frappe.ValidationError, "visibility_when"):
			self.typ.save()

	def test_confirmed_remote_failure_allows_new_upload_attempt_with_same_execution_key(self):
		instance = self.make_instance()
		frappe.db.commit()
		with patch.object(PaperlessExportTaskHandler, "_request_export", side_effect=[
			automatic.UncertainEffect("Unklar"),
			automatic.ConfirmedEffectFailure("Abgebrochen"),
			{"link": "https://paperless.example/documents/4"},
		]) as export:
			self.run_export()
			first = self.task()
			self.assertTrue(first.ausfuehrung_ungeklaert)
			automatic.retry(instance.doctype, instance.name, first.name)
			frappe.db.commit()
			self.run_export()
			second = self.task()
			self.assertFalse(second.ausfuehrung_ungeklaert)
			automatic.retry(instance.doctype, instance.name, second.name)
			frappe.db.commit()
			self.run_export()
			self.assertEqual(self.task().ausfuehrungsstatus, automatic.DONE)
			calls = [call.kwargs for call in export.call_args_list]
		self.assertEqual({call["execution_key"] for call in calls}, {first.ausfuehrung_key})
		self.assertEqual(calls[0]["attempt_key"], calls[1]["attempt_key"])
		self.assertNotEqual(calls[1]["attempt_key"], calls[2]["attempt_key"])
		self.assertEqual([call["reconcile_only"] for call in calls], [False, True, False])

	def test_expired_final_reconciliation_stops_at_attempt_limit(self):
		instance = self.make_instance()
		frappe.db.commit()
		row = self.task()
		frappe.db.set_value(row.doctype, row.name, {
			"ausfuehrungsstatus": automatic.RUNNING,
			"ausfuehrung_ungeklaert": 1,
			"ausfuehrung_ablauf": add_to_date(now_datetime(), minutes=-1),
			"ausfuehrung_versuche": automatic.MAX_ATTEMPTS,
		})
		frappe.db.commit()
		with patch.object(PaperlessExportTaskHandler, "_request_export") as export:
			automatic.execute(instance.doctype, instance.name, row.name)
			export.assert_not_called()
		row = self.task()
		self.assertEqual(row.ausfuehrungsstatus, automatic.FAILED)
		self.assertFalse(row.ausfuehrung_faellig)
		self.assertTrue(row.ausfuehrung_ungeklaert)

	def test_database_trigger_checks_source_and_mapped_payload(self):
		key = self.typ.name
		self.typ.append("triggers", {
			"key": key, "source_doctype": "User", "button_label": "Start",
			"input_mapping_json": json.dumps({"enabled": {"kind": "fixed", "value": True}}),
			"visibility_when": json.dumps({"all": [
				{"field": "doc.name", "op": "==", "value": "Administrator"},
				{"field": "payload.enabled", "op": "==", "value": True},
			]}),
		})
		self.typ.save()
		trigger_id = f"User::{key}"
		self.assertIn(trigger_id, {trigger["trigger_id"] for trigger in get_triggers_for_source("User", "Administrator")})
		self.assertTrue(build_trigger_payload(trigger_id, "Administrator")["enabled"])
		self.assertNotIn(trigger_id, {trigger["trigger_id"] for trigger in get_triggers_for_source("User", "Guest")})
		with self.assertRaises(frappe.PermissionError):
			build_trigger_payload(trigger_id, "Guest")

	def test_automatic_steps_are_rejected_on_temporal(self):
		self.make_version()
		with self.assertRaisesRegex(frappe.ValidationError, "Temporal"):
			frappe.get_doc({
				"doctype": "Prozess Instanz", "prozess_typ": self.typ.name, "orchestrator_backend": "temporal",
			}).insert()
