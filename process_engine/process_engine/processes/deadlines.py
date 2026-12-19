"""Local, transactional date-based waits on the instance's pinned definition."""

import json
import time
from contextvars import ContextVar
from copy import copy
from datetime import date, timedelta
from functools import partial
from random import uniform
from uuid import uuid4

import frappe
from rq import get_current_job
from frappe import _
from frappe.utils import getdate, now_datetime

from . import automatic, conditions, events
from .task_registry import step_handler_key

WAIT = "wait_until"
_INTERNAL = object()
PROTECTED = ("deadline_anchor", "wait_generation", "wait_override", "wait_pending", "wait_state", "wait_inputs", "wait_audit")
OPEN = ("waiting", "review")


def _predecessor(version, step):
	deps = {step.parent_step_key} if step.parent_step_key else set()
	if version.schritt_io:
		producers = {r.target: r.step_key for r in version.schritt_io if r.kind == "payload_output"}
		for port in version.schritt_io:
			if port.step_key != step.step_key:
				continue
			if port.kind == "step_input":
				deps.add(port.target)
			elif port.kind == "payload_input" and port.target in producers:
				deps.add(producers[port.target])
	else:
		deps.update(e.depends_on_step_key for e in version.schritt_kanten if e.step_key == step.step_key)
	key = step.deadline_reference or (next(iter(deps)) if len(deps) == 1 else None)
	if key not in deps or key == step.step_key:
		frappe.throw(_("Eindeutigen Vorgänger für {0} auswählen.").format(step.step_key))
	return key


def validate_definition(version):
	specs = {f.fieldname: f.fieldtype for f in version.payload_field_specs or []}
	reopen = [s for s in version.schritte or [] if s.reopen_on_false]
	if reopen:
		step = reopen[0]
		key = (step.step_key or "").strip()
		if len(reopen) != 1 or step.task_type != WAIT or not step.wait_when:
			frappe.throw(_("Nur eine bedingte Wiedervorlage kann erneut geöffnet werden."))
		if (
			any((s.parent_step_key or "").strip() == key for s in version.schritte)
			or any((e.depends_on_step_key or "").strip() == key for e in version.schritt_kanten or [])
			or any(((p.kind or "").strip() == "step_input" and (p.target or "").strip() == key)
				or ((p.kind or "").strip() == "payload_output" and (p.step_key or "").strip() == key) for p in version.schritt_io or [])
		):
			frappe.throw(_("Wiederholbare Wiedervorlagen erlauben keine Folgeschritte oder Ausgaben."))
	for step in version.schritte or []:
		if not (step.deadline_source or step.deadline_reference or step.wait_when or step.task_type == WAIT):
			continue
		if version.runtime_doctype != automatic.INSTANCE:
			frappe.throw(_("Fristen erfordern eine Prozess Instanz."))
		if step.deadline_source == "payload":
			if specs.get(step.deadline_reference) != "Date":
				frappe.throw(_("Deklariertes Datumsfeld für {0} auswählen.").format(step.step_key))
		elif step.deadline_source == "predecessor":
			_predecessor(version, step)
		elif step.deadline_source or step.deadline_reference:
			frappe.throw(_("Ungültiger Fristbezug."))
		if step.task_type == WAIT and (step_handler_key(step) or step.automatisch):
			frappe.throw(_("Wiedervorlagen verwenden ausschließlich den eingebauten Handler."))
		if step.wait_when:
			conditions.validate_row(step, "wait_when")
			_group, rules = conditions.parse(step.wait_when)
			if step.task_type != WAIT or not rules or any(
				r["field"] not in {"payload." + key for key in specs} for r in rules
			):
				frappe.throw(_("Abschlussbedingung benötigt deklarierte Payload-Felder."))


def prepare(engine, doc):
	if doc.doctype != automatic.INSTANCE or not doc.prozess_version:
		return
	version = frappe.get_cached_doc("Prozess Version", doc.prozess_version)
	if not any(s.task_type == WAIT or s.deadline_source for s in version.schritte):
		return
	if engine.is_temporal_backend(doc) and any(s.task_type == WAIT for s in version.schritte):
		frappe.throw(_("Wiedervorlagen erfordern das lokale Backend."))
	old = doc.get_doc_before_save()
	previous = {r.name: r for r in old.aufgaben} if old else {}
	if not old:
		seeds = {s["step_key"]: s for s in engine._build_seed_rows_from_version(
			version.name, doc.get(engine.config.process_type_fieldname)
		)}
		if set(seeds) != {r.step_key for r in doc.aufgaben}:
			frappe.throw(_("Unvollständige Aufgaben."))
	elif set(previous) != {r.name for r in doc.aufgaben}:
		frappe.throw(_("Aufgaben dürfen nicht ersetzt werden."))
	for row in doc.aufgaben:
		before = previous.get(row.name)
		source = before or seeds[row.step_key]
		for field in ("depends_on_json", "parent_step_key", "pflicht"):
			row.set(field, source.get(field))
		step = engine.step_definition(doc, row)
		if not step.deadline_source and row.task_type != WAIT:
			continue
		row.todo = before.todo if before else None
		if doc.flags.wait_write is _INTERNAL and doc.flags.wait_row == row.name:
			continue
		for field in PROTECTED:
			row.set(field, before.get(field) if before else None)
		row.faellig_am = source.get("faellig_am")
		if row.task_type == WAIT:
			for field in ("erfuellt", "erfuellt_am", "erfuellt_von"):
				row.set(field, before.get(field) if before else None)
			row.status = before.status if before else "Offen"


def _date(value):
	try:
		parsed = date.fromisoformat(value)
		if parsed.isoformat() == value:
			return parsed
	except (ValueError, TypeError):
		pass
	frappe.throw(_("Datum im Format JJJJ-MM-TT erwartet."))


def _due_date(engine, doc, step, row, payload):
	if not step.deadline_source:
		if step.reopen_on_false:
			# Keep the original creation-relative date even across overrides.
			if not row.deadline_anchor and not row.wait_override:
				row.deadline_anchor = row.faellig_am
			return row.wait_override or row.deadline_anchor
		return getdate(row.wait_override or row.faellig_am) if row.wait_override or row.faellig_am else None
	if step.deadline_source == "payload":
		raw = payload.get(step.deadline_reference)
		anchor = _date(raw) if raw not in (None, "") else None
	else:
		version = frappe.get_cached_doc("Prozess Version", doc.prozess_version)
		key = _predecessor(version, step)
		parent = next((r for r in doc.aufgaben if r.step_key == key), None)
		if (
			not row.deadline_anchor and parent and parent.erfuellt
			and doc.status == "In Bearbeitung" and engine._is_task_unlocked(doc, parent)
		):
			row.deadline_anchor = getdate()
		anchor = getdate(row.deadline_anchor) if row.deadline_anchor else None
	if row.wait_override:
		return getdate(row.wait_override)
	return anchor + timedelta(days=step.default_faelligkeit_tage or 0) if anchor else None


def _inputs(step, payload):
	if not step.wait_when:
		return {}
	_group, rules = conditions.parse(step.wait_when)
	# JSON distinguishes true from 1, and an absent key from an explicit null.
	keys = {rule["field"][8:] for rule in rules}
	return json.dumps({key: payload[key] for key in keys if key in payload}, sort_keys=True)


def _condition_inputs(doc, row):
	return json.loads(row.wait_inputs) if row.wait_inputs else automatic._payload(doc)


def _other_open_wait(doc, row):
	# A signal addresses one step. Newly released successors still follow normal scheduling.
	return (
		doc.flags.event_wake is _INTERNAL and doc.flags.wait_row != row.name
		and row.name in doc.flags.open_before_wake
	)


def _facts(doc, step):
	from .engine import ProcessPluginRegistry

	checker = ProcessPluginRegistry._wait_checkers.get((doc.prozess_typ, step.step_key.strip()))
	if not checker:
		frappe.throw(_("Keine passende Prüfung für die Wiedervorlage registriert."))
	values = checker(doc)
	if values is None:
		return None
	_group, rules = conditions.parse(step.wait_when)
	keys = {rule["field"][8:] for rule in rules}
	if not isinstance(values, dict) or not keys.issubset(values):
		frappe.throw(_("Unvollständige Prüfung der Wiedervorlage."))
	version = frappe.get_cached_doc("Prozess Version", doc.prozess_version)
	specs = {f.fieldname: f.fieldtype for f in version.payload_field_specs if f.fieldname in keys}
	facts = {key: values[key] for key in keys}
	automatic._check_types(facts, {
		key: kind if kind in automatic.TYPES else "Data" for key, kind in specs.items()
	})
	return facts


def recheck_wait(doc, *, expected_generation=None):
	"""Stage a server-side check for the caller's next save. Lock source records first."""
	from .engine import ProcessEngine

	if doc.doctype != automatic.INSTANCE or not automatic._active(doc):
		return False
	locked = automatic._locked(doc.name)
	if not automatic._active(locked) or locked.prozess_version != doc.prozess_version:
		return False
	engine = ProcessEngine.for_instance(locked)
	for row in locked.aufgaben:
		step = engine.step_definition(locked, row)
		if not step.reopen_on_false or row.wait_state != "done":
			continue
		automatic._authorize(locked, frappe.session.user)
		locked.check_permission("read")
		current = next((r for r in doc.aufgaben if r.name == row.name), None)
		if not current or current.wait_generation != row.wait_generation:
			return False
		if expected_generation is not None and (
			type(expected_generation) is not int or expected_generation != row.wait_generation
		):
			return False
		doc.flags.wait_recheck = (_INTERNAL, row.name, row.wait_generation, frappe.session.user)
		return True
	return False


def _reopen(doc, row, step):
	request = doc.flags.wait_recheck
	if not step.reopen_on_false or request != (_INTERNAL, row.name, row.wait_generation, frappe.session.user):
		return False
	doc.flags.wait_recheck = None
	if not automatic._active(doc):
		frappe.throw(_("Nur laufende Prozesse können eine Wiedervorlage erneut öffnen."))
	values = _facts(doc, step)
	if values is None or conditions.matches(conditions.parse(step.wait_when), {}, values):
		return False
	row.wait_inputs = _inputs(step, values)
	row.wait_override = row.faellig_am = None
	row.erfuellt, row.erfuellt_am, row.erfuellt_von = 0, None, None
	row.status, row.wait_state, row.wait_pending = "Offen", "blocked", 0
	row.wait_generation += 1
	history = json.loads(row.wait_audit or "[]")
	history.append({"event": "reopen_on_false", "generation": row.wait_generation,
		"user": frappe.session.user, "at": str(now_datetime())})
	row.wait_audit = json.dumps(history)
	doc.flags.verify_reopen = (_INTERNAL, row.name, row.wait_generation, row.wait_inputs)
	return True


def verify_reopen(engine, doc):
	"""Check the persisted transition before scheduling any work from this save."""
	request = doc.flags.verify_reopen
	if not request or request[0] is not _INTERNAL:
		return
	doc.flags.verify_reopen = None
	_marker, name, generation, inputs = request
	current = automatic._locked(doc.name)
	row = next((r for r in current.aufgaben if r.name == name), None)
	if not row or not automatic._active(current) or current.prozess_version != doc.prozess_version:
		raise frappe.ValidationError
	step = engine.step_definition(current, row)
	expected = "waiting" if engine._is_task_unlocked(current, row) else "blocked"
	values = _facts(current, step)
	if (
		row.wait_state != expected or row.status != "Offen" or row.erfuellt
		or row.wait_generation != generation or row.wait_inputs != inputs
		or values is None or _inputs(step, values) != inputs
	):
		frappe.throw(_("Prüfergebnis oder Freigabe hat sich beim Speichern geändert."))


def sync(engine, doc):
	if doc.doctype != automatic.INSTANCE or not doc.prozess_version:
		return
	old = doc.get_doc_before_save()
	for row in doc.aufgaben:
		step = engine.step_definition(doc, row)
		if not step.deadline_source and row.task_type != WAIT:
			continue
		reopened = row.wait_state == "done" and _reopen(doc, row, step)
		if row.wait_state in ("done", "cancelled"):
			continue
		payload = automatic._payload(doc)
		due = _due_date(engine, doc, step, row, payload)
		changed = str(row.faellig_am or "") != str(due or "")
		row.faellig_am = due
		if row.task_type != WAIT:
			continue
		ready = automatic._active(doc) and engine._is_task_unlocked(doc, row)
		if not ready:
			if row.wait_state in OPEN:
				row.wait_generation += 1
			row.wait_state, row.wait_pending = "blocked", 0
			continue
		if step.reopen_on_false:
			# Shared payload edits never signal a checked wait, even after re-release.
			if changed or row.wait_state not in OPEN:
				if not reopened:
					row.wait_generation = (row.wait_generation or 0) + 1
				row.wait_state, row.status, row.wait_pending = "waiting", "Offen", 0
			continue
		previous = _inputs(step, automatic._payload(old))
		input_changed = step.wait_when and _inputs(step, payload) != previous
		if input_changed and _other_open_wait(doc, row):
			# Pending jobs and normal deadlines must see their own condition inputs,
			# even when a sibling signal changed the shared instance payload.
			row.wait_inputs = row.wait_inputs or previous
			input_changed = False
		elif input_changed or row.wait_state not in OPEN:
			row.wait_inputs = None
		if changed or row.wait_state not in OPEN or input_changed:
			row.wait_generation = (row.wait_generation or 0) + 1
			row.wait_state = "waiting"
			row.status = "Offen"
			row.wait_pending = int(bool(step.wait_when))


def _due(row):
	return row.wait_state == "waiting" and (
		row.wait_pending or (row.faellig_am and getdate(row.faellig_am) <= getdate())
	)


_JOB = f"{__name__}.execute"
_RUNNING = ContextVar("deadline_running", default=False)
_ATTEMPTS = 3


def _enqueue(name, row_name, generation):
	try:
		frappe.enqueue(_JOB,
			name=name, row_name=row_name, generation=generation)
	except Exception:
		frappe.logger().warning("Could not enqueue wait %s", row_name)


def enqueue_ready(doc):
	if doc.doctype == automatic.INSTANCE and automatic._active(doc):
		for row in doc.aufgaben:
			if row.task_type == WAIT and _due(row) and not _other_open_wait(doc, row):
				frappe.db.after_commit.add(partial(_enqueue, doc.name, row.name, row.wait_generation))


def sweep():
	for row in frappe.get_all("Prozess Aufgabe",
		filters={"parenttype": automatic.INSTANCE, "task_type": WAIT, "wait_state": "waiting"},
		or_filters={"wait_pending": 1, "faellig_am": ["<=", getdate()]},
		fields=["parent", "name", "wait_generation"]):
		_enqueue(row.parent, row.name, row.wait_generation)


def _locked(name, row_name):
	from .engine import ProcessEngine

	doc = automatic._locked(name)
	row = next((r for r in doc.aufgaben if r.name == row_name), None)
	if not automatic._active(doc) or not row or row.task_type != WAIT or row.wait_state not in OPEN:
		return None
	engine = ProcessEngine.for_instance(doc)
	if engine.is_temporal_backend(doc) or not engine._is_task_unlocked(doc, row):
		return None
	return doc, row, engine.step_definition(doc, row)


def _save(doc, row):
	doc.flags.wait_write = _INTERNAL
	doc.flags.wait_row = row.name
	try:
		doc.save()
	finally:
		doc.flags.wait_write = None


def change(name, row_name, action, values):
	locked = _locked(name, row_name)
	if not locked:
		frappe.throw(_("Wiedervorlage ist nicht offen."))
	doc, row, step = locked
	automatic._authorize(doc, frappe.session.user)
	if step.reopen_on_false:
		generation = values.get("wait_generation")
		if type(generation) is not int or generation != row.wait_generation:
			frappe.throw(_("Wiedervorlage wurde geändert. Bitte neu laden."))
	if action == "cancel_wait" and values.get("confirm"):
		row.wait_state = "cancelled"
		row.faellig_am = row.wait_override = None
	elif action == "reschedule":
		row.wait_override = row.faellig_am = _date(values.get("due"))
		row.wait_state = "waiting"
		row.status = "Offen"
	else:
		frappe.throw(_("Ungültige Aktion."))
	row.wait_generation += 1
	row.wait_pending = int(bool(step.wait_when) and not step.reopen_on_false and action == "reschedule")
	_save(doc, row)
	return {"ok": True, "status": doc.status}


def wake(name, step_key, values, *, expected_generation=None):
	"""An event can replace a timer, but cannot override a wait condition or a cancellation."""
	doc = automatic._locked(name)
	automatic._authorize(doc, frappe.session.user)
	rows = [r for r in doc.aufgaben if r.step_key == step_key]
	if len(rows) != 1:
		return
	locked = _locked(name, rows[0].name)
	if not locked:
		return
	doc, row, step = locked
	if step.reopen_on_false:
		if expected_generation is None:
			if not events.bound_delivery(doc.prozess_typ, step_key):
				return
		elif type(expected_generation) is not int or row.wait_generation != expected_generation:
			return
		facts = _facts(doc, step)
		if facts is None or _inputs(step, facts) != _inputs(step, values):
			return
	payload = automatic._payload(doc)
	payload.update(values)
	if step.wait_when and not conditions.matches(conditions.parse(step.wait_when), {}, payload):
		return
	doc.payload_json = frappe.as_json(payload)
	row.wait_inputs = _inputs(step, values) if step.reopen_on_false else None
	row.wait_pending = 0
	row.wait_generation += 1
	row.wait_state = "done"
	row.status = "Erledigt"
	version, generation = doc.prozess_version, row.wait_generation
	doc.flags.event_wake = _INTERNAL
	doc.flags.open_before_wake = {r.name for r in doc.aufgaben if r.wait_state in OPEN}
	try:
		_save(doc, row)
	finally:
		doc.flags.event_wake = None
	_verify_completion(name, row.name, version, generation, event=True)
	return name


def _verify_completion(name, row_name, version, generation, *, event=False):
	"""Recheck the uncommitted record after all save hooks, before successor callbacks."""
	from .engine import ProcessEngine

	doc = automatic._locked(name)
	row = next((r for r in doc.aufgaben if r.name == row_name), None)
	if (
		not automatic._active(doc) or doc.prozess_version != version or not row
		or row.wait_generation != generation or row.wait_state != "done"
		or row.status != "Erledigt" or not row.erfuellt
	):
		raise frappe.ValidationError
	engine = ProcessEngine.for_instance(doc)
	step = engine.step_definition(doc, row)
	payload = automatic._payload(doc)
	due = _due_date(engine, doc, step, row, payload)
	if step.reopen_on_false:
		facts = _facts(doc, step)
		if facts is None or _inputs(step, facts) != row.wait_inputs:
			raise frappe.ValidationError
	if not engine._is_task_unlocked(doc, row) or not (
		conditions.matches(conditions.parse(step.wait_when), {}, _condition_inputs(doc, row))
		if step.wait_when else event or (due and due <= getdate())
	):
		frappe.throw(_("Freigabe, Termin oder Bedingung hat sich beim Speichern geändert."))


def _attempt(name, row_name, generation):
	"""Read everything again under lock, including the original actor."""
	locked = _locked(name, row_name)
	if not locked:
		return
	doc, row, step = locked
	if row.wait_generation != generation or not _due(row):
		return
	worker = frappe.session.user
	try:
		frappe.set_user(doc.started_by)
		automatic._authorize(doc, doc.started_by)
		row.wait_pending = 0
		if not step.reopen_on_false and (
			not step.wait_when or conditions.matches(conditions.parse(step.wait_when), {}, _condition_inputs(doc, row))
		):
			row.wait_state = "done"
			row.status = "Erledigt"
		elif _due(row):
			row.wait_state = "review"
			row.status = "In Arbeit"
		completing = row.wait_state == "done"
		version = doc.prozess_version
		_save(doc, row)
		if completing:
			_verify_completion(name, row_name, version, generation)
		return True
	finally:
		frappe.set_user(worker)


def _conflict(error):
	# Only unwrap Frappe's query exceptions, never a business exception's context.
	if isinstance(error, (frappe.QueryDeadlockError, frappe.QueryTimeoutError)):
		error = error.__cause__ or (error.args and error.args[0])
	return (
		frappe.db.db_type == "mariadb"
		and isinstance(error, (frappe.db.OperationalError, frappe.db.InternalError))
		and bool(error.args) and error.args[0] in (1020, 1205, 1213)
	)


def _transaction_callbacks():
	db = frappe.db
	return db.before_commit, db.after_commit, db.before_rollback, db.after_rollback


def _queue_entry(name, row_name, generation):
	job = getattr(frappe.local, "job", None)
	rq = get_current_job()
	return (
		not _RUNNING.get() and job is not None and rq is not None
		and rq.func_name == "frappe.utils.background_jobs.execute_job"
		and rq.kwargs.get("is_async") is True
		and rq.kwargs.get("method") == job.method == _JOB
		and rq.kwargs.get("kwargs") is job.kwargs
		and job.kwargs == dict(name=name, row_name=row_name, generation=generation)
		and rq.kwargs.get("user") == job.user == frappe.session.user
	)


def _clean_transaction():
	return (
		not frappe.db._disable_transaction_control
		and not frappe.db.transaction_writes
		and not any(manager._functions for manager in _transaction_callbacks())
		and not frappe.local.job.after_job._functions
	)


def _embedded(name, row_name, generation):
	"""A savepoint alone does not undo callback registrations in Frappe."""
	db = frappe.db
	point = "deadline_" + uuid4().hex
	callbacks = [(manager, manager._functions.copy()) for manager in _transaction_callbacks()]
	job = getattr(frappe.local, "job", None)
	if job:
		pending_jobs = job.after_job._functions.copy()
	realtime = copy(getattr(frappe.local, "_realtime_log", None))
	writes = db.transaction_writes
	db.savepoint(point)
	try:
		result = _attempt(name, row_name, generation)
	except Exception as error:
		# Job callbacks are independent of transaction rollback.
		if job:
			job.after_job._functions = pending_jobs
		try:
			db.rollback(save_point=point)
		except Exception as cleanup:
			# InnoDB may already have rolled back the entire transaction.
			# Never roll back a still-active caller transaction on cleanup errors.
			if db.db_type == "mariadb" and not db.sql("SELECT @@in_transaction")[0][0]:
				db.rollback()
			elif hasattr(error, "add_note"):
				error.add_note(f"Deadline savepoint cleanup failed: {type(cleanup).__name__}")
		else:
			# ROLLBACK TO resets the write counter but leaves pending messages.
			db.transaction_writes = writes
			for manager, pending in callbacks:
				manager._functions = pending
			if realtime is None:
				if hasattr(frappe.local, "_realtime_log"):
					del frappe.local._realtime_log
			else:
				frappe.local._realtime_log = realtime
			db.release_savepoint(point)
		raise
	db.release_savepoint(point)
	return result


def _pause(attempt):
	time.sleep(uniform(0.05, 0.1) * attempt)


def _worker(name, row_name, generation):
	if not _clean_transaction():
		return _embedded(name, row_name, generation)
	for attempt in range(1, _ATTEMPTS + 1):
		try:
			return _attempt(name, row_name, generation)
		except Exception as error:
			# after_job runs even on terminal failure, outside DB rollback.
			frappe.local.job.after_job.reset()
			if attempt == _ATTEMPTS or not _conflict(error):
				raise
			frappe.db.rollback()
			frappe.local.request_cache.clear()
			if not _clean_transaction():
				# A rollback hook has started new work.
				raise
			_pause(attempt)


@events.process_work
def execute(name, row_name, generation):
	"""Only the standalone queue job can restart. Frappe commits on success."""
	queued = _queue_entry(name, row_name, generation)
	token = _RUNNING.set(True)
	try:
		if not queued:
			return _embedded(name, row_name, generation)
		try:
			return _worker(name, row_name, generation)
		except frappe.db.InternalError as error:
			# Frappe recursively retries raw InternalError without the job user.
			if not _conflict(error):
				raise
			wrapper = frappe.QueryTimeoutError if error.args[0] == 1205 else frappe.QueryDeadlockError
			raise wrapper(error) from error
	finally:
		_RUNNING.reset(token)
