from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from process_engine.process_engine.doctype.prozess_version.prozess_version import (
	activate_version,
	get_task_config_schema,
)
from process_engine.process_engine.processes.engine import (
	MissingProcessPlugin,
	ProcessEngine,
	ProcessPluginRegistry,
)
from process_engine.process_engine.processes.task_registry import ManualCheckTaskHandler


class OutputHandler(ManualCheckTaskHandler):
	def __init__(self, field):
		self.field = field

	def config_schema(self):
		return {"fields": [{"key": self.field}]}

	def declared_outputs(self, config):
		return [{"fieldname": self.field, "fieldtype": "Data"}]


class TestPluginValidation(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self.plugins = {
			"validators": ProcessPluginRegistry._validators,
			"update_hooks": ProcessPluginRegistry._update_hooks,
			"completion_blockers": ProcessPluginRegistry._completion_blockers,
			"custom_task_handlers": ProcessPluginRegistry._custom_handlers,
			"tag_builder_plugin_key": ProcessPluginRegistry._tag_builders,
		}
		for registry in self.plugins.values():
			restore = patch.dict(registry)
			restore.start()
			self.addCleanup(restore.stop)

	def make_type(self, field):
		key = f"{field}_{uuid4().hex[:8]}"
		for registry in self.plugins.values():
			registry[key] = lambda *args: []
		self.plugins["custom_task_handlers"][key] = OutputHandler(field)
		typ = frappe.get_doc({
			"doctype": "Prozess Typ", "name1": key, "label": field, "is_active": 1,
			"default_process_type": "Beide", "tag_builder_plugin_key": key,
		})
		for table in ("validators", "update_hooks", "completion_blockers", "custom_task_handlers"):
			typ.append(table, {"plugin_key": key})
		return typ.insert().name

	def draft(self, typ, key=None, **dates):
		return frappe.get_doc({
			"doctype": "Prozess Version", "version_key": uuid4().hex, "titel": typ,
			"runtime_doctype": "Prozess Instanz", "prozess_typ": typ, "is_active": 0,
			"schritte": [{
				"step_key": "check", "titel": "Check", "task_type": "manual_check",
				"handler_key": typ if key is None else key, "sichtbar_fuer_prozess_typ": "Beide",
			}],
			**dates,
		}).insert()

	def start(self, typ, version=None, **fields):
		return frappe.get_doc({
			"doctype": "Prozess Instanz", "prozess_typ": typ, "prozess_version": version,
			"payload_json": "{}", **fields,
		}).insert()

	def test_type_isolation_in_one_worker(self):
		text = self.make_type("checked_text")
		total = self.make_type("number_sum")
		for typ, field, foreign in (
			(text, "checked_text", total), (total, "number_sum", text), (text, "checked_text", total),
		):
			version = self.draft(typ)
			self.assertEqual([s.fieldname for s in version.payload_field_specs], [field])
			self.assertEqual(get_task_config_schema(typ, handler_key=typ)["fields"][0]["key"], field)
			with self.assertRaises(frappe.ValidationError):
				get_task_config_schema(typ, "manual_check", foreign)
			with self.assertRaises(frappe.ValidationError):
				self.draft(typ, foreign)
			version.schritte[0].handler_key = ""
			version.schritte[0].konfig_json = frappe.as_json({"handler_key": foreign})
			with self.assertRaises(frappe.ValidationError):
				version.validate()
			activate_version(version.name)
			self.assertEqual(self.start(typ).aufgaben[0].handler_key, typ)
			self.assertEqual(self.start(typ, version.name).prozess_version, version.name)
			with self.assertRaises(frappe.ValidationError):
				self.start(foreign, version.name)
			with self.assertRaises(frappe.ValidationError):
				self.start(typ, version.name, aufgaben=[{
					"step_key": "check", "aufgabe": "Check", "handler_key": "manual_check",
				}])

	def test_plugin_loss_blocks_replacement_start_and_execution(self):
		typ = self.make_type("checked_text")
		active = activate_version(self.draft(typ).name)
		instance = self.start(typ)
		draft = self.draft(typ)
		for kind, registry in self.plugins.items():
			with self.subTest(kind=kind), patch.dict(registry):
				del registry[typ]
				for operation in (
					lambda: activate_version(draft.name), lambda: self.start(typ),
					lambda: self.start(typ, active),
					lambda: frappe.get_doc("Prozess Instanz", instance.name).save(),
					lambda: ProcessEngine.for_instance(instance).get_completion_blockers(instance.name),
				):
					with self.assertRaisesRegex(MissingProcessPlugin, typ):
						operation()
				self.assertTrue(frappe.db.get_value("Prozess Version", active, "is_active"))
				self.assertFalse(frappe.db.get_value("Prozess Version", draft.name, "is_active"))
		self.assertEqual(self.start(typ).prozess_version, active)
		activate_version(draft.name)
		instance.save()
		self.assertEqual(instance.prozess_version, active)

	def test_invalid_handler_configuration_preserves_previous_version(self):
		typ = self.make_type("number_sum")
		active = activate_version(self.draft(typ).name)
		draft = self.draft(typ)
		with patch.object(OutputHandler, "validate_config", side_effect=frappe.ValidationError("invalid")):
			with self.assertRaisesRegex(frappe.ValidationError, "invalid"):
				activate_version(draft.name)
		self.assertFalse(frappe.db.get_value("Prozess Version", draft.name, "is_active"))
		self.assertEqual(self.start(typ).prozess_version, active)

	def test_explicit_version_window(self):
		typ = self.make_type("number_sum")
		for dates in ({"gueltig_bis": add_days(today(), -1)}, {"gueltig_ab": add_days(today(), 1)}):
			version = activate_version(self.draft(typ, **dates).name)
			with self.assertRaises(frappe.ValidationError):
				self.start(typ, version)
		version = self.draft(typ, gueltig_ab=today(), gueltig_bis=today())
		with self.assertRaises(frappe.ValidationError):
			self.start(typ, version.name)
		activate_version(version.name)
		self.assertEqual(self.start(typ, version.name).prozess_version, version.name)
