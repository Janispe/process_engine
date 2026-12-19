"""Synthetic source events with real commits and independent worker connections."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
import frappe.share

from . import EventSourceRef, automatic, deadlines, events
from .engine import get_runtime_config_for_typ
from ..definitions.schema import definition, fields
from ..doctype.prozess_version.prozess_version import activate_version


class TestEvents(TestCase):
	def setUp(self):
		self.user = frappe.session.user
		frappe.set_user("Administrator")
		self.key = "signal_" + uuid4().hex[:12]
		self.created = []
		self.enqueue = events._enqueue
		self.addCleanup(self.cleanup)
		for module in (deadlines, events):
			mock = patch.object(module, "_enqueue")
			self.queue = mock.start()
			if module is deadlines:
				self.wait_queue = self.queue
			self.addCleanup(mock.stop)

	def cleanup(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		try:
			for entry in frappe.get_all(events.OUTBOX, fields=["name", "event_args"]):
				args = json.loads(entry.event_args)
				if entry.name in getattr(self, "receipts", ()) or (args and args[3] == self.key):
					frappe.db.delete(events.OUTBOX, {"name": entry.name})
			if getattr(self, "target", self.key) != self.key:
				for name in frappe.get_all(automatic.INSTANCE, filters={"prozess_typ": self.target},
					pluck="name", order_by="creation desc"):
					frappe.delete_doc(automatic.INSTANCE, name, force=True)
			for name in frappe.get_all(automatic.INSTANCE, filters={"prozess_typ": self.key},
				pluck="name", order_by="creation desc"):
				frappe.delete_doc(automatic.INSTANCE, name, force=True)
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

	def fixture(self, survey=False, reopen=False):
		rows = [
			{"key": self.key, "source_event": "after_insert", "event_action": "start"},
			{"key": self.key + "_desk"},
		]
		if survey:
			rows.append({"key": self.key + "_reply", "source_event": "on_update", "event_action": "wake",
				"wait_step": "reply", "input_mapping_json": '{"received":{"kind":"fixed","value":1}}'})
		else:
			rows.append({"key": self.key + "_amend", "source_event": "on_update",
				"event_action": "follow_up", "previous_type": self.key})
		typ = self.insert({"doctype": "Prozess Typ", "name1": self.key, "label": self.key,
			"is_active": 1, "default_process_type": "Beide",
			"triggers": [dict(row, source_doctype="Note", button_label=row["key"]) for row in rows]})
		data = definition(typ)
		self.assertNotIn("source_event", data["triggers"][1])
		self.assertEqual(definition(frappe.get_doc({"doctype": typ.doctype, **fields(typ.doctype, data)})), data)
		self.assertEqual([t.key for t in get_runtime_config_for_typ(self.key).triggers], [self.key + "_desk"])
		steps = [{"step_key": "inspect", "titel": "Inspection", "task_type": "manual_check", "pflicht": 0}]
		if survey:
			steps = [
				{"step_key": "reply", "reopen_on_false": int(reopen), "titel": "Reply", "task_type": "wait_until", "pflicht": 1,
					"wait_when": '{"all":[{"field":"payload.received","op":"==","value":1}]}'},
				{"step_key": "audit", "titel": "Audit", "task_type": "wait_until", "pflicht": 1,
					"wait_when": '{"all":[{"field":"payload.received","op":"==","value":1}]}'},
			]
		version = self.insert({"doctype": "Prozess Version", "version_key": self.key, "titel": self.key,
			"prozess_typ": self.key, "runtime_doctype": automatic.INSTANCE, "is_active": 0,
			"schritte": steps, "schritt_io": [
				{"step_key": steps[0]["step_key"], "kind": "payload_input", "target": "received"}],
			"payload_field_specs": [
				{"fieldname": "received", "fieldtype": "Int", "label": "Received"}]})
		activate_version(version.name)
		self.source = self.insert({"doctype": "Note", "title": self.key, "content": "Sample"})
		self.queue.assert_not_called()
		frappe.db.commit()
		jobs = {}
		for call in self.queue.call_args_list:
			delivery = call.args[0]
			args = json.loads(frappe.db.get_value(events.OUTBOX, delivery, "event_args"))
			jobs[args[2]] = delivery
		self.start = jobs["after_insert"]
		self.update = jobs["on_update"]
		self.queue.reset_mock()

	def capture(self, method):
		self.queue.reset_mock()
		events.capture(self.source, method)
		frappe.db.commit()
		self.queue.assert_called_once()
		return self.queue.call_args.args[0]

	def test_inspection_race_replay_and_correction(self):
		self.fixture()
		self.assertIsNone(events.execute(self.update))
		frappe.db.commit()
		a, b = self.race(self.start, self.capture("after_insert"))
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.key}), 1)
		doc = automatic._locked(a[1] or b[1])
		doc.status = "Abgeschlossen"
		doc.save()
		frappe.db.commit()
		before = automatic._locked(doc.name).as_dict()
		self.assertIsNone(events.execute(self.capture("after_insert")))
		follow = automatic._locked(events.execute(self.capture("on_update")))
		self.assertEqual(follow.previous_instance, doc.name)
		follow.previous_instance = None
		follow.event_identity = None
		follow.save()
		follow.reload()
		self.assertEqual(follow.previous_instance, doc.name)
		self.assertTrue(follow.event_identity)
		self.assertEqual(before, automatic._locked(doc.name).as_dict())
		self.assertIsNone(events.execute(self.update))
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.key}), 2)

	def test_no_guess_between_completed_inspections(self):
		self.fixture()
		for _ in range(2):
			doc = frappe.get_doc({"doctype": automatic.INSTANCE, "prozess_typ": self.key,
				"quelle_doctype": "Note", "quelle_name": self.source.name, "orchestrator_backend": "local"}).insert()
			doc = automatic.start(doc.name)
			doc.status = "Abgeschlossen"
			doc.save()
		frappe.db.commit()
		self.assertIsNone(events.execute(self.update))
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.key}), 2)

	def test_shipping_confirmation_requires_bound_delivery(self):
		from . import ProcessPluginRegistry, recheck_wait

		self.fixture(survey=True, reopen=True)
		name = events.execute(self.start)
		frappe.db.commit()
		received = 1
		with patch.dict(ProcessPluginRegistry._wait_checkers):
			ProcessPluginRegistry.register_wait_checker(self.key, "reply", lambda doc: {"received": received})
			self.assertIsNone(events.execute(self.update))
			for _ in range(2):
				doc = automatic._locked(name)
				task = next(r for r in doc.aufgaben if r.step_key == "reply")
				self.assertFalse(task.erfuellt)
				received = 1
				self.assertEqual(deadlines.wake(name, "reply", {"received": 1},
					expected_generation=task.wait_generation), name)
				received = 0
				doc = automatic._locked(name)
				self.assertTrue(recheck_wait(doc))
				doc.save()
			received = 1
			self.assertIsNone(events.execute(self.capture("on_update")))
			doc = automatic._locked(name)
			task = next(r for r in doc.aufgaben if r.step_key == "reply")
			self.assertEqual(task.wait_state, "waiting")
			self.assertEqual(deadlines.wake(name, "reply", {"received": 1},
				expected_generation=task.wait_generation), name)
			deadlines.wake(name, "audit", {"received": 1})
			doc = automatic._locked(name)
			doc.status = "Abgeschlossen"
			doc.save()
			received = 0
			self.assertFalse(recheck_wait(doc))
			self.assertTrue(all(r.erfuellt for r in automatic._locked(name).aufgaben))

	def test_survey_reply_targets_only_one_wait(self):
		self.fixture(survey=True)
		name = events.execute(self.start)
		frappe.db.commit()
		for call in list(self.wait_queue.call_args_list):
			deadlines.execute(*call.args)
			frappe.db.commit()
		self.wait_queue.reset_mock()
		before = next(r for r in automatic._locked(name).aufgaben if r.step_key == "audit")
		self.assertIn(before.wait_state, deadlines.OPEN)
		self.assertEqual(events.execute(self.update), name)
		frappe.db.commit()
		self.wait_queue.assert_not_called()
		rows = {r.step_key: r for r in automatic._locked(name).aufgaben}
		self.assertEqual(rows["reply"].wait_state, "done")
		self.assertEqual(rows["audit"].wait_state, before.wait_state)
		self.assertEqual(rows["audit"].wait_generation, before.wait_generation)
		self.assertFalse(rows["audit"].erfuellt)
		self.assertIsNone(events.execute(self.update))

	def test_ambiguous_and_cancelled(self):
		self.fixture(survey=True)
		name = events.execute(self.start)
		other = frappe.get_doc({"doctype": automatic.INSTANCE, "prozess_typ": self.key,
			"quelle_doctype": "Note", "quelle_name": self.source.name, "orchestrator_backend": "local"}).insert()
		automatic.start(other.name)
		self.assertIsNone(events.execute(self.update))
		frappe.delete_doc(automatic.INSTANCE, other.name, force=True)
		row = next(r for r in automatic._locked(name).aufgaben if r.step_key == "reply")
		deadlines.change(name, row.name, "cancel_wait", {"confirm": True})
		self.assertIsNone(events.execute(self.capture("on_update")))
		self.assertEqual(automatic._locked(name).aufgaben[row.idx - 1].wait_state, "cancelled")

	def test_revoke_after_commit_and_rollback(self):
		self.fixture()
		self.source.save()
		frappe.db.rollback()
		self.queue.assert_not_called()
		user = self.insert({"doctype": "User", "email": self.key + "@example.com",
			"first_name": "Reviewer", "send_welcome_email": 0, "user_type": "Website User"})
		frappe.share.add("Note", self.source.name, user.name)
		frappe.set_user(user.name)
		self.assertTrue(self.source.has_permission("read"))
		events.capture(self.source, "after_insert")
		frappe.db.commit()
		self.queue.assert_called_once()
		delivery = self.queue.call_args.args[0]
		args = json.loads(frappe.db.get_value(events.OUTBOX, delivery, "event_args"))
		self.assertEqual(args[-1], user.name)
		frappe.set_user("Administrator")
		frappe.share.remove("Note", self.source.name, user.name)
		frappe.db.commit()
		self.assertFalse(self.source.has_permission("read", user=user.name))
		with patch.object(events, "_one") as lookup:
			with self.assertRaises(frappe.PermissionError):
				events.execute(delivery)
			lookup.assert_not_called()
		self.assertEqual(frappe.session.user, "Administrator")
		self.assertFalse(frappe.db.exists(automatic.INSTANCE, {"prozess_typ": self.key}))

	def test_job_writes_do_not_reenter(self):
		self.fixture()
		original = automatic.start

		def start(name):
			self.source.save()
			return original(name)

		with patch.object(automatic, "start", start):
			events.execute(self.start)
		frappe.db.commit()
		self.queue.assert_not_called()
		self.source.save()
		frappe.db.commit()
		self.queue.assert_called_once()

	def make_user(self, label, role):
		return self.insert({"doctype": "User", "email": label + self.key + "@example.com",
			"first_name": label, "send_welcome_email": 0, "roles": [{"role": role}]}).name

	def make_editor(self):
		role = next(p.role for p in frappe.get_meta("Prozess Typ").permissions
			if p.create and p.write and p.role != "System Manager")
		return self.make_user("Editor", role), role

	def test_only_managers_can_configure_automatic_transfers(self):
		self.fixture()
		editor, editor_role = self.make_editor()
		manager = self.make_user("Manager", "System Manager")
		source = self.insert({"doctype": "Role Profile", "role_profile": self.key,
			"roles": [{"role": editor_role}]})
		frappe.set_user(manager)
		self.assertTrue(source.has_permission("read"))
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.is_active = 0
		typ.triggers[0].source_doctype = source.doctype
		typ.triggers[0].source_event = "on_update"
		typ.save()
		frappe.db.commit()

		frappe.set_user(editor)
		self.assertNotIn("System Manager", frappe.get_roles())
		self.assertTrue(frappe.has_permission(automatic.INSTANCE, "read"))
		self.assertFalse(source.has_permission("read"))
		button = {"source_doctype": source.doctype, "key": self.key + "_extra", "button_label": "Extra"}
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc({"doctype": "Prozess Typ", "name1": self.key + "_new", "label": "New",
				"triggers": [dict(button, source_event="on_update", event_action="start")]}).insert()
		for change in (
			{"input_mapping_json": '{"received":{"kind":"path","path":"name"}}'},
			{"payload_template": '{"received":"{{ src.name }}"}'},
			{"source_event": "after_insert"}, {"visibility_when": '{"any":[]}'},
			{"source_event": "", "event_action": ""},
		):
			typ = frappe.get_doc("Prozess Typ", self.key)
			typ.triggers[0].update(change)
			with self.assertRaises(frappe.PermissionError):
				typ.save()
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.is_active = 1
		with self.assertRaises(frappe.PermissionError):
			typ.save()
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[1].button_label = "Revised"
		typ.append("triggers", button)
		typ.save()
		typ.reload()
		self.assertEqual(typ.triggers[1].button_label, "Revised")

		frappe.set_user(manager)
		typ.is_active = 1
		typ.triggers[0].input_mapping_json = '{"received":{"kind":"fixed","value":7}}'
		typ.save()
		self.queue.reset_mock()
		source.reload()
		source.save()
		frappe.db.commit()
		self.queue.assert_called_once()
		instance = automatic._locked(events.execute(self.queue.call_args.args[0]))
		self.assertEqual(instance.started_by, manager)
		self.assertEqual(automatic._payload(instance), {"received": 7})

	def test_pending_sibling_and_sweep_keep_original_condition(self):
		self.fixture(survey=True)
		name = events.execute(self.start)
		frappe.db.commit()
		audit = next(r for r in automatic._locked(name).aufgaben if r.step_key == "audit")
		job = (name, audit.name, audit.wait_generation)
		self.wait_queue.assert_any_call(*job)
		events.execute(self.update)
		frappe.db.commit()
		self.wait_queue.reset_mock()
		deadlines.sweep()
		self.wait_queue.assert_any_call(*job)
		deadlines.execute(*job)
		frappe.db.commit()
		deadlines.execute(*job)
		current = next(r for r in automatic._locked(name).aufgaben if r.name == audit.name)
		self.assertFalse(current.erfuellt)
		self.assertEqual(current.wait_state, "review")
		self.assertEqual(current.faellig_am, audit.faellig_am)

	def test_redelivered_wake_cannot_switch_instances(self):
		self.fixture(survey=True)
		name = events.execute(self.start)
		self.assertEqual(events.execute(self.update), name)
		deadlines.wake(name, "audit", {"received": 1})
		doc = automatic._locked(name)
		doc.status = "Abgeschlossen"
		doc.save()
		frappe.db.commit()
		other = frappe.get_doc({"doctype": automatic.INSTANCE, "prozess_typ": self.key,
			"quelle_doctype": "Note", "quelle_name": self.source.name, "orchestrator_backend": "local"}).insert()
		automatic.start(other.name)
		frappe.db.commit()
		self.assertIsNone(events.execute(self.update))
		self.assertFalse(any(r.erfuellt for r in automatic._locked(other.name).aufgaben))
		self.assertEqual(events.execute(self.capture("on_update")), other.name)

	def test_broker_failure_does_not_interrupt_commit(self):
		self.fixture()
		self.queue.side_effect = self.enqueue
		with patch.object(frappe, "enqueue", side_effect=[ConnectionError(), None]) as broker:
			source = self.insert({"doctype": "Note", "title": self.key + "_retry", "content": "Sample"})
			frappe.db.commit()
			self.assertEqual(broker.call_count, 2)
			delivery = broker.call_args_list[0].kwargs["delivery"]
		self.assertTrue(frappe.db.exists("Note", source.name))
		self.assertTrue(frappe.db.exists(events.OUTBOX, delivery))
		with patch.object(frappe, "enqueue") as broker:
			events.sweep()
			broker.assert_any_call(events.JOB, delivery=delivery)
		instance = automatic._locked(events.execute(delivery))
		self.assertEqual(instance.quelle_name, source.name)
		frappe.db.commit()
		self.assertFalse(frappe.db.exists(events.OUTBOX, delivery))

	def test_pending_event_survives_desk_edit_but_not_mapping_change(self):
		self.fixture()
		editor, _ = self.make_editor()
		frappe.set_user(editor)
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[1].button_label = "Revised"
		typ.save()
		frappe.db.commit()
		frappe.set_user("Administrator")
		name = events.execute(self.start)
		self.assertTrue(name)
		doc = automatic._locked(name)
		doc.status = "Abgeschlossen"
		doc.save()
		typ.reload()
		typ.triggers[2].input_mapping_json = '{"received":{"kind":"fixed","value":2}}'
		typ.save()
		frappe.db.commit()
		self.assertIsNone(events.execute(self.update))
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.key}), 1)
		self.assertTrue(events.execute(self.capture("on_update")))

	def test_editor_cannot_shadow_active_trigger(self):
		self.fixture()
		editor, _ = self.make_editor()
		frappe.set_user(editor)
		self.assertNotIn("System Manager", frappe.get_roles())
		data = {"doctype": "Prozess Typ", "name1": self.key + "_other", "label": "Other",
			"is_active": 1, "triggers": [{"source_doctype": "Note", "key": " " + self.key,
				"button_label": "Desk"}]}
		with self.assertRaisesRegex(frappe.ValidationError, "Doppelter Trigger"):
			frappe.get_doc(data).insert()
		other = self.insert(dict(data, is_active=0))
		other.is_active = 1
		with self.assertRaisesRegex(frappe.ValidationError, "Doppelter Trigger"):
			other.save()
		frappe.db.commit()
		frappe.set_user("Administrator")
		self.assertTrue(events.execute(self.start))

	def test_direct_button_save_cannot_shadow_sibling_event(self):
		self.fixture()
		editor, _ = self.make_editor()
		frappe.set_user(editor)
		typ = frappe.get_doc("Prozess Typ", self.key)
		button = typ.triggers[1]
		original = button.key
		button.key = typ.triggers[0].key
		with self.assertRaisesRegex(frappe.ValidationError, "Trigger-Schlüssel"):
			button.save()
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value(events.TRIGGER, button.name, "key"), original)
		frappe.set_user("Administrator")
		self.assertTrue(events.execute(self.start))

	def repeat(self, separate=False):
		from . import ProcessPluginRegistry

		self.fixture()
		self.root = events.execute(self.start)
		self.close_instance(self.root)
		self.cause = None
		self.receipts = set()
		registry = patch.dict(ProcessPluginRegistry._event_causes)
		registry.start()
		self.addCleanup(registry.stop)
		ProcessPluginRegistry.register_event_cause(self.key, lambda doc, method: self.cause)
		typ = frappe.get_doc("Prozess Typ", self.key)
		if separate:
			# A publication revision has a separate approval workflow.
			original = typ.triggers.pop()
			typ.save()
			typ = self.insert({"doctype": "Prozess Typ", "name1": self.key + "_approval",
				"label": "Approval", "is_active": 1, "default_process_type": "Beide"})
			typ.append("triggers", {"key": original.key, "source_doctype": "Note", "button_label": "Revise",
				"source_event": "on_update", "event_action": "follow_up", "previous_type": self.key})
			version = self.insert({"doctype": "Prozess Version", "version_key": typ.name, "titel": "Approval",
				"prozess_typ": typ.name, "runtime_doctype": automatic.INSTANCE, "is_active": 0,
				"schritt_io": [{"step_key": "approve", "kind": "payload_input", "target": "revision"}],
				"payload_field_specs": [{"fieldname": "revision", "fieldtype": "Data", "label": "Revision"}],
				"schritte": [{"step_key": "approve", "titel": "Approve", "task_type": "manual_check", "pflicht": 0}]})
			activate_version(version.name)
		typ.triggers[-1].event_cause_key = self.key
		typ.save()
		self.target = typ.name
		data = definition(typ)
		self.assertEqual(data["triggers"][-1]["event_cause_key"], self.key)
		self.assertEqual(definition(frappe.get_doc({"doctype": typ.doctype, **fields(typ.doctype, data)})), data)
		frappe.db.commit()

	def close_instance(self, name):
		doc = automatic._locked(name)
		doc.status = "Abgeschlossen"
		doc.save()
		frappe.db.commit()

	def signal(self, cause, queued=True):
		from .recurrence import digest

		self.queue.reset_mock()
		self.cause = cause
		self.receipts.add("repeat-" + digest("Note", self.source.name, self.target, cause))
		self.source.save()
		frappe.db.commit()
		if queued:
			self.queue.assert_called_once()
			return self.queue.call_args.args[0]
		self.queue.assert_not_called()

	def test_equipment_reinspection(self):
		self.repeat()
		self.signal(None, False)
		self.cause = "measurement-1"
		self.source.save()
		frappe.db.rollback()
		self.source.reload()
		self.queue.assert_not_called()
		first = self.signal("measurement-1")
		stale = self.signal("measurement-2")
		self.queue.reset_mock()
		events.sweep()
		self.queue.assert_any_call(first)
		a = events.execute(first)
		frappe.db.commit()
		self.signal("measurement-3", False)
		self.close_instance(a)
		self.signal("measurement-3", False)
		self.signal("measurement-1", False)
		self.assertIsNone(events.execute(first))
		self.assertIsNone(events.execute(stale))
		b = events.execute(self.signal("measurement-4"))
		self.assertEqual(automatic._locked(b).previous_instance, a)
		self.assertEqual(automatic._locked(a).previous_instance, self.root)
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.key}), 3)

	def test_publication_revisions(self):
		self.repeat(separate=True)
		a = events.execute(self.signal("revision-2"))
		self.close_instance(a)
		b = events.execute(self.signal("revision-3"))
		self.assertEqual(automatic._locked(b).previous_instance, a)
		self.assertEqual(automatic._locked(a).previous_instance, self.root)
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.target}), 2)

	def test_competing_follow_up_rules(self):
		self.repeat()
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.append("triggers", {"key": self.key + "_other", "source_doctype": "Note",
			"source_event": "on_submit", "event_action": "follow_up", "previous_type": self.key,
			"button_label": "Review", "event_cause_key": self.key})
		typ.save()
		first = self.signal("one")
		self.cause = "two"
		second = self.capture("on_submit")
		self.receipts.add(second)
		self.race(first, second)
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.key}), 2)

	def test_invalid_provider_and_changed_binding(self):
		self.repeat()
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[-1].event_cause_key = "unregistered.module.path"
		with self.assertRaises(frappe.ValidationError):
			typ.save()
		pending = self.signal("change")
		frappe.db.set_value(automatic.INSTANCE, self.root, "status", "In Bearbeitung")
		frappe.db.commit()
		self.assertIsNone(events.execute(pending))
		self.close_instance(self.root)
		frappe.db.set_value(automatic.INSTANCE, self.root, "previous_instance", self.root)
		self.signal("cycle", False)

	def test_repeated_delivery_permissions_and_rule_change(self):
		self.repeat()
		pending = self.signal("denied")
		entry = frappe.get_doc(events.OUTBOX, pending)
		entry.event_args = "[]"
		with self.assertRaises(frappe.PermissionError):
			entry.save()
		cls = type(automatic._locked(self.root))
		with patch.object(cls, "check_permission", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				events.execute(pending)
			self.cause = "blocked"
			with self.assertRaises(frappe.PermissionError):
				events.capture(self.source, "on_update")
		self.assertIsNone(events.execute(pending))
		self.signal("denied", False)
		pending = self.signal("changed")
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[-1].event_cause_key = ""
		typ.save()
		frappe.db.commit()
		self.assertIsNone(events.execute(pending))
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.key}), 1)

	def test_repeated_ambiguous_source_and_changed_payload(self):
		self.repeat()
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[-1].payload_template = '{"received": {{ 1 if src.content == "Sample" else 0 }}}'
		typ.save()
		pending = self.signal("before")
		frappe.db.set_value("Note", self.source.name, "content", "Revised")
		frappe.db.commit()
		self.assertIsNone(events.execute(pending))
		self.source.reload()
		other = frappe.get_doc({"doctype": automatic.INSTANCE, "prozess_typ": self.key,
			"quelle_doctype": "Note", "quelle_name": self.source.name, "orchestrator_backend": "local"}).insert()
		self.close_instance(automatic.start(other.name).name)
		self.signal("ambiguous", False)

	def test_hidden_occurrence_during_open_follow_up_is_consumed(self):
		self.repeat()
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[-1].visibility_when = '{"all":[{"field":"doc.content","op":"==","value":"Sample"}]}'
		typ.save()
		first = events.execute(self.signal("initial"))
		frappe.db.commit()
		self.source.content = "Hidden"
		self.signal("hidden", False)
		self.close_instance(first)
		self.source.content = "Sample"
		self.signal("hidden", False)
		self.assertTrue(events.execute(self.signal("fresh")))

	def test_exclusive_rules_share_one_occurrence_in_either_order(self):
		self.repeat()
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[-1].visibility_when = '{"all":[{"field":"doc.content","op":"==","value":"Sample"}]}'
		typ.append("triggers", {"key": self.key + "_other", "source_doctype": "Note",
			"source_event": "on_update", "event_action": "follow_up", "previous_type": self.key,
			"button_label": "Review", "event_cause_key": self.key,
			"visibility_when": '{"all":[{"field":"doc.content","op":"!=","value":"Sample"}]}'})
		typ.save()
		reserve = events._reserve
		for reverse in (False, True):
			def ordered(doc, method, candidates):
				reserve(doc, method, sorted(candidates, key=lambda pair: pair[0].key, reverse=reverse))

			with patch.object(events, "_reserve", ordered):
				pending = self.signal(f"exclusive-{reverse}")
			self.close_instance(events.execute(pending))

	def test_known_cause_skips_current_predecessor_permissions(self):
		self.repeat()
		self.close_instance(events.execute(self.signal("known")))
		cls = type(automatic._locked(self.root))
		with patch.object(cls, "check_permission", side_effect=frappe.PermissionError):
			with patch.object(events, "_eligible_payload") as payload:
				self.signal("known", False)
				payload.assert_not_called()
			self.cause = "new"
			with self.assertRaises(frappe.PermissionError):
				events.capture(self.source, "on_update")

	def test_independent_sources_reserve_concurrently(self):
		self.repeat()
		second = self.insert({"doctype": "Note", "title": self.key + "_second", "content": "Sample"})
		frappe.db.commit()
		self.close_instance(events.execute(self.queue.call_args.args[0]))
		self.queue.reset_mock()
		self.cause = "shared"
		def save(name):
			return frappe.get_doc("Note", name).save().name

		self.race(self.source.name, second.name, operation=save, successes=2)
		self.assertEqual(self.queue.call_count, 2)
		self.receipts.update(call.args[0] for call in self.queue.call_args_list)
		self.assertEqual(len(self.receipts), 2)

	def test_duplicate_delivery_cannot_retry_failed_dispatch(self):
		self.repeat()
		pending = self.signal("failure")

		def deliver(name):
			try:
				return events.execute(name)
			except frappe.PermissionError:
				return "denied"

		with patch.object(events, "_dispatch", side_effect=frappe.PermissionError) as dispatch:
			self.race(pending, pending, operation=deliver)
			dispatch.assert_called_once()
		self.assertEqual(frappe.db.get_value(events.OUTBOX, pending, ["failed", "consumed"]), (1, 1))

	def race(self, first, second, operation=events.execute, successes=1):
		site, sites_path = frappe.local.site, frappe.local.sites_path
		barrier = Barrier(2, timeout=30)

		def compete(delivery):
			frappe.init(site=site, sites_path=sites_path)
			try:
				frappe.connect()
				connection = frappe.db.sql("select connection_id()")[0][0]
				barrier.wait()
				result = operation(delivery)
				frappe.db.commit()
				return connection, result
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			a, b = [f.result(timeout=60) for f in [pool.submit(compete, job) for job in (first, second)]]
		self.assertNotEqual(a[0], b[0])
		self.assertEqual(sum(bool(x) for x in (a[1], b[1])), successes)
		return a, b

	def routed(self, wake=False):
		from . import ProcessPluginRegistry

		self.fixture(survey=wake)
		self.root = events.execute(self.start)
		if not wake:
			self.close_instance(self.root)
		self.receipts = set()
		self.links = [EventSourceRef(self.source.name, "line-1")]
		self.cause = None
		self.proof = True
		self.signal_doc = self.insert({"doctype": "ToDo", "description": "Review", "status": "Open"})
		for registry in (ProcessPluginRegistry._event_causes, ProcessPluginRegistry._event_sources):
			mock = patch.dict(registry)
			mock.start()
			self.addCleanup(mock.stop)

		def verify(doc, method, cause, ref, source):
			if self.proof == "outage":
				raise RuntimeError("Unavailable")
			return (self.proof and doc.name == self.signal_doc.name and ref in self.links
				and source.name == ref.name)

		ProcessPluginRegistry.register_event_cause(self.key, lambda doc, method: self.cause)
		ProcessPluginRegistry.register_event_source(self.key, trigger_doctype="ToDo", source_doctype="Note",
			resolve=lambda doc, method, cause: self.links, verify=verify, version="1")
		typ = frappe.get_doc("Prozess Typ", self.key)
		row = typ.triggers[-1]
		row.source_doctype = "ToDo"
		row.event_source_key = row.event_cause_key = self.key
		typ.save()
		data = definition(typ)
		self.assertEqual(data["triggers"][-1]["event_source_key"], self.key)
		self.assertEqual(definition(frappe.get_doc({"doctype": typ.doctype, **fields(typ.doctype, data)})), data)
		frappe.db.commit()

	def route(self, cause, count=1, rollback=False):
		from .recurrence import digest

		self.queue.reset_mock()
		self.cause = cause
		for ref in self.links:
			self.receipts.add("repeat-" + digest("route-v1", "ToDo", self.signal_doc.name,
				"Note", ref.name, self.key, cause))
		events.capture(self.signal_doc, "on_update")
		self.queue.assert_not_called()
		if rollback:
			frappe.db.rollback()
		else:
			frappe.db.commit()
		self.assertEqual(self.queue.call_count, count)
		return [call.args[0] for call in self.queue.call_args_list]

	def test_equipment_report_repeated_checks(self):
		self.routed()
		self.route("inspection", 0, rollback=True)
		self.links *= 2
		first, = self.route("inspection")
		delayed, = self.route("late")
		self.cause = "inspection"
		a, b = self.race(first, first)
		child = a[1] or b[1]
		self.assertEqual(automatic._locked(child).previous_instance, self.root)
		self.route("while-open", 0)
		self.close_instance(child)
		self.route("while-open", 0)
		self.route("inspection", 0)
		self.cause = "late"
		self.assertIsNone(events.execute(delayed))
		for cause in ("new", "another"):
			job, = self.route(cause)
			next_child = events.execute(job)
			self.assertEqual(automatic._locked(next_child).previous_instance, child)
			self.close_instance(next_child)
			child = next_child
		self.route("outage", 0, rollback=True)
		job, = self.route("outage")
		self.proof = "outage"
		self.assertIsNone(events.execute(job))
		self.assertEqual(frappe.db.get_value(events.OUTBOX, job, ["consumed", "failed"]), (0, 0))
		self.proof = True
		self.queue.reset_mock()
		events.sweep()
		self.queue.assert_any_call(job)
		self.assertTrue(events.execute(job))
		self.route("outage", 0)

	def test_shipment_confirmation_wait_binding(self):
		self.routed(wake=True)
		self.route("confirmed", 0, rollback=True)
		first, = self.route("confirmed")
		second, = self.route("second")
		delayed, = self.route("late")
		self.cause = "confirmed"
		self.race(first, first)
		self.cause = "second"
		self.assertIsNone(events.execute(second))
		deadlines.wake(self.root, "audit", {"received": 1})
		self.close_instance(self.root)
		other = self.new_route_instance(self.source)
		frappe.db.commit()
		self.cause = "late"
		self.assertIsNone(events.execute(delayed))
		self.route("confirmed", 0)
		self.route("second", 0)
		self.assertFalse(any(r.erfuellt for r in automatic._locked(other).aufgaben))
		job, = self.route("lost")
		self.links.clear()
		self.assertIsNone(events.execute(job))
		self.route("absent", 0)
		self.links = [EventSourceRef(
			self.source.name, "line-2")]
		job, = self.route("current")
		self.assertEqual(events.execute(job), other)

	def new_route_instance(self, source):
		doc = frappe.get_doc({"doctype": automatic.INSTANCE, "prozess_typ": self.key,
			"quelle_doctype": "Note", "quelle_name": source.name, "orchestrator_backend": "local"}).insert()
		return automatic.start(doc.name).name

	def routed_targets(self, wake):

		self.routed(wake)
		other = self.insert({"doctype": "Note", "title": self.key + "_other", "content": "Sample"})
		second = self.new_route_instance(other)
		if not wake:
			self.close_instance(second)
		frappe.db.commit()
		self.links += [self.links[0], EventSourceRef(other.name, "line-2")]
		self.proof = False
		self.route("ineligible", 0)
		self.proof = True
		self.route("ineligible", 0)
		a, b = self.route("both", 2)
		self.assertTrue(events.execute(a))
		self.assertTrue(events.execute(b))
		frappe.db.commit()
		self.route("both", 0)

	def test_equipment_report_multiple_assets(self):
		self.routed_targets(False)

	def test_shipment_confirmation_multiple_orders(self):
		self.routed_targets(True)

	def test_legacy_rule_digest(self):
		from hashlib import sha256

		for cause in ("", "existing"):
			values = ["key", "Note", "on_update", "follow_up", "", "root"]
			if cause:
				values.append(cause)
			row = frappe._dict(key="key", source_doctype="Note", source_event="on_update",
				event_action="follow_up", previous_type="root", event_cause_key=cause)
			self.assertEqual(events.rule_digest(row), sha256(json.dumps(values + ["", "", ""]).encode()).hexdigest())

	def mixed_permissions(self, wake):
		self.routed(wake)
		other = self.insert({"doctype": "Note", "title": self.key + "_private", "content": "Private"})
		second = self.new_route_instance(other)
		if not wake:
			self.close_instance(second)
		self.links.append(EventSourceRef(other.name, "line-2"))
		user, _ = self.make_editor()
		for doc in (self.source, self.signal_doc):
			frappe.share.add(doc.doctype, doc.name, user)
		frappe.db.commit()
		frappe.set_user(user)
		try:
			self.assertFalse(other.has_permission("read"))
			job, = self.route("mixed")
			revoked, = self.route("revoked")
		finally:
			frappe.set_user("Administrator")
		frappe.share.remove("Note", self.source.name, user)
		frappe.db.commit()
		self.assertIsNone(events.execute(revoked))
		frappe.share.add("Note", self.source.name, user)
		frappe.db.commit()
		self.assertIsNone(events.execute(revoked))
		self.cause = "mixed"
		self.assertTrue(events.execute(job))
		frappe.db.commit()
		self.route("mixed", 0)

	def test_equipment_mixed_permissions(self):
		self.mixed_permissions(False)

	def test_shipment_mixed_permissions(self):
		self.mixed_permissions(True)

	def test_unverified_or_changed_route(self):
		self.routed()
		self.links.append(EventSourceRef("unrelated", "line-1"))
		self.route("conflict", 0)
		self.links.pop()
		job, = self.route("old")
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[-1].event_source_key = "unregistered.module.function"
		with self.assertRaises(frappe.ValidationError):
			typ.save()
		typ.reload()
		typ.triggers[-1].payload_template = '{"received":1}'
		typ.save()
		frappe.db.commit()
		self.assertIsNone(events.execute(job))

	def test_wait_generation_and_adapter_version(self):
		from dataclasses import replace
		from . import ProcessPluginRegistry

		self.routed(wake=True)
		old, = self.route("generation")
		task = next(r for r in automatic._locked(self.root).aufgaben if r.step_key == "reply")
		frappe.db.set_value(task.doctype, task.name, "wait_generation", task.wait_generation + 1)
		frappe.db.commit()
		self.assertIsNone(events.execute(old))
		job, = self.route("version")
		registry = ProcessPluginRegistry._event_sources
		registry[self.key] = replace(registry[self.key], version="2")
		self.assertIsNone(events.execute(job))
		self.assertFalse(any(r.erfuellt for r in automatic._locked(self.root).aufgaben))

	def test_persisted_reference_required_after_commit(self):
		from . import ProcessPluginRegistry

		self.routed()

		def resolve(doc, method, cause):
			if doc.reference_type == "Note" and doc.reference_name:
				yield EventSourceRef(doc.reference_name, doc.name)

		def verify(doc, method, cause, ref, source):
			return ref in resolve(doc, method, cause) and source.name == ref.name

		key = self.key + "_stored"
		ProcessPluginRegistry.register_event_source(key, trigger_doctype="ToDo",
			source_doctype="Note", resolve=resolve, verify=verify, version="1")
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[-1].event_source_key = key
		typ.save()
		self.signal_doc.reference_type = "Note"
		self.signal_doc.reference_name = self.source.name
		self.cause = "withdrawn"
		self.queue.reset_mock()
		self.signal_doc.save()
		frappe.db.commit()
		self.queue.assert_called_once()
		job = self.queue.call_args.args[0]
		self.receipts.add(job)
		frappe.db.set_value("ToDo", self.signal_doc.name, "reference_name", None, update_modified=False)
		frappe.db.commit()
		self.assertIsNone(events.execute(job))
		self.signal_doc.reload()
		self.signal_doc.reference_name = self.source.name
		self.cause = "restored"
		self.queue.reset_mock()
		self.signal_doc.save()
		frappe.db.commit()
		self.queue.assert_called_once()
		current = self.queue.call_args.args[0]
		self.receipts.add(current)
		self.assertEqual(automatic._locked(events.execute(current)).previous_instance, self.root)

	def test_routed_job_survives_sibling_desk_change(self):
		self.routed()
		job, = self.route("desk")
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[1].button_label = "Revised"
		typ.save()
		frappe.db.commit()
		self.assertTrue(events.execute(job))

	def test_independent_type_survives_failed_resolver(self):
		from . import ProcessPluginRegistry

		self.routed()

		def unavailable(*args):
			raise RuntimeError("Unavailable")

		key = self.key + "_broken"
		ProcessPluginRegistry.register_event_source(key, trigger_doctype="ToDo",
			source_doctype="Note", resolve=unavailable, verify=lambda *args: True, version="1")
		self.insert({"doctype": "Prozess Typ", "name1": key, "label": "Independent",
			"is_active": 1, "default_process_type": "Beide",
			"triggers": [{"key": key, "button_label": "Review", "source_doctype": "ToDo",
				"source_event": "on_update", "event_action": "follow_up", "previous_type": self.key,
				"event_cause_key": self.key, "event_source_key": key}]})
		frappe.db.commit()
		job, = self.route("independent")
		self.assertTrue(events.execute(job))
		self.route("independent", 0)

	def test_invalid_rendered_json_is_local_to_one_target(self):
		self.routed()
		other = self.insert({"doctype": "Note", "title": self.key + "_other", "content": 'a"b'})
		self.close_instance(self.new_route_instance(other))
		self.links.append(EventSourceRef(other.name, "line-2"))
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[-1].payload_template = '{"subject":"{{ src.content }}"}'
		typ.save()
		frappe.db.commit()
		self.queue.reset_mock()
		self.cause = "render"
		self.signal_doc.save()
		frappe.db.commit()
		self.queue.assert_called_once()
		job = self.queue.call_args.args[0]
		self.route("render", 0)
		child = automatic._locked(events.execute(job))
		self.assertEqual(child.previous_instance, self.root)
		self.assertEqual(json.loads(child.payload_json)["subject"], self.source.content)

	def test_worker_rechecks_cause_and_all_proofs(self):
		self.routed()
		before = frappe.utils.get_datetime(self.signal_doc.modified)
		for cause, extra in (("changed", None), ("conflict", EventSourceRef("another", "line-1")),
			("additional", EventSourceRef(self.source.name, "line-2"))):
			job, = self.route(cause)
			if extra:
				self.links.append(extra)
			else:
				self.cause = "newer"
			self.assertIsNone(events.execute(job))
			self.assertEqual(frappe.db.get_value(events.OUTBOX, job, "consumed"), 1)
			self.links = self.links[:1]
			self.assertEqual(frappe.get_doc("ToDo", self.signal_doc.name).modified, before)
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.key}), 1)

	def test_routed_capture_requires_producer_read(self):
		from . import routing

		self.routed()
		user = self.insert({"doctype": "User", "email": self.key + "@example.com",
			"first_name": "Reader", "send_welcome_email": 0, "user_type": "Website User"})
		frappe.share.add("Note", self.source.name, user.name)
		frappe.db.commit()
		frappe.set_user(user.name)
		try:
			self.assertFalse(frappe.has_permission("ToDo", "read", doc=self.signal_doc))
			with patch.object(routing, "_resolve") as resolve:
				self.route("private", 0)
				resolve.assert_not_called()
		finally:
			frappe.set_user("Administrator")

	def test_paired_actions_are_exclusive_and_cannot_switch(self):
		self.routed(wake=True)
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.append("triggers", {"key": self.key + "_next", "source_doctype": "ToDo",
			"button_label": "Review", "source_event": "on_update", "event_action": "follow_up",
			"previous_type": self.key, "event_cause_key": self.key, "event_source_key": self.key})
		typ.save()
		frappe.db.commit()
		delayed, = self.route("delayed")
		job, = self.route("open")
		self.assertEqual(events.execute(job), self.root)
		self.route("no-open-wait", 0)
		deadlines.wake(self.root, "audit", {"received": 1})
		self.close_instance(self.root)
		self.cause = "delayed"
		self.assertIsNone(events.execute(delayed))
		self.route("open", 0)
		self.route("no-open-wait", 0)
		job, = self.route("closed")
		child = automatic._locked(events.execute(job))
		self.assertEqual(child.previous_instance, self.root)
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.key}), 2)
		self.route("closed", 0)
		self.assertFalse(any(r.erfuellt for r in child.aufgaben))

	def test_capture_verification_outage_is_recorded(self):
		self.routed()
		self.proof = "outage"
		with patch.object(frappe, "log_error") as log:
			self.route("unavailable", 0)
			log.assert_called_once()
		receipt, = self.receipts
		self.assertEqual(frappe.db.get_value(events.OUTBOX, receipt, "failed"), 1)
		self.assertEqual(frappe.db.get_value(events.OUTBOX, receipt, "event_args"), "[]")

	def test_resolution_outage_retries_original_binding(self):
		from dataclasses import replace
		from . import ProcessPluginRegistry

		self.routed(wake=True)
		job, = self.route("retry")
		registry = ProcessPluginRegistry._event_sources
		original = registry[self.key]

		def unavailable(*args):
			raise RuntimeError("Unavailable")

		registry[self.key] = replace(original, resolve=unavailable)
		self.assertIsNone(events.execute(job))
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value(events.OUTBOX, job, ["consumed", "failed"]), (0, 0))
		registry[self.key] = original
		self.assertEqual(events.execute(job), self.root)
		self.assertIsNone(events.execute(job))

	def test_observed_mismatch_precedes_adapter_outage(self):
		from . import routing

		self.routed()
		job, = self.route("proof")
		self.proof = "outage"
		self.links.append(EventSourceRef(self.source.name, "line-2"))
		self.assertIsNone(events.execute(job))
		frappe.db.commit()
		self.links.pop()
		self.proof = True
		self.assertIsNone(events.execute(job))
		changed, = self.route("cause")
		self.cause = "different"
		with patch.object(routing, "_references", side_effect=RuntimeError) as resolve:
			self.assertIsNone(events.execute(changed))
			resolve.assert_not_called()
		frappe.db.commit()
		self.cause = "cause"
		self.assertIsNone(events.execute(changed))
		self.assertEqual(frappe.db.count(automatic.INSTANCE, {"prozess_typ": self.key}), 1)

	def test_registration_outage_preserves_verified_job(self):
		from . import ProcessPluginRegistry

		self.routed()
		job, = self.route("hook")
		hooks, attr = frappe.get_hooks, frappe.get_attr
		path = "synthetic.register"

		def get_hooks(key=None, *args, **kwargs):
			return [path] if key == "process_engine_runtimes" else hooks(key, *args, **kwargs)

		def get_attr(name, *args, **kwargs):
			if name == path:
				raise RuntimeError("Unavailable")
			return attr(name, *args, **kwargs)

		for registry in (ProcessPluginRegistry._event_sources, ProcessPluginRegistry._event_causes):
			with patch.dict(registry), patch.object(frappe, "get_hooks", get_hooks), \
				patch.object(frappe, "get_attr", get_attr), patch.object(frappe, "log_error") as log:
				del registry[self.key]
				self.assertIsNone(events.execute(job))
				log.assert_called()
				frappe.db.commit()
				self.assertEqual(frappe.db.get_value(events.OUTBOX, job, ["consumed", "failed"]), (0, 0))
		self.assertTrue(events.execute(job))
		self.assertIsNone(events.execute(job))
