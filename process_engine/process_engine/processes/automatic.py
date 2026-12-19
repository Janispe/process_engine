"""Commit-backed Python calculations. Adapted from process_engine PR #2, 473def83."""

import json
import math
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from uuid import uuid4

import frappe
from frappe import _
from frappe.utils import add_to_date, get_datetime, getdate, now_datetime

from . import events
from .task_registry import PythonActionTaskHandler, extract_task_config, step_handler_key

INSTANCE = "Prozess Instanz"
JOB = "process_engine.process_engine.processes.automatic.execute"
WAITING, RUNNING, DONE, FAILED = "Wartet", "Läuft", "Erledigt", "Fehler"
MAX_ATTEMPTS = 3
_INTERNAL = object()
FIELDS = tuple("auto_" + key for key in "state actor trigger attempts due expires token digest error audit".split())
TYPES = {
	"Data": (str,), "Small Text": (str,), "Long Text": (str,), "Int": (int,),
	"Float": (int, float), "Currency": (int, float), "Check": (bool, int),
}


def _ports(version, step, kind):
	return {
		io.target.strip() for io in version.schritt_io
		if io.step_key == step.step_key and io.kind == kind
	}


def validate_definition(version, config):
	for step in version.schritte:
		if not step.automatisch:
			continue
		handler = config.task_handler_context.custom_handlers.get(step_handler_key(step))
		if (
			version.runtime_doctype != INSTANCE or step.task_type != "python_action"
			or not isinstance(handler, PythonActionTaskHandler)
			or handler.supports_background_execution is not True or getattr(handler, "is_auto", False)
			or type(handler).calculate is PythonActionTaskHandler.calculate
		):
			frappe.throw(_("Keine automatische Berechnung für Schritt {0}.").format(step.step_key))
		settings = extract_task_config(step)
		outputs = _ports(version, step, "payload_output")
		inputs = _ports(version, step, "payload_input")
		specs = {s.fieldname: s.fieldtype for s in version.payload_field_specs}
		if (
			not outputs or outputs != {out["fieldname"] for out in handler.declared_outputs(settings)}
			or inputs != set(handler.declared_inputs(settings)) or inputs & outputs
			or any(specs.get(key) not in TYPES for key in inputs | outputs)
		):
			frappe.throw(_("Ungültige Ein- oder Ausgaben für Schritt {0}.").format(step.step_key))


def enabled(engine, doc, row):
	if getattr(doc, "doctype", None) != INSTANCE:
		return False
	step = engine.step_definition(doc, row)
	return bool(step and step.get("automatisch"))


def _authorize_actor(actor):
	if not actor or actor == "Guest" or actor != frappe.session.user:
		raise frappe.PermissionError
	if not frappe.db.get_value("User", actor, "enabled", for_update=True):
		raise frappe.PermissionError
	if frappe.db.get_value(
		"Has Role", {"parenttype": "User", "parent": actor, "role": "KI-Agent"}, "name", for_update=True
	):
		raise frappe.PermissionError
	# A long-lived worker may still have the roles from the previous attempt.
	frappe.clear_cache(user=actor)


def _authorize(doc, actor):
	_authorize_actor(actor)
	doc.check_permission("write")


def _audit(row, event):
	history = json.loads(row.auto_audit or "[]")
	history.append({
		"at": str(now_datetime()), "event": event, "actor": row.auto_actor,
		"trigger": row.auto_trigger, "attempt": row.auto_attempts or 0,
	})
	row.auto_audit = json.dumps(history, ensure_ascii=False)


def _locked(name):
	return frappe.get_doc(INSTANCE, name, for_update=True)


def start(name):
	from .engine import ProcessEngine

	doc = _locked(name)
	actor = frappe.session.user
	_authorize(doc, actor)
	if doc.docstatus or doc.status != "Entwurf" or doc.started_by or doc.orchestrator_backend != "local":
		frappe.throw(_("Nur gespeicherte Entwürfe können gestartet werden."))
	# Drafts can outlive the version that was active when they were created.
	version = frappe.get_doc("Prozess Version", doc.prozess_version, for_update=True)
	if not version.is_active or not ProcessEngine._valid_on(version, getdate()):
		frappe.throw(_("Prozessversion {0} ist nicht aktiv oder nicht gültig.").format(version.name))
	doc.flags.explicit_start = _INTERNAL
	doc.status = "In Bearbeitung"
	doc.started_by = actor
	doc.started_at = now_datetime()
	try:
		doc.save()
	finally:
		doc.flags.explicit_start = None
	return doc


def _active(doc):
	return (
		not doc.docstatus and doc.status == "In Bearbeitung" and doc.orchestrator_backend == "local"
		and bool(doc.started_by and doc.started_at)
	)


def _payload(doc):
	data = json.loads(doc.payload_json or "{}") if doc else {}
	if not isinstance(data, dict):
		frappe.throw(_("Ungültige Prozessdaten."))
	return data


def _check_fields(data, expected, specs):
	"""Allow JSON number round trips only for fields accepting both numeric types."""
	for key, kind in specs.items():
		if key not in data and key not in expected:
			continue  # An output that has not been produced yet.
		if key in data and key in expected:
			actual, prior = data[key], expected[key]
			if kind in ("Float", "Currency"):
				if type(actual) in TYPES[kind] and type(prior) in TYPES[kind] and actual == prior:
					continue
			elif type(actual) is type(prior) and actual == prior:
				continue
		frappe.throw(_("Geschütztes Prozessfeld: {0}").format(key))


def prepare(engine, doc):
	if getattr(doc, "doctype", None) != INSTANCE:
		return
	if engine.is_temporal_backend(doc):
		if any(enabled(engine, doc, row) for row in doc.aufgaben):
			frappe.throw(_("Automatische Berechnungen erfordern das lokale Backend."))
		return
	old = doc.get_doc_before_save()
	if doc.flags.explicit_start is not _INTERNAL:
		if (doc.started_by or "") != ((old and old.started_by) or ""):
			raise frappe.PermissionError
		if (not old or old.status == "Entwurf") and (doc.status != "Entwurf" or doc.started_at):
			frappe.throw(_("Bitte die Startaktion verwenden."))
		if old and old.started_by and (doc.status == "Entwurf" or str(doc.started_at) != str(old.started_at)):
			frappe.throw(_("Startnachweis darf nicht geändert werden."))
	if not doc.prozess_version:
		return
	version = frappe.get_cached_doc("Prozess Version", doc.prozess_version)
	steps = {s.step_key: s for s in version.schritte if s.automatisch}
	previous = {row.name: row for row in old.aufgaben} if old else {}
	if steps:
		# Bind the dependency graph even when a client supplies its own child rows.
		if not old:
			seeds = engine._build_seed_rows_from_version(doc.prozess_version, doc.get(engine.config.process_type_fieldname))
			if {s["step_key"] for s in seeds} != {r.step_key for r in doc.aufgaben}:
				frappe.throw(_("Unvollständige Aufgaben."))
			for row in doc.aufgaben:
				row.depends_on_json = next(s["depends_on_json"] for s in seeds if s["step_key"] == row.step_key)
		elif set(previous) != {row.name for row in doc.aufgaben}:
			frappe.throw(_("Aufgaben dürfen nicht ersetzt werden."))
	for row in doc.aufgaben:
		before = previous.get(row.name)
		if steps and before and (
			row.depends_on_json != before.depends_on_json
			or (row.parent_step_key or "") != (before.parent_step_key or "")
		):
			frappe.throw(_("Abhängigkeiten dürfen nicht geändert werden."))
		internal = doc.flags.automatic_write is _INTERNAL and doc.flags.automatic_row == row.name
		if not internal:
			for field in FIELDS:
				row.set(field, before.get(field) if before else None)
		step = steps.get(row.step_key)
		if not step:
			if row.auto_state:
				frappe.throw(_("Automatische Aufgabe darf nicht umgewidmet werden."))
			continue
		# The version owns this flag even for client-supplied rows and on submit.
		row.pflicht = step.pflicht
		if not internal:
			data, prior = _payload(doc), _payload(old)
			protected = _ports(version, step, "payload_output")
			if before and before.auto_state == DONE:
				protected.update(_ports(version, step, "payload_input"))
			specs = {s.fieldname: s.fieldtype for s in version.payload_field_specs}
			_check_fields(data, prior, {key: specs[key] for key in protected})
			if row.status != (before.status if before else "Offen"):
				frappe.throw(_("Automatische Aufgabe ist schreibgeschützt."))
			for field in ("erfuellt", "erfuellt_am", "erfuellt_von", "result_json", "todo"):
				row.set(field, before.get(field) if before else None)
		if doc.flags.explicit_start is _INTERNAL:
			row.auto_state = "Gesperrt"
			row.auto_actor = doc.started_by
			row.auto_trigger = doc.started_by
			_audit(row, "start")


def _save(doc, row):
	doc.flags.automatic_write = _INTERNAL
	doc.flags.automatic_row = row.name
	try:
		doc.save()
	finally:
		doc.flags.automatic_write = None


@frappe.whitelist(methods=["POST"])
def retry(name: str, row_name: str, reason: str, takeover: int = 0):
	from .engine import ProcessEngine

	doc = _locked(name)
	actor = frappe.session.user
	_authorize(doc, actor)
	engine = ProcessEngine.for_instance(doc)
	row = engine.get_task_row(doc, row_name)
	if not _active(doc) or not enabled(engine, doc, row) or row.auto_state != FAILED or not reason.strip():
		frappe.throw(_("Wiederholung erfordert einen fehlgeschlagenen Schritt und eine Begründung."))
	if actor != row.auto_actor:
		if int(takeover) != 1:
			raise frappe.PermissionError
		_audit(row, "released")
		row.auto_actor = actor
	row.auto_trigger = actor
	_audit(row, "retry: " + reason.strip()[:500])
	row.auto_state = WAITING
	row.auto_attempts = 0
	row.auto_due = row.auto_error = None
	_save(doc, row)


def _enqueue(name, row_name):
	try:
		frappe.enqueue(JOB, name=name, row_name=row_name, timeout=300)
	except Exception:
		# The persisted row remains discoverable even if Redis is unavailable.
		frappe.logger().warning("Could not enqueue process calculation %s", row_name)


def enqueue_ready(engine, doc):
	if doc.doctype != INSTANCE or not _active(doc) or engine.is_temporal_backend(doc):
		return
	for row in doc.aufgaben:
		if row.auto_state not in ("Gesperrt", WAITING) or not enabled(engine, doc, row):
			continue
		step = engine.step_definition(doc, row)
		version = frappe.get_cached_doc("Prozess Version", doc.prozess_version)
		payload = _payload(doc)
		ready = engine._is_task_unlocked(doc, row) and all(
			payload.get(key) not in (None, "") for key in _ports(version, step, "payload_input")
		)
		if not ready:
			row.auto_state = "Gesperrt"
			_store(row)
			continue
		if row.auto_state == "Gesperrt":
			row.auto_trigger = frappe.session.user
			row.auto_state = WAITING
			_audit(row, WAITING)
			_store(row)
		if _due(row):
			frappe.db.after_commit.add(partial(_enqueue, doc.name, row.name))


def _due(row):
	if row.auto_state == RUNNING:
		return row.auto_expires and get_datetime(row.auto_expires) <= now_datetime()
	return row.auto_state == WAITING and (not row.auto_due or get_datetime(row.auto_due) <= now_datetime())


def sweep():
	"""Recover committed queue gaps, due retries and abandoned claims."""
	from .engine import ProcessEngine

	cursor = ""
	while True:
		rows = frappe.get_all(
			"Prozess Aufgabe",
			filters={"parenttype": INSTANCE, "name": [">", cursor], "auto_state": ["in", [WAITING, RUNNING]]},
			fields=["name", "parent", "auto_state", "auto_expires", "auto_due"],
			order_by="name", limit_page_length=100,
		)
		if not rows:
			return
		for candidate in rows:
			cursor = candidate.name
			if not _due(candidate):
				continue
			try:
				doc = frappe.get_doc(INSTANCE, candidate.parent)
				if not _active(doc):
					continue
				engine = ProcessEngine.for_instance(doc)
				row = engine.get_task_row(doc, candidate.name)
				if enabled(engine, doc, row) and not engine.is_temporal_backend(doc) and (
					row.auto_state == RUNNING or engine._is_task_unlocked(doc, row)
				):
					_enqueue(doc.name, row.name)
			except (frappe.DoesNotExistError, frappe.ValidationError):
				continue


def _store(row):
	frappe.db.set_value(row.doctype, row.name, {key: row.get(key) for key in FIELDS}, update_modified=False)


def _check_types(values, specs):
	if type(values) is not dict or values.keys() != specs.keys():
		frappe.throw(_("Unerwartete Ein- oder Ausgaben."))
	for key, value in values.items():
		kind = specs[key]
		if (
			type(value) not in TYPES[kind] or (kind == "Check" and value not in (0, 1))
			or (type(value) is float and not math.isfinite(value))
		):
			frappe.throw(_("Ungültiger Wert für {0}.").format(key))


@dataclass(frozen=True)
class _Snapshot:
	digest: str
	handler: PythonActionTaskHandler
	values: dict
	config: dict
	inputs: dict
	outputs: dict


def _snapshot(doc, row):
	from .engine import ProcessEngine

	_authorize(doc, row.auto_actor)
	engine = ProcessEngine.for_instance(doc)
	version = frappe.get_doc("Prozess Version", doc.prozess_version, for_update=True)
	if version.prozess_typ != doc.prozess_typ or engine.is_temporal_backend(doc):
		raise frappe.ValidationError
	engine._validate_selected_process_version(doc)
	validate_definition(version, engine.config)
	step = next(s for s in version.schritte if s.step_key == row.step_key)
	if not step.automatisch or step_handler_key(step) != row.handler_key:
		raise frappe.ValidationError
	if not engine._is_task_unlocked(doc, row):
		return None
	config = extract_task_config(step)
	handler = engine._get_task_handler(row)
	handler.validate_config(step)
	payload = _payload(doc)
	specs = {s.fieldname: s.fieldtype for s in version.payload_field_specs}
	inputs = {key: specs[key] for key in _ports(version, step, "payload_input")}
	outputs = {key: specs[key] for key in _ports(version, step, "payload_output")}
	if any(payload.get(key) in (None, "") for key in inputs):
		return None
	values = {key: payload[key] for key in inputs}
	_check_types(values, inputs)
	if any(key in payload for key in outputs):
		frappe.throw(_("Ausgabe bereits vorhanden."))
	source = [version.name, str(version.modified), doc.prozess_typ, row.step_key, config, values, outputs]
	digest = sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()
	return _Snapshot(digest, handler, values, config, inputs, outputs)


def _failure(row, permanent=False, category="calculation"):
	row.auto_token = row.auto_expires = None
	row.auto_error = _("Berechnung fehlgeschlagen ({0}).").format(category)
	if permanent or row.auto_attempts >= MAX_ATTEMPTS:
		row.auto_state = FAILED
		row.auto_due = None
	else:
		row.auto_state = WAITING
		row.auto_due = add_to_date(now_datetime(), minutes=2 ** row.auto_attempts)
	_audit(row, row.auto_state + ": " + category)
	_store(row)


def _claim(doc, row):
	if not _active(doc) or not _due(row):
		return None
	if (row.auto_attempts or 0) >= MAX_ATTEMPTS:
		_failure(row, permanent=True)
		return None
	snapshot = _snapshot(doc, row)
	if not snapshot:
		if row.auto_state == RUNNING:
			row.auto_state = WAITING
			row.auto_token = row.auto_expires = None
			_store(row)
		return None
	row.auto_attempts = (row.auto_attempts or 0) + 1
	row.auto_state = RUNNING
	row.auto_token = uuid4().hex
	row.auto_digest = snapshot.digest
	row.auto_expires = add_to_date(now_datetime(), seconds=900)
	row.auto_due = None
	_audit(row, RUNNING)
	_store(row)
	return row.auto_token


def _owned(name, row_name, token):
	doc = _locked(name)
	row = next((r for r in doc.aufgaben if r.name == row_name), None)
	if row and row.auto_state == RUNNING and row.auto_token == token and not _due(row):
		return doc, row
	return doc, None


def _recheck(doc, row):
	snapshot = _snapshot(doc, row) if _active(doc) else None
	if not snapshot or snapshot.digest != row.auto_digest:
		_failure(row)
		return None
	return snapshot


def _calculate(handler, values, config, actor):
	# Trusted plugins receive detached JSON only. Reject database access through
	# the active Frappe connection, including commits, during the computation.
	db = frappe.local.db
	sql, commit = db.sql, db.commit

	def denied(*args, **kwargs):
		raise frappe.PermissionError

	try:
		db.sql = db.commit = denied
		result = handler.calculate(values, config)
		if frappe.session.user != actor:
			raise frappe.PermissionError
		return result
	finally:
		db.sql, db.commit = sql, commit


@events.process_work
def execute(name, row_name):
	"""Background job only. Transactions never span the calculation."""
	worker = frappe.session.user
	token = None
	try:
		doc = _locked(name)
		row = next((r for r in doc.aufgaben if r.name == row_name), None)
		if not row or not _active(doc) or not _due(row):
			return
		actor = row.auto_actor
		if not actor:
			raise frappe.PermissionError
		frappe.set_user(actor)
		token = _claim(doc, row)
		frappe.db.commit()
		if not token:
			return
		doc, row = _owned(name, row_name, token)
		if not row:
			return
		snapshot = _recheck(doc, row)
		frappe.db.commit()
		if not snapshot:
			return
		result = _calculate(snapshot.handler, snapshot.values, snapshot.config, actor)
		doc, row = _owned(name, row_name, token)
		if not row:
			return
		current = _recheck(doc, row)
		if current:
			_check_types(result, current.outputs)
			expected = {**current.values, **result}
			version_name = doc.prozess_version
			doc.payload_json = json.dumps({**_payload(doc), **result}, ensure_ascii=False)
			row.auto_state = row.status = DONE
			row.auto_token = row.auto_error = row.auto_expires = None
			row.erfuellt, row.erfuellt_von, row.erfuellt_am = 1, actor, now_datetime()
			_audit(row, DONE)
			_save(doc, row)
			# Save hooks can rewrite the payload. Read our own uncommitted writes
			# before releasing any successor callbacks registered by on_update.
			saved = _locked(name)
			completed = next((r for r in saved.aufgaben if r.name == row_name), None)
			if (
				not _active(saved) or saved.prozess_version != version_name or not completed
				or completed.auto_state != DONE or completed.status != DONE or not completed.erfuellt
				or completed.auto_digest != current.digest or completed.auto_actor != actor
			):
				raise frappe.ValidationError
			_check_fields(_payload(saved), expected, {**current.inputs, **current.outputs})
		frappe.db.commit()
	except Exception as exc:
		frappe.db.rollback()
		if token:
			doc, row = _owned(name, row_name, token)
		else:
			doc = _locked(name)
			row = next((r for r in doc.aufgaben if r.name == row_name and _due(r)), None)
		if row:
			_failure(
				row, permanent=not token or isinstance(exc, (frappe.PermissionError, frappe.ValidationError)),
				category=type(exc).__name__,
			)
			frappe.db.commit()
	finally:
		try:
			frappe.db.rollback()
		finally:
			frappe.set_user(worker)
