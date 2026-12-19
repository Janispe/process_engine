"""Portable, ordered definition data. Field lists are intentionally closed."""

import hashlib
import json
import re
from datetime import date
from pathlib import Path

import frappe

TYPE = "Prozess Typ"
VERSION = "Prozess Version"
STEP = "Prozess Schritt"
FIELDS = {
	TYPE: "name1 label is_active beschreibung default_process_type tag_builder_plugin_key",
	VERSION: "version_key prozess_typ runtime_doctype titel gueltig_ab gueltig_bis beschreibung",
	STEP: (
		"reihenfolge step_key parent_step_key titel task_type handler_key pflicht "
		"sichtbar_fuer_prozess_typ sichtbar_wenn freigabe_wenn mapping_flag dokument_typ_tag "
		"print_format konfig_json standard_verantwortlich_rolle default_faelligkeit_tage editor_x editor_y"
	),
	"Prozess Plugin Reference": "plugin_key",
	"Prozess Trigger Definition": (
		"key source_doctype button_label button_group payload_template input_mapping_json visibility_when"
	),
	"Prozess Field Spec": "fieldname label fieldtype options reqd in_list_view description auto_output",
	"Prozess Schritt IO": "step_key kind target description",
	"Prozess Schritt Kante": "step_key depends_on_step_key",
}
TABLES = {
	TYPE: "triggers validators update_hooks completion_blockers custom_task_handlers",
	VERSION: "payload_field_specs schritte schritt_io schritt_kanten",
}
OPTIONAL_TRIGGER_FIELDS = ("source_event", "event_action", "wait_step", "previous_type", "event_cause_key", "event_source_key", "desk_action")
DEADLINE_FIELDS = ("deadline_source", "deadline_reference", "wait_when")
OBJECTS = {"wait_when", "konfig_json", "sichtbar_wenn", "freigabe_wenn", "visibility_when", "input_mapping_json"}


def require(valid, message):
	if not valid:
		raise ValueError(message)


def segment(value):
	require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,139}", value),
		"Invalid definition path component")
	return value


def root(app):
	require(segment(app) in frappe.get_installed_apps(), "Expected an installed app")
	return child(Path(frappe.get_app_path(app)), "process_definitions")


def child(path, *parts):
	for part in parts:
		path = path / part
		require(not path.is_symlink(), "Definition paths cannot be symlinks")
	return path


def canonical(value):
	return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(data):
	return hashlib.sha256(canonical({"schema_version": 1, "definition": data}).encode()).hexdigest()


def unique_object(items):
	result = dict(items)
	require(len(items) == len(result), "Duplicate JSON property")
	return result


def parse(raw):
	return json.loads(raw, object_pairs_hook=unique_object)


def definition(doc):
	data = {}
	for key in FIELDS[doc.doctype].split():
		value = doc.get(key)
		field = doc.meta.get_field(key)
		if key in OBJECTS:
			if value and value.strip():
				value = parse(value)
				require(isinstance(value, dict), f"Invalid object in {key}")
			else:
				value = {} if key == "konfig_json" else None
		elif field.fieldtype in ("Int", "Check"):
			value = int(value or 0)
		elif field.fieldtype == "Float":
			value = float(value or 0)
		elif field.fieldtype == "Date":
			value = str(value) if value else None
		else:
			value = value or ""
		data[key] = value
	if doc.doctype == "Prozess Trigger Definition":
		data.update({k: doc.get(k) for k in OPTIONAL_TRIGGER_FIELDS if doc.get(k)})
	if doc.doctype == STEP:
		# Match ProzessVersion._normalize_rows even for locked legacy rows.
		inline = data["konfig_json"].pop("handler_key", None)
		data["handler_key"] = data["handler_key"].strip() or (inline or "").strip()
		for key in DEADLINE_FIELDS:
			if doc.get(key):
				data[key] = parse(doc.get(key)) if key == "wait_when" else doc.get(key)
		if int(doc.get("reopen_on_false") or 0):
			data["reopen_on_false"] = 1
		if int(doc.get("automatisch") or 0):
			data["automatisch"] = 1
	for table in TABLES.get(doc.doctype, "").split():
		data[table] = [definition(row) for row in doc.get(table) or []]
	return data


def fields(doctype, data):
	"""Convert only declared fields, never Frappe control attributes."""
	require(isinstance(data, dict), f"Expected object for {doctype}")
	meta = frappe.get_meta(doctype)
	keys = set(FIELDS[doctype].split())
	tables = set(TABLES.get(doctype, "").split())
	result = {}
	if doctype == "Prozess Trigger Definition":
		keys.update(key for key in OPTIONAL_TRIGGER_FIELDS if key in data)
	if doctype == STEP:
		keys.update(key for key in DEADLINE_FIELDS if key in data)
		if "reopen_on_false" in data:
			require(meta.has_field("reopen_on_false") and type(data["reopen_on_false"]) is int
				and data["reopen_on_false"] == 1, "Unsupported reopen_on_false opt-in")
			result["reopen_on_false"] = 1
	if doctype == STEP and "automatisch" in data:
		require(
			type(data["automatisch"]) is int and data["automatisch"] == 1 and meta.has_field("automatisch"),
			"Unsupported automatisch opt-in",
		)
		result["automatisch"] = 1
	for key in keys:
		value = data[key]
		field = meta.get_field(key)
		if key in OBJECTS:
			require(isinstance(value, dict) or (value is None and key != "konfig_json"), f"Invalid {key}")
			value = canonical(value) if value is not None else ""
		elif field.fieldtype in ("Check", "Int"):
			require(type(value) is int and (field.fieldtype != "Check" or value in (0, 1)), f"Invalid {key}")
		elif field.fieldtype == "Float":
			require(type(value) in (float, int), f"Invalid {key}")
		elif field.fieldtype == "Date":
			if value is not None:
				require(date.fromisoformat(value).isoformat() == value, f"Invalid {key}")
		else:
			require(isinstance(value, str), f"Invalid {key}")
		if field.reqd:
			require(value or value == 0, f"Missing {key}")
		if value and field.fieldtype == "Select":
			require(value in field.options.splitlines(), f"Unknown {key}")
		if value and field.fieldtype == "Link" and key != "prozess_typ":
			require(frappe.db.exists(field.options, value), f"Unknown link in {key}")
		result[key] = value
	for key in tables:
		require(isinstance(data[key], list), f"Invalid table {key}")
		result[key] = [fields(meta.get_field(key).options, row) for row in data[key]]
	require(data.keys() == result.keys(), f"Unexpected fields in {doctype}")
	return result


def envelope(app, name, data, initial=False):
	segment(name)
	if "version_key" in data:
		key = segment(data["version_key"])
		require(key.startswith(app + "_") and data["prozess_typ"] == name, "Invalid version prefix or type")
		path = f"{name}/versions/{key}.json"
	else:
		require(data["name1"] == name and not initial, "Invalid type identity or initial flag")
		path = f"{name}/type.json"
	return {
		"schema_version": 1,
		"source": {"app": app, "path": path},
		"sha256": digest(data),
		"initial": initial,
		"definition": data,
	}
