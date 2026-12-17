import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.tests.utils import FrappeTestCase

from ..doctype.prozess_version.prozess_version import ProzessVersion
from ..processes import ProcessPluginRegistry
from ..processes.task_registry import ManualCheckTaskHandler
from .export import export_type
from .loader import import_definitions
from .schema import STEP, TYPE, VERSION, canonical, definition, digest, envelope, fields, parse

APP = "demo"


class Measurement(ManualCheckTaskHandler):
	def declared_outputs(self, config):
		return [{"fieldname": "reading", "fieldtype": "Data"}]


def sample(name, measurement=False):
	typ = frappe.get_doc({
		"doctype": TYPE, "name1": name, "label": name, "is_active": 1,
		"default_process_type": "Beide",
	})
	steps = [
		{
			"step_key": key, "titel": key, "task_type": "manual_check", "reihenfolge": index,
			"sichtbar_fuer_prozess_typ": "Beide", "pflicht": 1,
			"standard_verantwortlich_rolle": "System Manager", "default_faelligkeit_tage": index,
		}
		for index, key in enumerate(("collect", "review"), 1)
	]
	if measurement:
		typ.append("custom_task_handlers", {"plugin_key": "test.read"})
		typ.append("triggers", {
			"key": "measure", "source_doctype": "User", "button_label": "Measure",
			"button_group": "Workflow", "input_mapping_json": '{"source":"name"}',
		})
		steps[0].update(handler_key="test.read", konfig_json='{"scale":{"values":[1,2]}}')
		spec = {"fieldname": "reading", "label": "Reading", "fieldtype": "Data", "auto_output": 1}
		io = [
			{"step_key": "collect", "kind": "payload_output", "target": "reading"},
			{"step_key": "review", "kind": "payload_input", "target": "reading"},
		]
	else:
		spec = {"fieldname": "draft", "label": "Draft", "fieldtype": "Data"}
		steps[1]["freigabe_wenn"] = '{"all":[{"field":"payload.draft","op":"is_not_empty"}]}'
		io = [
			{"step_key": "collect", "kind": "payload_input", "target": "draft"},
			{"step_key": "review", "kind": "step_input", "target": "collect"},
		]
	version = frappe.get_doc({
		"doctype": VERSION, "version_key": f"demo_{name}_v1", "titel": name,
		"runtime_doctype": "Prozess Instanz", "prozess_typ": name, "schritte": steps,
		"payload_field_specs": [spec], "schritt_io": io,
	})
	return typ, version


class TestDefinitions(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self.base = Path(self.enterContext(TemporaryDirectory()))
		for module in ("loader", "export"):
			self.enterContext(patch(f"process_engine.process_engine.definitions.{module}.root", return_value=self.base))
		self.enterContext(patch.dict(ProcessPluginRegistry._custom_handlers, {"test.read": Measurement()}))
		self.names = ["editorial_" + uuid4().hex[:8], "sensor_" + uuid4().hex[:8]]
		self.docs = [sample(name, bool(i)) for i, name in enumerate(self.names)]
		for typ, version in self.docs:
			self.write(typ.name1, definition(typ))
			self.write(typ.name1, definition(version), True)

	def write(self, name, data, initial=False):
		record = envelope(APP, name, data, initial)
		path = self.base / record["source"]["path"]
		path.parent.mkdir(parents=True, exist_ok=True)
		path.write_text(canonical(record) + "\n")
		return path

	def files(self):
		return {p.relative_to(self.base): p.read_bytes() for p in self.base.rglob("*.json")}

	def snapshot(self):
		return [
			frappe.get_doc(dt, key).as_dict()
			for typ, version in self.docs
			for dt, key in ((TYPE, typ.name1), (VERSION, version.version_key))
		]

	def test_round_trip_and_removal(self):
		original = self.files()
		self.assertEqual(import_definitions(APP), 4)
		before = self.snapshot()
		self.assertEqual(import_definitions(APP), 0)
		self.assertEqual(before, self.snapshot())
		for path in original:
			(self.base / path).unlink()
		for typ, version in self.docs:
			stored = frappe.get_doc(VERSION, version.version_key)
			self.assertFalse(stored.is_active or stored.wurde_aktiviert)
			self.assertEqual(export_type(APP, typ.name1, version.version_key), 2)
			self.assertFalse(frappe.db.exists("Prozess Instanz", {"prozess_version": stored.name}))
		self.assertEqual(original, self.files())
		for path in original:
			(self.base / path).unlink()
		self.assertEqual(import_definitions(APP), 0)
		self.assertEqual(self.snapshot(), before)

	def test_local_drafts_and_new_keys(self):
		import_definitions(APP)
		for typ, version in self.docs:
			draft = frappe.get_doc(VERSION, version.version_key)
			draft.schritte[0].default_faelligkeit_tage += 5
			draft.save()
			data = definition(version)
			data["version_key"] += "_next"
			self.write(typ.name1, data)
		before = self.snapshot()
		self.assertEqual(import_definitions(APP), 2)
		self.assertEqual(import_definitions(APP), 0)
		self.assertEqual(before, self.snapshot())
		for _, version in self.docs:
			self.assertFalse(frappe.get_doc(VERSION, version.version_key + "_next").is_active)

	def test_changed_and_disabled_types_defer_only_their_own_versions(self):
		import_definitions(APP)
		for index, (typ, version) in enumerate(self.docs):
			local = frappe.get_doc(TYPE, typ.name1)
			local.label += " local"
			local.is_active = index
			local.save()
			self.write(typ.name1, {**definition(version), "version_key": version.version_key + "_new"})
		before = self.snapshot()
		self.assertEqual(import_definitions(APP), 0)
		self.assertEqual(before, self.snapshot())
		for typ, version in self.docs:
			self.assertFalse(frappe.db.exists(VERSION, version.version_key + "_new"))

	def test_preflight_invalid_last_file(self):
		typ, version = self.docs[-1]
		# Declared outputs are rebuilt by the controller. An invalid input,
		# however, reaches the controller's unknown-step validation directly.
		with patch.object(type(typ), "insert", side_effect=AssertionError("premature write")):
			data = definition(version)
			data["schritt_io"][0]["step_key"] = "missing"
			self.write(typ.name1, data)
			with self.assertRaisesRegex(ValueError, "Controller would change definition"):
				import_definitions(APP)

			data = definition(version)
			data["schritt_io"][1]["step_key"] = "missing"
			self.write(typ.name1, data)
			with self.assertRaises(frappe.ValidationError):
				import_definitions(APP)

	def test_late_insert_rolls_back_whole_package(self):
		insert = ProzessVersion.insert

		def fail_last(doc):
			insert(doc)
			if doc.prozess_typ == self.names[-1]:
				raise RuntimeError("last insert")

		with patch.object(ProzessVersion, "insert", fail_last), self.assertRaisesRegex(RuntimeError, "last insert"):
			import_definitions(APP)
		for typ, version in self.docs:
			self.assertFalse(frappe.db.exists(TYPE, typ.name1))
			self.assertFalse(frappe.db.exists(VERSION, version.version_key))

	def test_checksum_and_schema(self):
		typ, version = self.docs[0]
		data = definition(version)
		path = self.write(typ.name1, data)
		record = json.loads(path.read_text())
		record["definition"]["titel"] = "changed"
		path.write_text(canonical(record))
		with self.assertRaises(ValueError):
			import_definitions(APP)
		with self.assertRaises(ValueError):
			parse('{"name":1,"name":2}')
		with self.assertRaises(ValueError):
			fields(VERSION, {**data, "is_active": 1})
		step = data["schritte"][0]
		self.assertNotIn("automatisch", step)
		if not frappe.get_meta(STEP).has_field("automatisch"):
			with self.assertRaises(ValueError):
				fields(STEP, {**step, "automatisch": 1})
		self.assertNotEqual(digest(data), digest({**data, "schritte": data["schritte"][::-1]}))

	def test_conflict_does_not_block_independent_type(self):
		first, second = self.docs
		first[0].label = "Local label"
		first[0].insert()
		self.assertEqual(import_definitions(APP), 2)
		self.assertFalse(frappe.db.exists(VERSION, first[1].version_key))
		self.assertTrue(frappe.db.exists(VERSION, second[1].version_key))
		self.assertEqual(frappe.get_doc(TYPE, first[0].name).label, "Local label")

	def test_missing_plugin_before_any_insert(self):
		with patch.dict(ProcessPluginRegistry._custom_handlers, {"test.read": None}):
			with self.assertRaisesRegex(ValueError, "Missing plugin"):
				import_definitions(APP)
		self.assertFalse(frappe.db.exists(TYPE, self.names[0]))

	def test_paths_permissions_and_export_protection(self):
		with self.assertRaises(ValueError):
			export_type(APP, "../outside")
		with patch.object(frappe, "only_for", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				export_type(APP, self.names[0])
			with self.assertRaises(frappe.PermissionError):
				import_definitions(APP)
		import_definitions(APP)
		before = self.files()
		with self.assertRaisesRegex(ValueError, "overwrite"):
			export_type(APP, self.names[0])
		self.assertEqual(before, self.files())

	def test_opt_in_and_metadata(self):
		step = self.docs[0][1].schritte[0]
		before = definition(step)
		step.name = uuid4().hex
		step.idx = 123
		step.modified = "2001-01-01"
		step.owner = "test"
		self.assertEqual(definition(step), before)
		step.automatisch = 1
		self.assertEqual(definition(step)["automatisch"], 1)
		if frappe.get_meta(STEP).has_field("automatisch"):
			self.assertEqual(fields(STEP, definition(step))["automatisch"], 1)
