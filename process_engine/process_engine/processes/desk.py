"""Saved-document Desk actions. All writes belong to the caller's POST transaction."""

import json
import re
from datetime import date, datetime
from hashlib import sha256

import frappe
from frappe import _

from . import automatic, conditions, engine, events, triggers
from .engine import ProcessEngine, get_runtime_config_for_typ
from .path_resolver import validate_path

NEW = "Neu starten"
OPEN = "Vorhandenen öffnen"
AUTO = "Starten oder öffnen"
CHOOSE = "Auswählen"
INSTANCE = automatic.INSTANCE
_INSERT = object()


def _digest(*parts):
	return sha256(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()


def _require(ok):
	if not ok:
		raise frappe.PermissionError


def protect_identity(doc):
	old = doc.get_doc_before_save()
	if not old and doc.flags.desk_insert is _INSERT:
		return
	doc.desk_identity = old.desk_identity if old else None
	if doc.desk_identity:
		for key in ("quelle_doctype", "quelle_name", "prozess_typ"):
			_require(doc.get(key) == old.get(key))


def validate_rule(row):
	if row.source_event or row.payload_template or row.desk_action not in (NEW, OPEN, AUTO, CHOOSE):
		frappe.throw(_("Desk-Aktionen benötigen eine Formularregel ohne Ereignis und ohne Template."))
	try:
		mapping = json.loads(row.input_mapping_json or "{}")
	except ValueError:
		frappe.throw(_("Ungültiges JSON für die Feldzuordnung."))
	if not isinstance(mapping, dict):
		frappe.throw(_("Ein Objekt für die Feldzuordnung erwartet."))
	for spec in mapping.values():
		kind = spec.get("kind") if isinstance(spec, dict) else None
		if kind == "path" and isinstance(spec.get("path"), str):
			validate_path(row.source_doctype, spec["path"])
		elif kind == "fixed" and "value" in spec and not isinstance(spec["value"], (dict, list)):
			continue
		elif kind not in ("manual", "none"):
			frappe.throw(_("Ungültige Feldzuordnung."))
	return mapping


def _read(doc, path):
	for index, field in enumerate(path.split(".")):
		field = field.strip()
		if field == "name":
			_require(index == path.count("."))
			return doc.name
		if field == "docstatus":
			_require(index == path.count("."))
			return doc.docstatus
		df = doc.meta.get_field(field)
		_require(df and not df.is_virtual and df.fieldtype not in ("Password", "Table", "Table MultiSelect"))
		_require(field in doc.meta.get_permitted_fieldnames(user=frappe.session.user, permission_type="read"))
		value = doc.get(field)
		if index == path.count("."):
			return value
		_require(df.fieldtype == "Link" and value)
		doc = frappe.get_doc(df.options, value)
		_require(doc.has_permission("read"))


def input_fields(version):
	outputs = {io.target.strip() for io in version.schritt_io if io.kind == "payload_output"}
	return {f.fieldname: f for f in version.payload_field_specs if not f.auto_output and f.fieldname not in outputs}


def _normalize(field, value):
	"""Desk text controls submit strings, but conditions and jobs use typed JSON."""
	kind = field.fieldtype
	try:
		if isinstance(value, str):
			if kind == "Int":
				value = int(value)
			elif kind in ("Currency", "Float"):
				value = float(value)
			elif kind == "Check":
				_require(value in ("0", "1", "true", "false"))
				value = int(value in ("1", "true"))
		if kind in automatic.TYPES:
			automatic._check_types({field.fieldname: value}, {field.fieldname: kind})
		elif kind == "Date":
			value = date.fromisoformat(str(value)).isoformat()
		elif kind == "Datetime":
			value = datetime.fromisoformat(str(value)).isoformat(sep=" ")
		elif kind == "Select":
			_require(isinstance(value, str) and value in (field.options or "").splitlines())
		elif kind == "Link":
			_require(isinstance(value, str) and value and frappe.has_permission(field.options, "read", doc=value))
		else:
			raise frappe.PermissionError
	except (ValueError, OverflowError):
		raise frappe.PermissionError from None
	return value


def _inputs(row, source, version):
	mapping = validate_rule(row)
	fields = input_fields(version)
	payload = {}
	for key, spec in mapping.items():
		if spec["kind"] in ("manual", "none"):
			continue
		_require(key in fields)
		value = _read(source, spec["path"]) if spec["kind"] == "path" else spec["value"]
		payload[key] = _normalize(fields[key], value)
	condition = conditions.parse(row.visibility_when)
	values = {}
	for rule in condition[1]:
		root, key = rule["field"].split(".", 1)
		if root == "doc":
			_require("." not in key)
			values[key] = _read(source, key)
		else:
			_require(key in fields)
	_require(conditions.matches(condition, values, payload))
	return payload


def _context(trigger, source, lock=False):
	_require(trigger.desk_action and source.docstatus != 2 and source.has_permission("read"))
	typ = frappe.get_doc("Prozess Typ", trigger.desk_type, for_update=lock)
	row = next((r for r in typ.triggers if r.name == trigger.desk_row), None)
	_require(typ.is_active and row and row.source_doctype == source.doctype
		and row.key.strip() == trigger.key and row.desk_action == trigger.desk_action)
	config = get_runtime_config_for_typ(typ.name)
	_require(config)
	active = ProcessEngine(config)._get_active_process_version(typ.name)
	_require(active)
	version = frappe.get_doc("Prozess Version", active.name, for_update=lock)
	_require(version.is_active and version.prozess_typ == typ.name and version.runtime_doctype == INSTANCE)
	payload = _inputs(row, source, version)
	revision = _digest(frappe.session.user, source.doctype, source.name, source.modified,
		typ.name, typ.modified, row.as_dict(), version.name, version.modified, payload)
	return revision, payload, version.name


def _can_start():
	return (engine.get_default_backend_for_doctype(INSTANCE) != engine.BACKEND_TEMPORAL
		and frappe.has_permission(INSTANCE, "create") and frappe.has_permission(INSTANCE, "write")
		and not frappe.db.exists("Has Role", {
			"parenttype": "User", "parent": frappe.session.user, "role": "KI-Agent",
		}))


def describe(trigger, source):
	try:
		if not frappe.has_permission(INSTANCE, "read") or (trigger.desk_action == NEW and not _can_start()):
			return
		revision, _, _ = _context(trigger, source)
		return {
			"trigger_id": triggers._build_trigger_id(source.doctype, trigger.key),
			"button_label": trigger.button_label, "button_group": trigger.button_group,
			"desk_action": trigger.desk_action, "revision": revision, "modified": str(source.modified),
		}
	except (frappe.PermissionError, frappe.DoesNotExistError, frappe.ValidationError, ValueError):
		return None


def _matches(binding, mode):
	rows = frappe.db.get_values(INSTANCE, {**binding, "docstatus": ["<", 2]},
		["name", "status", "modified", "prozess_version"], as_dict=True, for_update=True)
	choices = []
	ambiguous = False
	for row in rows:
		if row.status in ("Abgeschlossen", "Abgeschlossen (Bypass)") and mode != CHOOSE:
			continue
		if row.status not in ("Entwurf", "In Bearbeitung", "Abschlusspruefung", "Abgeschlossen", "Abgeschlossen (Bypass)"):
			ambiguous = True
			continue
		doc = frappe.get_doc(INSTANCE, row.name, for_update=True)
		if (not doc.has_permission("read") or any(doc.get(k) != v for k, v in binding.items())
			or frappe.db.get_value("Prozess Version", row.prozess_version, "prozess_typ") != binding["prozess_typ"]):
			ambiguous = True
			continue
		choices.append({"name": row.name, "status": row.status, "selection": _digest(row)})
	return choices, ambiguous


@events.process_work
def _start(binding, version, payload, identity):
	_require(_can_start())
	doc = frappe.get_doc({
		"doctype": INSTANCE, **binding, "prozess_version": version, "desk_identity": identity,
		"orchestrator_backend": "local", "payload_json": frappe.as_json(payload),
	})
	doc.flags.desk_insert = _INSERT
	doc.insert()
	started = automatic.start(doc.name)
	_require(started.has_permission("read") and started.prozess_version == version
		and all(started.get(k) == v for k, v in binding.items()))
	return {"open": started.name}


@frappe.whitelist(methods=["POST"])
def execute(trigger_id, source_name, revision, intent=None, selection=None):
	# MariaDB can reject a locking read after a competing request committed (1020).
	# Retry the whole POST including authorization, never just the insert.
	clean = not frappe.db.transaction_writes
	for attempt in range(2):
		try:
			return _execute(trigger_id, source_name, revision, intent, selection)
		except frappe.QueryDeadlockError:
			if not clean:
				raise
			frappe.db.rollback()
			if attempt:
				raise


def _execute(trigger_id, source_name, revision, intent, selection):
	_require(all(isinstance(x, str) and x for x in (trigger_id, source_name, revision)))
	_, trigger = triggers._resolve_trigger(trigger_id)
	mode = trigger.desk_action
	_require(mode and frappe.has_permission(INSTANCE, "read"))
	source = frappe.get_doc(trigger.source_doctype, source_name, for_update=True)
	current, payload, version = _context(trigger, source, lock=True)
	_require(current == revision and not (selection and intent))
	binding = {"quelle_doctype": source.doctype, "quelle_name": source.name, "prozess_typ": trigger.desk_type}
	if intent:
		_require(mode in (NEW, CHOOSE, AUTO) and isinstance(intent, str) and re.fullmatch("[a-f0-9]{32}", intent))
		identity = _digest(frappe.session.user, trigger.desk_row, binding, intent)
		existing = frappe.db.get_value(INSTANCE, {"desk_identity": identity}, "name", for_update=True)
		if existing:
			doc = frappe.get_doc(INSTANCE, existing, for_update=True)
			_require(doc.docstatus != 2 and doc.has_permission("read")
				and all(doc.get(k) == v for k, v in binding.items()))
			return {"open": doc.name}
		if mode != AUTO:
			return _start(binding, version, payload, identity)
	_require(mode != NEW)
	choices, ambiguous = _matches(binding, mode)
	if selection:
		match = next((item for item in choices if item["selection"] == selection), None)
		_require(match)
		return {"open": match["name"]}
	if mode == CHOOSE:
		return {"choices": choices, "allow_new": bool(_can_start())}
	if ambiguous:
		return {"choices": choices}
	if len(choices) == 1:
		return {"open": choices[0]["name"]}
	if not choices and mode == AUTO:
		if not _can_start():
			return {"choices": []}
		_require(intent)
		return _start(binding, version, payload, identity)
	return {"choices": choices}
