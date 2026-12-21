"""Neutral input contracts for two opt-in creation tasks."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4
from unittest import TestCase

import frappe

from ..doctype.prozess_instanz.prozess_instanz import dispatch_workflow_action, get_task_action_dialog, run_task_action
from . import automatic, linked_create
from .engine import ProcessEngine
from .linked_create import LinkedCreateTask


class TestLinkedCreate(TestCase):
	def task(self, target, fields, fixed):
		return LinkedCreateTask(None, None, {"target_doctype": target}, fields, fixed, {})

	def field(self, kind, **settings):
		return dict(fieldtype=kind, source="manual", proposable=True, reqd=True, length=60,
			label="Input", permlevel=0) | settings

	def test_note_with_fixed_category(self):
		task = self.task("Note", {"title": self.field("Data"), "category": self.field("Data", source="fixed")},
			{"category": "Example"})
		self.assertEqual(task.effective_values({"title": "Sample"}, proposal=True),
			{"title": "Sample", "category": "Example"})
		with self.assertRaises(frappe.ValidationError):
			task.effective_values({"title": "Sample", "category": "Other"}, proposal=True)

	def test_task_with_optional_manual_selection(self):
		task = self.task("ToDo", {"description": self.field("Text Editor"),
			"priority": self.field("Select", options="High\nLow", proposable=False, reqd=False)}, {})
		values = {"description": "Sample", "priority": "Low"}
		self.assertEqual(task.effective_values(values), values)
		with self.assertRaises(frappe.ValidationError):
			task.effective_values(values, proposal=True)
		with self.assertRaises(frappe.ValidationError):
			task.effective_values({"description": "<b>Sample</b>"}, proposal=True)


class TestLinkedExecution(TestCase):
	def setUp(self):
		self.key = "sample_" + uuid4().hex[:12]
		self.user = frappe.session.user
		frappe.set_user("Administrator")
		self.addCleanup(self.cleanup)

	def cleanup(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		try:
			for doctype, filters in (
				("ToDo", {"description": ["in", [self.key, "Prior " + self.key]]}),
				("Print Heading", {"print_heading": self.key}),
				(linked_create.INSTANCE, {"prozess_typ": self.key}),
				("Prozess Version", {"prozess_typ": self.key}),
				("Prozess Typ", {"name": self.key}),
			):
				for name in frappe.get_all(doctype, filters=filters, pluck="name"):
					frappe.delete_doc(doctype, name, force=True)
			frappe.db.commit()
		finally:
			frappe.set_user(self.user)

	def fixture(self, target="ToDo", enabled=True, *, mapped=False, predecessor=False, hidden=False, output_condition=None):
		field = "description" if target == "ToDo" else "print_heading"
		self.values = {field: self.key}
		config = {
			"target_doctype": target, "store_in_payload_field": "created_record",
			"dialog_fields": [{"fieldname": field}],
		}
		if enabled:
			config.update(allow_ai_proposals=1, proposal_fields=[field])
		if mapped:
			config["prefill_mapping"] = {"priority": "{{ payload.priority }}"}
		steps, ports = [], []
		if predecessor:
			steps.append({"step_key": "review", "titel": "Review", "task_type": "manual_check", "pflicht": 1})
			if hidden:
				steps.append({
					"step_key": "optional", "titel": "Optional", "task_type": "manual_check",
					"sichtbar_wenn": json.dumps({"all": [{"field": "payload.priority", "op": "==", "value": "Low"}]}),
				})
				ports.append({"step_key": "optional", "kind": "step_input", "target": "review"})
			ports.append({"step_key": "create", "kind": "step_input", "target": steps[-1]["step_key"]})
		kind = frappe.get_doc({"doctype": "Prozess Typ", "name1": self.key, "label": self.key}).insert()
		version = frappe.get_doc({
			"doctype": "Prozess Version", "version_key": self.key, "titel": self.key,
			"runtime_doctype": linked_create.INSTANCE, "prozess_typ": kind.name, "is_active": 1,
			"schritt_io": ports,
			"payload_field_specs": [{
				"fieldname": "priority", "label": "Priority", "fieldtype": "Select", "options": "High\nMedium\nLow",
			}] if mapped or hidden else [],
			"schritte": steps + [{
				"step_key": "create", "titel": "Create", "task_type": linked_create.ACTION,
				**({output_condition: json.dumps({"all": [{
					"field": "payload.created_record", "op": "is_empty",
				}]})} if output_condition else {}),
				"konfig_json": json.dumps(config),
			}],
		}).insert()
		doc = frappe.get_doc({
			"doctype": linked_create.INSTANCE, "prozess_typ": kind.name,
			"prozess_version": version.name, "orchestrator_backend": "local", "payload_json": json.dumps({"priority": "High"} if mapped or hidden else {}),
		}).insert()
		if predecessor:
			doc.aufgaben[0].verantwortlich = "Administrator"
			doc.save()
			automatic.start(doc.name)
		doc.reload()
		self.instance = doc.name
		self.engine = ProcessEngine.for_instance(doc)
		return doc

	def resolve(self):
		doc = frappe.get_doc(linked_create.INSTANCE, self.instance)
		return linked_create.resolve(doc, doc.aufgaben[0])

	def test_create_heading_and_reject_replay(self):
		self.fixture("Print Heading")
		task = self.resolve()
		with self.assertRaises(linked_create.TaskUnavailable):
			self.engine.execute_linked_create(task, self.values, proposal_context=task.context | {"version": "old"})
		with self.assertRaises(frappe.ValidationError):
			self.engine.execute_linked_create(task, self.values | {"owner": "Guest"})
		with linked_create.request_transaction():
			result = self.engine.execute_linked_create(task, self.values, proposal_context=task.context)
		self.assertEqual(result["created_doctype"], "Print Heading")
		self.assertTrue(frappe.db.exists("Print Heading", self.values))
		with self.assertRaises(linked_create.TaskUnavailable):
			self.engine.execute_linked_create(task, self.values)

	def test_instance_access_is_rechecked(self):
		self.fixture()
		task = self.resolve()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			self.engine.execute_linked_create(task, self.values)
		self.assertFalse(frappe.db.exists("ToDo", self.values))

	def test_manual_paths(self):
		doc = self.fixture()
		payload = {"row_name": doc.aufgaben[0].name, "user_values": self.values}
		payload["dialog_revision"] = get_task_action_dialog(doc.name, payload["row_name"], "create_linked")["dialog_revision"]
		result = self.engine.dispatch_local(doc, linked_create.ACTION, payload)
		self.assertEqual(doc.payload("created_record"), result["meta"]["created_name"])
		with self.assertRaises(frappe.ValidationError):
			self.engine.dispatch_local(doc, linked_create.ACTION, payload)
		self.assertEqual(frappe.db.count("ToDo", self.values), 1)

	def test_stale_manual_dialog(self):
		doc = self.fixture(mapped=True)
		row = doc.aufgaben[0]
		actions = self.engine._get_task_handler(row).runtime_actions(self.engine.config.task_handler_context, doc, row)
		self.assertEqual([action["key"] for action in actions], ["create_linked"])
		dialog = get_task_action_dialog(doc.name, row.name, "create_linked")
		self.assertEqual(next(field["default"] for field in dialog["fields"] if field.get("read_only")), "High")
		doc.payload_set("priority", "Low")
		doc.save()
		for endpoint in ("run_task_action", "dispatch_workflow_action"):
			for extra in [{}, *({"dialog_revision": value} for value in (
				None, "", " ", 1, True, [], {}, "0" * 64, dialog["dialog_revision"],
			))]:
				with self.subTest(endpoint=endpoint, extra=extra):
					payload = {"user_values": self.values, **extra}
					with self.assertRaises(linked_create.TaskUnavailable):
						if endpoint == "run_task_action":
							run_task_action(doc.name, row.name, "create_linked", json.dumps(payload))
						else:
							payload["row_name"] = row.name
							dispatch_workflow_action(doc.name, linked_create.ACTION, json.dumps(payload))
					doc.reload()
					self.assertFalse(frappe.db.exists("ToDo", self.values))
					self.assertFalse(doc.payload("created_record"))
					self.assertFalse(doc.aufgaben[0].result_json)
					self.assertFalse(doc.aufgaben[0].erfuellt)
		payload = {"user_values": self.values}
		payload["dialog_revision"] = get_task_action_dialog(doc.name, row.name, "create_linked")["dialog_revision"]
		run_task_action(doc.name, row.name, "create_linked", json.dumps(payload))
		self.assertEqual(frappe.db.get_value("ToDo", self.values, "priority"), "Low")

	def test_creation_can_satisfy_its_own_empty_output_condition(self):
		self.fixture(output_condition="freigabe_wenn")
		result = self.engine.execute_linked_create(self.resolve(), self.values)
		doc = frappe.get_doc(linked_create.INSTANCE, self.instance)
		self.assertEqual(doc.payload("created_record"), result["created_name"])
		self.assertTrue(doc.aufgaben[0].erfuellt)
		self.assertTrue(self.engine._task_visible(doc, doc.aufgaben[0]))
		self.assertFalse(self.engine._conditions_allow(doc, doc.aufgaben[0]))

	def test_assignment_stays_closed_after_output_changes_start_condition(self):
		doc = self.fixture(output_condition="freigabe_wenn")
		doc.aufgaben[0].verantwortlich = "Administrator"
		doc.save()
		todo = doc.aufgaben[0].todo
		self.assertTrue(todo)
		self.engine.execute_linked_create(self.resolve(), self.values)
		for save_again in (False, True):
			doc.reload()
			if save_again:
				doc.save()
				doc.reload()
			self.assertTrue(doc.aufgaben[0].erfuellt)
			self.assertEqual(doc.aufgaben[0].todo, todo)
			self.assertEqual(frappe.db.get_value("ToDo", todo, "status"), "Closed")

	def test_visibility_can_end_on_creation(self):
		self.check_self_hiding_creation(assigned=False)

	def test_visibility_can_end_on_creation_with_assignment(self):
		self.check_self_hiding_creation(assigned=True)

	def check_self_hiding_creation(self, *, assigned):
		doc = self.fixture(output_condition="sichtbar_wenn")
		if assigned:
			doc.aufgaben[0].verantwortlich = "Administrator"
			doc.save()
		todo = doc.aufgaben[0].todo
		self.assertEqual(bool(todo), assigned)
		self.assertTrue(self.engine._task_visible(doc, doc.aufgaben[0]))
		task = self.resolve()
		result = self.engine.execute_linked_create(task, self.values)
		doc.reload()
		self.assertFalse(self.engine._task_visible(doc, doc.aufgaben[0]))
		doc.save()
		doc.reload()
		row = doc.aufgaben[0]
		self.assertEqual(doc.payload("created_record"), result["created_name"])
		self.assertEqual(json.loads(row.result_json), {"created": result["created_name"]})
		self.assertEqual(row.status, "Erledigt")
		self.assertTrue(row.erfuellt)
		self.assertEqual(row.erfuellt_von, frappe.session.user)
		self.assertTrue(row.erfuellt_am)
		if assigned:
			self.assertEqual(row.todo, todo)
			self.assertEqual(frappe.db.get_value("ToDo", todo, "status"), "Closed")
		with self.assertRaises(frappe.ValidationError):
			self.engine.execute_linked_create(task, self.values)
		self.assertEqual(frappe.db.count("ToDo", self.values), 1)

	def test_reopened_predecessor_during_save(self):
		self.check_reopened_predecessor(hidden=False)

	def test_reopened_ancestor_behind_hidden_step_during_save(self):
		self.check_reopened_predecessor(hidden=True)

	def check_reopened_predecessor(self, *, hidden):
		doc = self.fixture(predecessor=True, hidden=hidden)
		first = doc.aufgaben[0]
		run_task_action(doc.name, first.name, "set_done")
		doc.reload()
		task = linked_create.resolve(doc, doc.aufgaben[-1])
		frappe.db.set_value("ToDo", first.todo, "status", "Open")
		with self.assertRaises(frappe.ValidationError):
			self.engine.execute_linked_create(task, self.values)
		self.assertFalse(frappe.db.exists("ToDo", self.values))
		doc.reload()
		self.assertFalse(doc.payload("created_record"))
		self.assertFalse(doc.aufgaben[-1].erfuellt)
		self.assertEqual(frappe.db.get_value("ToDo", first.todo, "status"), "Open")

	def test_hidden_predecessor_still_requires_visible_ancestors(self):
		doc = self.fixture(predecessor=True, hidden=True)
		first, middle, last = doc.aufgaben
		run_task_action(doc.name, first.name, "set_done")
		doc.reload()
		self.assertFalse(doc.aufgaben[1].erfuellt)
		task = linked_create.resolve(doc, doc.aufgaben[-1])
		self.assertEqual(set(task.context["predecessors"]), {"review"})
		run_task_action(doc.name, first.name, "reopen")
		with self.assertRaises(frappe.ValidationError):
			self.engine.execute_linked_create(task, self.values)
		self.assertFalse(frappe.db.exists("ToDo", self.values))

	def test_standard_path_without_opt_in(self):
		doc = self.fixture(enabled=False)
		self.assertFalse(linked_create.opted_config(doc, doc.aufgaben[0]))
		result = self.engine.dispatch_local(doc, linked_create.ACTION, {
			"row_name": doc.aufgaben[0].name, "user_values": self.values,
		})
		self.assertEqual(doc.payload("created_record"), result["meta"]["created_name"])

	def test_outer_scope_can_undo_successful_execution(self):
		self.fixture()
		task = self.resolve()
		calls = []
		frappe.db.after_commit.add(lambda: calls.append("prior"))
		with self.assertRaises(RuntimeError):
			with linked_create.request_transaction():
				self.engine.execute_linked_create(task, self.values)
				self.assertTrue(frappe.db.exists("ToDo", self.values))
				frappe.db.after_commit.add(lambda: calls.append("discard"))
				raise RuntimeError("outer failure")
		self.assertEqual(calls, [])
		self.assertFalse(frappe.db.exists("ToDo", self.values))
		self.assertEqual(self.resolve().context, task.context)
		frappe.db.commit()
		self.assertEqual(calls, ["prior"])

	def test_recursive_execution_during_save_is_refused(self):
		doc = self.fixture()
		task = self.resolve()
		original = type(doc).save

		def recursive_save(instance, *args, **kwargs):
			with self.assertRaises(linked_create.TaskUnavailable):
				self.engine.execute_linked_create(task, self.values)
			return original(instance, *args, **kwargs)

		with patch.object(type(doc), "save", recursive_save):
			self.engine.execute_linked_create(task, self.values)
		self.assertEqual(frappe.db.count("ToDo", self.values), 1)

	def test_caught_failure_preserves_caller_work(self):
		doc = self.fixture()
		task = self.resolve()
		previous = frappe.get_doc({"doctype": "ToDo", "description": "Prior " + self.key}).insert()
		calls = []
		db = frappe.local.db
		queues = (db.before_commit, db.after_commit, db.before_rollback, db.after_rollback)
		for queue in queues:
			queue.add(lambda: calls.append("prior"))
		before = [tuple(queue._functions) for queue in queues]
		writes = db.transaction_writes
		original = type(doc).save

		def fail(instance, *args, **kwargs):
			self.assertTrue(frappe.db.exists("ToDo", self.values))
			for queue in queues:
				queue.add(lambda: calls.append("unexpected"))
			if stage == "insert":
				raise RuntimeError("after insert")
			result = original(instance, *args, **kwargs)
			self.assertEqual(frappe.db.get_value("Prozess Aufgabe", task.row.name, "status"), "Erledigt")
			if stage == "save":
				raise RuntimeError("after process save")
			with self.assertRaises(frappe.ValidationError):
				frappe.db.commit()
			return result

		for stage in ("insert", "save", "commit"):
			with self.subTest(stage=stage), patch.object(type(doc), "save", fail):
				with self.assertRaises(frappe.ValidationError if stage == "commit" else RuntimeError):
					self.engine.execute_linked_create(task, self.values)
				self.assertFalse(frappe.db.exists("ToDo", self.values))
				self.assertTrue(frappe.db.exists("ToDo", previous.name))
				self.assertEqual(self.resolve().context, task.context)
				self.assertEqual(calls, [])
				self.assertEqual([tuple(queue._functions) for queue in queues], before)
				self.assertEqual(db.transaction_writes, writes)
		frappe.db.rollback()
		self.assertEqual(calls, ["prior", "prior"])

	def test_parallel_creation_from_two_old_snapshots(self):
		self.fixture()
		frappe.db.commit()
		site, path = frappe.local.site, frappe.local.sites_path
		ready = Barrier(2, timeout=30)

		def create():
			frappe.init(site=site, sites_path=path)
			try:
				frappe.connect()
				frappe.set_user("Administrator")
				frappe.db.sql("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
				frappe.db.rollback()
				connection = frappe.db.sql("select connection_id()")[0][0]
				setting = "SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'"
				initial = frappe.db.sql(setting)
				task = self.resolve()
				engine = ProcessEngine.for_instance(task.doc)
				prior = frappe.get_doc({"doctype": "ToDo", "description": "Prior " + self.key}).insert()
				ready.wait()
				try:
					result = engine.execute_linked_create(task, self.values)
				except linked_create.TaskUnavailable:
					self.assertTrue(frappe.db.exists("ToDo", prior.name))
					# The consistent read still sees the pre-commit child row.
					self.assertEqual(self.resolve().row.status, "Offen")
					result = None
				self.assertEqual(frappe.db.sql(setting), initial)
				frappe.db.commit()
				return connection, result
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			results = list(pool.map(lambda _: create(), range(2)))
		self.assertNotEqual(results[0][0], results[1][0])
		created = [result["created_name"] for _, result in results if result]
		self.assertEqual(len(created), 1)
		self.assertEqual(frappe.db.count("ToDo", {"description": "Prior " + self.key}), 2)
		self.assertEqual(frappe.get_all("ToDo", filters=self.values, pluck="name"), created)
		self.assertEqual(frappe.get_doc(linked_create.INSTANCE, self.instance).payload("created_record"), created[0])

	def test_missing_savepoint_cannot_commit_partial_creation(self):
		doc = self.fixture()
		frappe.db.commit()
		db = frappe.local.db
		task = self.resolve()
		effects = []
		db.after_commit.add(lambda: effects.append("commit"))
		db.after_rollback.add(lambda: effects.append("rollback"))
		with patch.object(db, "savepoint", wraps=db.savepoint) as points:
			def lose_point(*args, **kwargs):
				self.assertTrue(db.exists("ToDo", self.values))
				db.release_savepoint(points.call_args_list[0].args[0])
				raise RuntimeError("after insert")

			with patch.object(type(doc), "save", lose_point), self.assertRaisesRegex(RuntimeError, "after insert"):
				self.engine.execute_linked_create(task, self.values)
		db.commit()
		self.assertEqual(effects, ["rollback"])
		self.assertFalse(db.exists("ToDo", self.values))
		self.assertFalse(self.resolve().row.erfuellt)

	def test_failed_full_rollback_disconnects_before_caller_commit(self):
		db = frappe.local.db
		original = db.sql("select connection_id()")[0][0]
		db.before_rollback.add(lambda: self.fail("rollback hook failure"))
		with patch.object(db, "savepoint", wraps=db.savepoint) as points, self.assertRaisesRegex(RuntimeError, "partial"):
			with linked_create.request_transaction():
				frappe.get_doc({"doctype": "ToDo", "description": self.key}).insert()
				db.release_savepoint(points.call_args_list[0].args[0])
				raise RuntimeError("partial")
		db.commit()
		self.assertNotEqual(db.sql("select connection_id()")[0][0], original)
		self.assertFalse(db.exists("ToDo", {"description": self.key}))

	def test_missing_inner_savepoint_uses_outer_boundary(self):
		db = frappe.local.db
		previous = frappe.get_doc({"doctype": "ToDo", "description": "Prior " + self.key}).insert()
		with self.assertRaises(frappe.ValidationError):
			with linked_create.request_transaction():
				with patch.object(db, "savepoint", wraps=db.savepoint) as points, self.assertRaises(RuntimeError):
					with linked_create.request_transaction():
						frappe.get_doc({"doctype": "ToDo", "description": self.key}).insert()
						db.release_savepoint(points.call_args_list[0].args[0])
						raise RuntimeError("partial")
		db.commit()
		self.assertTrue(db.exists("ToDo", previous.name))
		self.assertFalse(db.exists("ToDo", {"description": self.key}))

	def test_release_error_after_recovery_preserves_earlier_writes(self):
		db = frappe.local.db
		previous = frappe.get_doc({"doctype": "ToDo", "description": "Prior " + self.key}).insert()
		with patch.object(db, "release_savepoint", side_effect=RuntimeError("release")), self.assertRaisesRegex(RuntimeError, "partial"):
			with linked_create.request_transaction():
				frappe.get_doc({"doctype": "ToDo", "description": self.key}).insert()
				raise RuntimeError("partial")
		db.commit()
		self.assertTrue(db.exists("ToDo", previous.name))
		self.assertFalse(db.exists("ToDo", {"description": self.key}))

	def test_deadlock_victim_cannot_run_commit_callbacks(self):
		names = [frappe.get_doc({"doctype": "ToDo", "description": self.key}).insert().name for _ in range(2)]
		frappe.db.commit()
		site, path = frappe.local.site, frappe.local.sites_path
		locked = Barrier(2, timeout=30)

		def compete(index):
			frappe.init(site=site, sites_path=path)
			try:
				frappe.connect()
				frappe.set_user("Administrator")
				db = frappe.local.db
				effects = []
				db.after_commit.add(lambda: effects.append("commit"))
				db.after_rollback.add(lambda: effects.append("rollback"))
				try:
					with linked_create.request_transaction():
						db.set_value("ToDo", names[index], "priority", "High")
						locked.wait()
						db.set_value("ToDo", names[1 - index], "priority", "High")
				except frappe.QueryDeadlockError as exc:
					self.assertEqual(exc.__cause__.args[0], 1213)
					self.assertIn("Database transaction already rolled back by the server.", exc.__notes__)
					db.commit()
					return ("victim", effects)
				db.commit()
				return ("winner", effects)
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			results = list(pool.map(compete, range(2)))
		self.assertCountEqual(results, [("victim", ["rollback"]), ("winner", ["commit"])])

	def creation_chain(self, *, visible=False, successor=True, independent=False, enabled=True):
		empty = {"field": "payload.created_record", "op": "is_empty"}
		approved = {"field": "payload.approved", "op": "==", "value": "yes"}
		config = {
			"target_doctype": "ToDo", "store_in_payload_field": "created_record",
			"dialog_fields": [{"fieldname": "description", "fieldtype": "Text Editor"}],
		}
		if enabled:
			config.update(allow_ai_proposals=1, proposal_fields=["description"])
		create = {
			"step_key": "create", "titel": "Create", "task_type": linked_create.ACTION, "pflicht": 1,
			"konfig_json": json.dumps(config),
		}
		if visible:
			create["sichtbar_wenn"] = json.dumps({"all": [empty]})
		else:
			create["freigabe_wenn"] = json.dumps({"all": [empty, approved] if independent else [empty]})
		steps = [{"step_key": "review", "titel": "Review", "task_type": "manual_check", "pflicht": 1}, create]
		ports = [{"step_key": "create", "kind": "step_input", "target": "review"}]
		if successor:
			steps.append({"step_key": "finish", "titel": "Finish", "task_type": "manual_check", "pflicht": 1})
			ports.append({"step_key": "finish", "kind": "step_input", "target": "create"})
		kind = frappe.get_doc({"doctype": "Prozess Typ", "name1": self.key, "label": self.key}).insert()
		version = frappe.get_doc({
			"doctype": "Prozess Version", "version_key": self.key, "titel": self.key,
			"runtime_doctype": linked_create.INSTANCE, "prozess_typ": kind.name, "is_active": 1,
			"schritte": steps, "schritt_io": ports,
			"payload_field_specs": [{"fieldname": "approved", "fieldtype": "Data", "label": "Approved"}],
		}).insert()
		doc = frappe.get_doc({
			"doctype": linked_create.INSTANCE, "prozess_typ": kind.name,
			"prozess_version": version.name, "orchestrator_backend": "local",
			"payload_json": json.dumps({"approved": "yes"}),
		}).insert()
		if enabled:
			doc.aufgaben[1].verantwortlich = "Administrator"
			doc.save()
		automatic.start(doc.name)
		doc.reload()
		self.engine = ProcessEngine.for_instance(doc)
		first, create = doc.aufgaben[:2]
		self.assertFalse(self.engine._is_task_unlocked(doc, create))
		run_task_action(doc.name, first.name, "set_done")
		doc.reload()
		create = doc.aufgaben[1]
		todo = create.todo
		values = {"description": self.key}
		if enabled:
			self.assertTrue(todo)
			dialog = get_task_action_dialog(doc.name, create.name, "create_linked")
			dispatch_workflow_action(doc.name, linked_create.ACTION, json.dumps({
				"row_name": create.name, "user_values": values, "dialog_revision": dialog["dialog_revision"],
			}))
		else:
			dispatch_workflow_action(doc.name, linked_create.ACTION, json.dumps({"row_name": create.name, "user_values": values}))
		doc.reload()
		create = doc.aufgaben[1]
		self.assertTrue(create.pflicht)
		self.assertTrue(create.erfuellt)
		self.assertEqual(create.status, "Erledigt")
		self.assertTrue(doc.payload("created_record"))
		self.assertEqual(self.engine._task_visible(doc, create), not visible)
		if enabled:
			self.assertEqual(create.todo, todo)
			self.assertEqual(frappe.db.get_value("ToDo", todo, "status"), "Closed")
		return doc

	def complete_normally(self, doc):
		self.engine.dispatch_workflow_action(doc.name, "to_review")
		self.engine.dispatch_workflow_action(doc.name, "complete")
		doc.reload()
		self.assertEqual(doc.status, "Abgeschlossen")
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(frappe.db.count("ToDo", {"description": self.key}), 1)

	def test_required_creation_can_complete_without_successor(self):
		self.complete_normally(self.creation_chain(successor=False))

	def test_required_creation_releases_successor(self):
		doc = self.creation_chain()
		last = doc.aufgaben[-1]
		self.assertTrue(last.pflicht)
		self.assertTrue(self.engine._is_task_unlocked(doc, last))
		run_task_action(doc.name, last.name, "set_done")
		self.complete_normally(doc)

	def test_required_self_hiding_creation_releases_successor(self):
		doc = self.creation_chain(visible=True)
		run_task_action(doc.name, doc.aufgaben[-1].name, "set_done")
		self.complete_normally(doc)

	def test_reopened_review_still_blocks_through_completed_creation(self):
		doc = self.creation_chain()
		run_task_action(doc.name, doc.aufgaben[0].name, "reopen")
		doc.reload()
		self.assertFalse(self.engine._is_task_unlocked(doc, doc.aufgaben[-1]))
		with self.assertRaises(frappe.ValidationError):
			run_task_action(doc.name, doc.aufgaben[-1].name, "set_done")
		with self.assertRaises(frappe.ValidationError):
			self.engine.validate_completion(doc)

	def test_independent_release_condition_still_blocks(self):
		doc = self.creation_chain(independent=True)
		doc.payload_set("approved", "no")
		doc.save()
		doc.reload()
		self.assertFalse(self.engine._is_task_unlocked(doc, doc.aufgaben[-1]))
		with self.assertRaises(frappe.ValidationError):
			run_task_action(doc.name, doc.aufgaben[-1].name, "set_done")
		blockers = self.engine.validate_completion(doc, raise_exception=False).blockers
		self.assertTrue(any("Create" in message for message in blockers))

	def test_legacy_creation_keeps_its_live_release_condition(self):
		doc = self.creation_chain(enabled=False)
		self.assertFalse(self.engine._is_task_unlocked(doc, doc.aufgaben[-1]))
		self.assertTrue(self.engine.validate_completion(doc, raise_exception=False).blockers)
