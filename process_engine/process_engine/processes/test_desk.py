"""Desk actions against real saved documents and independent transactions."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
import frappe.share

from ..doctype.prozess_version.prozess_version import activate_version
from . import automatic, desk, triggers


def example(label):
	key = "desk_" + uuid4().hex[:10]
	title = label + " " + key
	rows = [{
		"key": key + str(i), "source_doctype": "Note", "desk_action": mode,
		"button_label": mode, "button_group": label,
		"visibility_when": json.dumps({"all": [{"field": "doc.title", "op": "==", "value": title}]}),
		"input_mapping_json": json.dumps({
			"reference": {"kind": "path", "path": "name"},
			"subject": {"kind": "path", "path": "title"},
		}),
	} for i, mode in enumerate((desk.OPEN, desk.NEW, desk.AUTO, desk.CHOOSE))]
	typ = frappe.get_doc({"doctype": "Prozess Typ", "name1": key, "label": label,
		"default_process_type": "Beide", "is_active": 1, "triggers": rows}).insert()
	version = frappe.get_doc({"doctype": "Prozess Version", "version_key": key, "titel": title,
		"prozess_typ": typ.name, "runtime_doctype": desk.INSTANCE, "is_active": 0,
		"schritte": [{"step_key": "review", "titel": "Review", "task_type": "manual_check"}],
		"schritt_io": [{"step_key": "review", "kind": "payload_output" if field == "later" else "payload_input",
			"target": field} for field in ("reference", "subject", "later")],
		"payload_field_specs": [{"fieldname": field, "fieldtype": "Data", "label": field, "reqd": 1}
			for field in ("reference", "subject", "later")]}).insert()
	activate_version(version.name)
	note = frappe.get_doc({"doctype": "Note", "title": title, "content": "Sample"}).insert()
	return (typ.name, version.name, note.name)


class TestDesk(TestCase):
	def setUp(self):
		self.actor = frappe.session.user
		frappe.set_user("Administrator")
		self.key, self.version, self.note = example("Material request")
		self.created = [("Prozess Typ", self.key), ("Prozess Version", self.version), ("Note", self.note)]
		self.addCleanup(self.cleanup)
		frappe.db.commit()

	def cleanup(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		for name in frappe.get_all(desk.INSTANCE, {"prozess_typ": self.key}, pluck="name"):
			frappe.delete_doc(desk.INSTANCE, name, force=True)
		for dt, name in reversed(self.created):
			frappe.delete_doc(dt, name, force=True)
		frappe.db.commit()
		frappe.set_user(self.actor)

	def button(self, mode):
		buttons = triggers.get_triggers_for_source("Note", self.note)
		b = next(x for x in buttons if x.get("desk_action") == mode)
		return dict(trigger_id=b["trigger_id"], source_name=self.note, revision=b["revision"])

	def test_actions(self):
		self.assertEqual(desk.execute(**self.button(desk.OPEN)), {"choices": []})
		args = self.button(desk.NEW)
		with self.assertRaises(frappe.PermissionError):
			triggers.build_trigger_payload(args["trigger_id"], self.note)
		intent = uuid4().hex
		first = desk.execute(**args, intent=intent)
		self.assertEqual(desk.execute(**args, intent=intent), first)
		doc = frappe.get_doc(desk.INSTANCE, first["open"])
		self.assertEqual(doc.prozess_version, self.version)
		self.assertEqual(doc.status, "In Bearbeitung")
		self.assertEqual(json.loads(doc.payload_json), {"reference": self.note,
			"subject": frappe.db.get_value("Note", self.note, "title")})
		self.assertEqual(desk.execute(**self.button(desk.OPEN)), first)
		choose = self.button(desk.CHOOSE)
		self.assertEqual(len(desk.execute(**choose)["choices"]), 1)
		second = desk.execute(**choose, intent=uuid4().hex)
		self.assertNotEqual(first, second)
		for mode in (desk.AUTO, desk.OPEN, desk.CHOOSE):
			args = self.button(mode)
			rows = desk.execute(**args)["choices"]
			self.assertEqual(len(rows), 2)
			self.assertEqual(desk.execute(**args, selection=rows[1]["selection"]), {"open": rows[1]["name"]})
			with self.assertRaises(frappe.PermissionError):
				desk.execute(**args, selection="wrong")
		with self.assertRaises(frappe.PermissionError):
			desk.execute(**self.button(desk.OPEN), intent=uuid4().hex)

	def test_draft_and_history(self):
		doc = frappe.get_doc({"doctype": desk.INSTANCE, "prozess_typ": self.key,
			"quelle_doctype": "Note", "quelle_name": self.note}).insert()
		auto = self.button(desk.AUTO)
		self.assertEqual(desk.execute(**auto, intent=uuid4().hex), {"open": doc.name})
		doc.reload()
		self.assertEqual(doc.status, "Entwurf")
		self.assertFalse(doc.started_by)
		frappe.db.set_value(desk.INSTANCE, doc.name, "status", "Abgeschlossen")
		self.assertFalse(desk.execute(**self.button(desk.OPEN))["choices"])
		self.assertEqual(len(desk.execute(**self.button(desk.CHOOSE))["choices"]), 1)
		frappe.db.set_value(desk.INSTANCE, doc.name, "docstatus", 2)
		self.assertFalse(desk.execute(**self.button(desk.CHOOSE))["choices"])

	def test_stale_and_hidden(self):
		args = self.button(desk.AUTO)
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[2].button_label = "Changed"
		typ.save()
		with self.assertRaises(frappe.PermissionError):
			desk.execute(**args, intent=uuid4().hex)
		frappe.db.set_value("Note", self.note, "title", "Hidden")
		self.assertFalse(triggers.get_triggers_for_source("Note", self.note))

	def test_rollback(self):
		args = self.button(desk.NEW)
		intent = uuid4().hex
		with patch.object(automatic, "_authorize", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				desk.execute(**args, intent=intent)
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists(desk.INSTANCE, {"prozess_typ": self.key}))
		self.assertTrue(desk.execute(**args, intent=intent)["open"])

	def test_parallel(self):
		site, path = frappe.local.site, frappe.local.sites_path
		for mode in (desk.AUTO, desk.NEW):
			args = self.button(mode)
			barrier = Barrier(2, timeout=30)
			intent = uuid4().hex

			def run():
				frappe.init(site=site, sites_path=path)
				try:
					frappe.connect()
					connection = frappe.db.sql("select connection_id()")[0][0]
					barrier.wait()
					result = desk.execute(**args, intent=intent if mode == desk.NEW else uuid4().hex)
					frappe.db.commit()
					return connection, result
				finally:
					frappe.destroy()

			with ThreadPoolExecutor(max_workers=2) as pool:
				a, b = [f.result(timeout=60) for f in [pool.submit(run), pool.submit(run)]]
			self.assertNotEqual(a[0], b[0])
			self.assertEqual(a[1], b[1])
			frappe.db.rollback()
		self.assertEqual(frappe.db.count(desk.INSTANCE, {"prozess_typ": self.key}), 2)

	def test_read_only_and_revocation(self):
		first = desk.execute(**self.button(desk.NEW), intent=uuid4().hex)
		user = frappe.get_doc({"doctype": "User", "email": self.key + "@example.com",
			"first_name": "Reader", "send_welcome_email": 0, "user_type": "Website User"}).insert()
		self.created.append(("User", user.name))
		frappe.share.add("Note", self.note, user.name)
		frappe.share.add(desk.INSTANCE, first["open"], user.name)
		frappe.db.commit()
		frappe.set_user(user.name)
		self.assertFalse(frappe.has_permission(desk.INSTANCE, "create"))
		self.assertEqual(desk.execute(**self.button(desk.OPEN)), first)
		args = self.button(desk.CHOOSE)
		result = desk.execute(**args)
		self.assertFalse(result["allow_new"])
		selection = result["choices"][0]["selection"]
		frappe.set_user("Administrator")
		frappe.share.remove(desk.INSTANCE, first["open"], user.name)
		frappe.set_user(user.name)
		with self.assertRaises(frappe.PermissionError):
			desk.execute(**args, selection=selection)

	def test_new_version_existing_instance(self):
		first = desk.execute(**self.button(desk.NEW), intent=uuid4().hex)
		old_button = self.button(desk.AUTO)
		version = frappe.copy_doc(frappe.get_doc("Prozess Version", self.version))
		version.version_key = self.key + "_v2"
		version.is_active = version.wurde_aktiviert = 0
		version.insert()
		self.created.append(("Prozess Version", version.name))
		activate_version(version.name)
		with self.assertRaises(frappe.PermissionError):
			desk.execute(**old_button, intent=uuid4().hex)
		self.assertEqual(desk.execute(**self.button(desk.AUTO), intent=uuid4().hex), first)
		self.assertEqual(frappe.db.get_value(desk.INSTANCE, first["open"], "prozess_version"), self.version)
		second = desk.execute(**self.button(desk.NEW), intent=uuid4().hex)
		self.assertEqual(frappe.db.get_value(desk.INSTANCE, second["open"], "prozess_version"), version.name)

	def test_conflict_after_write_propagates(self):
		args = self.button(desk.AUTO)
		frappe.db.set_value("Note", self.note, "content", "Independent")
		with patch.object(desk, "_execute", side_effect=frappe.QueryDeadlockError) as attempt:
			with self.assertRaises(frappe.QueryDeadlockError):
				desk.execute(**args, intent=uuid4().hex)
			attempt.assert_called_once()
		self.assertEqual(frappe.db.get_value("Note", self.note, "content"), "Independent")

	def test_field_permission_and_inaccessible_match(self):
		args = self.button(desk.AUTO)
		meta = frappe.get_meta("Note")
		with patch.object(meta, "get_permitted_fieldnames", return_value=["name"]):
			with self.assertRaises(frappe.PermissionError):
				desk.execute(**args, intent=uuid4().hex)
		first = desk.execute(**args, intent=uuid4().hex)
		doc = frappe.get_doc(desk.INSTANCE, first["open"])
		with patch.object(type(doc), "has_permission", return_value=False):
			self.assertEqual(desk.execute(**args, intent=uuid4().hex), {"choices": []})
		self.assertEqual(frappe.db.count(desk.INSTANCE, {"prozess_typ": self.key}), 1)

	def test_stale_selection_and_output_mapping(self):
		first = desk.execute(**self.button(desk.NEW), intent=uuid4().hex)
		args = self.button(desk.CHOOSE)
		selection = desk.execute(**args)["choices"][0]["selection"]
		frappe.db.set_value(desk.INSTANCE, first["open"], "status", "Abgeschlossen")
		with self.assertRaises(frappe.PermissionError):
			desk.execute(**args, selection=selection)
		typ = frappe.get_doc("Prozess Typ", self.key)
		typ.triggers[1].input_mapping_json = '{"later":{"kind":"fixed","value":"forged"}}'
		typ.save()
		available = triggers.get_triggers_for_source("Note", self.note)
		self.assertNotIn(desk.NEW, [b.get("desk_action") for b in available])

	def test_link_permissions(self):
		doc = frappe.get_doc("Prozess Version", self.version)
		self.assertEqual(desk._read(doc, "prozess_typ.name"), self.key)
		with patch.object(type(frappe.get_doc("Prozess Typ", self.key)), "has_permission", return_value=False):
			with self.assertRaises(frappe.PermissionError):
				desk._read(doc, "prozess_typ.name")

	def test_temporal_never_inserts(self):
		args = self.button(desk.NEW)
		with patch.object(desk.engine, "get_default_backend_for_doctype", return_value="temporal"), \
			patch.object(desk.engine, "ensure_workflow_started") as launch:
			with self.assertRaises(StopIteration):
				self.button(desk.NEW)
			self.assertFalse(desk.execute(**self.button(desk.CHOOSE))["allow_new"])
			with self.assertRaises(frappe.PermissionError):
				desk.execute(**args, intent=uuid4().hex)
			launch.assert_not_called()
			self.assertFalse(frappe.db.exists(desk.INSTANCE, {"prozess_typ": self.key}))

	def test_start_does_not_dispatch_events(self):
		typ = frappe.get_doc("Prozess Typ", self.key)
		for event in ("after_insert", "on_update"):
			typ.append("triggers", {"key": self.key + event, "source_doctype": desk.INSTANCE,
				"source_event": event, "event_action": "start", "button_label": event})
		typ.save()
		outbox = desk.events.OUTBOX
		before = frappe.db.count(outbox)
		name = desk.execute(**self.button(desk.NEW), intent=uuid4().hex)["open"]
		self.assertEqual(frappe.db.count(outbox), before)
		frappe.get_doc(desk.INSTANCE, name).save()
		self.assertEqual(frappe.db.count(outbox), before + 1)

	def test_typed_values(self):
		for kind, raw, expected in (("Check", "0", 0), ("Int", "5", 5), ("Currency", "3.5", 3.5)):
			field = frappe._dict(fieldtype=kind, fieldname="value")
			self.assertEqual(desk._normalize(field, raw), expected)
			with self.assertRaises(frappe.PermissionError):
				desk._normalize(field, "invalid")
