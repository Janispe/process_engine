from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from process_engine.process_engine.doctype.prozess_instanz.prozess_instanz import get_task_runtime_actions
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

	def draft(self, typ, key=None, *, task_type="manual_check", config=None, **fields):
		return frappe.get_doc({
			"doctype": "Prozess Version", "version_key": uuid4().hex, "titel": typ,
			"runtime_doctype": "Prozess Instanz", "prozess_typ": typ, "is_active": 0,
			"schritte": [{
				"step_key": "check", "titel": "Check", "task_type": task_type,
				"konfig_json": frappe.as_json(config or {}),
				"handler_key": typ if key is None else key, "sichtbar_fuer_prozess_typ": "Beide",
			}],
			**fields,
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

	def draft_with_input(self, typ, key="", **kwargs):
		return self.draft(
			typ, key,
			payload_field_specs=[{"fieldname": "source_text", "label": "Source", "fieldtype": "Data"}],
			schritt_io=[{"step_key": "check", "kind": "payload_input", "target": "source_text"}],
			**kwargs,
		)

	def test_default_handler_and_task_type_are_bound_on_insert_and_edit(self):
		typ = self.make_type("report_text")
		version = self.draft_with_input(typ, task_type="print_document", config={"print_format": "Sample"})
		activate_version(version.name)
		instance = self.start(typ)
		self.assertFalse(instance.aufgaben[0].handler_key)
		for task_type, key in (
			("print_document", "manual_check"), ("manual_check", "print_document"), ("manual_check", ""),
		):
			with self.subTest(task_type=task_type, key=key):
				row = {"step_key": "check", "aufgabe": "Check", "task_type": task_type, "handler_key": key}
				with self.assertRaisesRegex(frappe.ValidationError, "check"):
					self.start(typ, version.name, aufgaben=[row])
				saved = frappe.get_doc("Prozess Instanz", instance.name)
				saved.aufgaben[0].task_type = task_type
				saved.aufgaben[0].handler_key = key
				with self.assertRaisesRegex(frappe.ValidationError, "check"):
					saved.save()
		# Older instances persisted the built-in name for a default selection.
		instance.aufgaben[0].handler_key = "print_document"
		instance.save()
		self.assertFalse(instance.aufgaben[0].erfuellt)

	def test_clearing_draft_handler_does_not_restore_inline_copy(self):
		typ = self.make_type("normalized_text")
		for stale_copy in (False, True):
			with self.subTest(stale_copy=stale_copy):
				version = self.draft_with_input(typ, typ)
				version.reload()
				step = version.schritte[0]
				self.assertEqual(step.handler_key, typ)
				self.assertNotIn("handler_key", frappe.parse_json(step.konfig_json))
				if stale_copy:
					step.konfig_json = frappe.as_json({"handler_key": typ})
				step.handler_key = ""
				version.save()
				version.reload()
				self.assertFalse(version.schritte[0].handler_key)
				self.assertNotIn("handler_key", frappe.parse_json(version.schritte[0].konfig_json))
				self.assertEqual([s.fieldname for s in version.payload_field_specs], ["source_text"])
				activate_version(version.name)
				instance = self.start(typ)
				handler = ProcessEngine.for_instance(instance)._get_task_handler(instance.aufgaben[0])
				self.assertIs(type(handler), ManualCheckTaskHandler)

		legacy = self.draft_with_input(typ, config={"handler_key": typ, "option": "keep"})
		legacy.reload()
		self.assertEqual(legacy.schritte[0].handler_key, typ)
		self.assertEqual(frappe.parse_json(legacy.schritte[0].konfig_json), {"option": "keep"})

	def test_default_and_explicit_handler_with_same_name(self):
		typ = self.make_type("result_text")
		custom = OutputHandler("custom_result")
		ProcessPluginRegistry.register_custom_handler("manual_check", custom)
		doc = frappe.get_doc("Prozess Typ", typ)
		doc.append("custom_task_handlers", {"plugin_key": "manual_check"})
		doc.save()
		for key in ("", "manual_check"):
			with self.subTest(key=key):
				schema = get_task_config_schema(typ, "manual_check", key)
				self.assertEqual(schema, custom.config_schema() if key else None)
				version = self.draft_with_input(typ, key)
				outputs = [s.fieldname for s in version.payload_field_specs if s.auto_output]
				self.assertEqual(outputs, ["custom_result"] if key else [])
				activate_version(version.name)
				with patch.object(custom, "seed_detail") as seed:
					instance = self.start(typ)
					self.assertEqual(seed.called, bool(key))
				instance.reload()
				with patch.object(custom, "runtime_actions", wraps=custom.runtime_actions) as actions:
					get_task_runtime_actions(instance.name)
					self.assertEqual(actions.called, bool(key))
				row = instance.aufgaben[0]
				self.assertEqual(row.handler_key or "", key)
				handler = ProcessEngine.for_instance(instance)._get_task_handler(row)
				if key:
					self.assertIs(handler, custom)
				else:
					self.assertIs(type(handler), ManualCheckTaskHandler)
				row.handler_key = "" if key else "manual_check"
				with self.assertRaises(frappe.ValidationError):
					instance.save()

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
