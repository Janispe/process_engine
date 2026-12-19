"""Local document events. Only identifiers cross the commit and queue boundaries."""

import json
from contextvars import ContextVar
from functools import partial, wraps
from hashlib import sha256

import frappe
from frappe import _

from . import conditions, recurrence, routing

_PROCESS = ContextVar("process_work", default=False)
_BOUND = ContextVar("bound_delivery", default=None)
_INSERT = object()
INSTANCE = "Prozess Instanz"
OUTBOX = "Prozess Ereignis"
TRIGGER = "Prozess Trigger Definition"
RULE_FIELDS = (
	"key", "source_doctype", "source_event", "event_action", "wait_step", "previous_type",
	"event_cause_key", "event_source_key", "payload_template", "input_mapping_json", "visibility_when",
)
JOB = "process_engine.process_engine.processes.events.execute"


def process_work(fn):
	"""Re-enter at each worker entry point, including automatic and deadline jobs."""
	@wraps(fn)
	def guarded(*args, **kwargs):
		token = _PROCESS.set(True)
		try:
			return fn(*args, **kwargs)
		finally:
			_PROCESS.reset(token)

	return guarded


def rule_digest(row):
	# A parent save also touches unrelated child timestamps.
	values = [row.get(field) or "" for field in RULE_FIELDS
		if field not in ("event_cause_key", "event_source_key") or row.get(field)]
	return sha256(json.dumps(values).encode()).hexdigest()


def reserved_pairs(exclude_type=None, *, exclude_row=None):
	from .engine import _PROCESS_RUNTIMES

	def pair(row):
		return (row.source_doctype or "").strip(), (row.key or "").strip()

	taken = {pair(row) for config in _PROCESS_RUNTIMES.values() for row in config.triggers or ()}
	active = frappe.get_all("Prozess Typ", filters={"is_active": 1}, pluck="name")
	others = [name for name in active if name != exclude_type]
	if others:
		rows = frappe.get_all(TRIGGER, filters={
			"parenttype": "Prozess Typ", "parentfield": "triggers", "parent": ["in", others],
		}, fields=["name", "source_doctype", "key"])
		taken.update(pair(row) for row in rows if row.name != exclude_row)
	return taken


def validate_trigger(row):
	action = row.event_action
	if row.get("event_source_key"):
		routing.adapter(row)
	if row.get("event_cause_key"):
		recurrence.provider(row)
	if not row.source_event and not (action or row.wait_step or row.previous_type):
		return
	if (
		not row.source_event or action not in ("start", "wake", "follow_up")
		or bool((row.wait_step or "").strip()) != (action == "wake")
		or bool((row.previous_type or "").strip()) != (action == "follow_up")
	):
		frappe.throw(_("Ereignis, Aktion und Ziel für Trigger {0} prüfen.").format(row.key))
	if row.input_mapping_json:
		mapping = frappe.parse_json(row.input_mapping_json)
		if not isinstance(mapping, dict) or not all(isinstance(v, dict) for v in mapping.values()):
			frappe.throw(_("Ungültiges Ereignis-Mapping."))


def protect_links(doc):
	old = doc.get_doc_before_save()
	if not old and doc.flags.event_insert is _INSERT:
		return
	for key in ("event_identity", "previous_instance"):
		doc.set(key, old.get(key) if old else None)
	if old and old.event_identity:
		for key in ("quelle_doctype", "quelle_name", "prozess_typ"):
			if doc.get(key) != old.get(key):
				frappe.throw(_("Die Ereignisquelle und der Prozesstyp sind unveränderlich."))


@process_work
def _reserve(doc, method, candidates):
	if not frappe.has_permission(INSTANCE, "create"):
		return
	groups = {}
	for row, args in candidates:
		if not _unique(row):
			continue
		receipt = recurrence.identify(doc, method, row)
		if receipt:
			groups.setdefault(receipt, []).append((row, args))
	for receipt, rules in groups.items():
		if recurrence.reserve(doc, receipt, rules):
			frappe.db.after_commit.add(partial(_enqueue, receipt))


def capture(doc, method):
	actor = frappe.session.user
	if (
		_PROCESS.get() or not actor or actor == "Guest" or not doc.name
		or frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch
		or not frappe.db.exists("DocType", TRIGGER, cache=True)
	):
		return
	rows = frappe.get_all(TRIGGER, filters={
		"parenttype": "Prozess Typ", "parentfield": "triggers",
		"source_doctype": doc.doctype, "source_event": method,
	}, fields=["parent", "name", "button_label", *RULE_FIELDS])
	if not rows or not frappe.has_permission(doc.doctype, "read", doc=doc, user=actor):
		return
	candidates = []
	routed = []
	for row in rows:
		if frappe.db.get_value("Prozess Typ", row.parent, "is_active"):
			args = [doc.doctype, doc.name, method, row.parent, row.name, rule_digest(row), actor]
			if row.event_source_key:
				routed.append((row, args))
				continue
			if row.event_cause_key:
				candidates.append((row, args))
				continue
			entry = frappe.get_doc({"doctype": OUTBOX, "event_args": json.dumps(args), "failed": 0})
			# Internal record in the source transaction, without emitting further document events.
			entry.db_insert()
			frappe.db.after_commit.add(partial(_enqueue, entry.name))
	if routed:
		for receipt in routing.capture(doc, method, routed):
			frappe.db.after_commit.add(partial(_enqueue, receipt))
	if candidates:
		_reserve(doc, method, candidates)


def _enqueue(delivery):
	try:
		frappe.enqueue(JOB, delivery=delivery)
	except Exception:
		frappe.logger().warning("Could not enqueue process event %s; pending retry", delivery)


def sweep():
	for delivery in frappe.get_all(OUTBOX, filters={"failed": 0, "consumed": 0}, pluck="name"):
		_enqueue(delivery)


def _unique(row):
	candidates = frappe.get_all(TRIGGER, filters={
		"parenttype": "Prozess Typ", "parentfield": "triggers", "source_doctype": row.source_doctype,
	}, fields=["parent", "key", "name"])
	return [item.name for item in candidates if item.key.strip() == row.key.strip()
		and frappe.db.get_value("Prozess Typ", item.parent, "is_active")] == [row.name]


def _one(filters):
	# A locking read sees the latest committed matches even under repeatable read.
	rows = frappe.db.get_values(INSTANCE, filters, "name", for_update=True)
	return rows[0][0] if len(rows) == 1 else None


@process_work
def execute(delivery):
	"""Consume the locked envelope and its effect in the same worker transaction."""
	for attempt in range(2):
		locked = False
		try:
			raw = frappe.db.get_value(OUTBOX, {"name": delivery, "failed": 0, "consumed": 0}, "event_args", for_update=True)
			if not raw:
				return
			frappe.db.savepoint("event_dispatch")
			locked = True
			result = _dispatch(json.loads(raw))
			if delivery.startswith("repeat-"):
				recurrence.consume(delivery)
			else:
				frappe.db.delete(OUTBOX, {"name": delivery})
			return result
		except routing.AdapterUnavailable:
			# Preserve the locked, verified envelope for the existing outbox sweep.
			frappe.db.rollback(save_point="event_dispatch")
			frappe.logger().warning("Pending event verification %s", delivery)
			return
		except frappe.QueryDeadlockError:
			# MariaDB can reject the locking read after a concurrent start (1020).
			frappe.db.rollback()
			if attempt:
				raise
		except Exception:
			if not locked:
				raise
			# Keep the envelope lock until the failure is durable. A savepoint
			# does not discard callbacks scheduled by a partially executed start.
			frappe.db.rollback(save_point="event_dispatch")
			frappe.db.before_commit.reset()
			frappe.db.after_commit.reset()
			# Do not replay denied or invalid work if permissions later change.
			if delivery.startswith("repeat-"):
				recurrence.consume(delivery, failed=True)
			else:
				frappe.db.set_value(OUTBOX, delivery, "failed", 1)
			frappe.db.commit()
			raise


def _eligible_payload(row, source):
	from . import ProcessTrigger
	from .triggers import _build_payload

	template = (row.payload_template or "").strip()
	trigger = ProcessTrigger(
		key=row.key, source_doctype=source.doctype, button_label=row.button_label,
		payload_builder=lambda src: json.loads(frappe.render_template(template, {"src": src})) if template else {},
		input_mapping=json.loads(row.input_mapping_json or "{}"),
	)
	payload = _build_payload(trigger, source)
	if not conditions.matches(conditions.parse(row.visibility_when), source.as_dict(), payload):
		return
	return payload


def bound_delivery(process_type, step_key):
	return _BOUND.get() == (process_type, step_key)


def _dispatch(event_args):
	from . import deadlines, ensure_process_runtimes_registered

	doctype, name, method, typ, trigger_name, digest, actor, *binding = event_args
	worker = frappe.session.user
	token = _BOUND.set(None)
	try:
		if not actor or actor == "Guest" or not frappe.db.get_value("User", actor, "enabled"):
			raise frappe.PermissionError
		frappe.set_user(actor)
		frappe.clear_cache(user=actor)
		ensure_process_runtimes_registered()
		source = frappe.get_doc(doctype, name, for_update=True)
		source.check_permission("read")
		parent = frappe.get_doc("Prozess Typ", typ, for_update=bool(binding))
		row = next((t for t in parent.triggers if t.name == trigger_name), None)
		if not parent.is_active or not row or row.source_doctype != doctype or row.source_event != method:
			return
		if rule_digest(row) != digest or not _unique(row):
			return
		# Only a bound dispatcher may hand off a verified target without an
		# explicit generation. The legacy wake path below rejects bindings.
		if binding and row.event_action == "wake" and row.get("event_source_key"):
			_BOUND.set((typ, row.wait_step.strip()))
		validate_trigger(row)
		if row.event_source_key:
			return routing.dispatch(source, row, binding, parent)
		payload = _eligible_payload(row, source)
		if payload is None:
			return
		link = {"quelle_doctype": doctype, "quelle_name": name}
		if row.event_action == "wake":
			if binding:
				return
			target = _one({**link, "prozess_typ": typ, "status": "In Bearbeitung", "docstatus": 0})
			if target:
				return deadlines.wake(target, row.wait_step.strip(), payload)
			return
		previous = None
		if row.event_cause_key:
			current = recurrence.tip(source, row)
			if not current or binding != [current, recurrence.digest(payload)]:
				return
			previous = current[0]
			identity = recurrence.digest("follow_up", typ, previous)
		else:
			if binding:
				return
			identity = sha256(json.dumps([doctype, row.key.strip(), name]).encode()).hexdigest()
			if row.event_action == "follow_up":
				previous = _one({**link, "prozess_typ": row.previous_type.strip(),
					"status": ["in", ["Abgeschlossen", "Abgeschlossen (Bypass)"]], "docstatus": ["<", 2]})
				if not previous:
					return
				frappe.get_doc(INSTANCE, previous).check_permission("read")
		return _start(link, typ, identity, previous, payload)
	finally:
		_BOUND.reset(token)
		frappe.set_user(worker)


def _start(link, typ, identity, previous, payload, version=None):
	from . import automatic

	if _one({"event_identity": identity}):
		return
	doc = frappe.get_doc({
		"doctype": INSTANCE, **link, "prozess_typ": typ, "orchestrator_backend": "local",
		"event_identity": identity, "previous_instance": previous, "payload_json": frappe.as_json(payload),
	})
	if version:
		doc.prozess_version = version
	doc.flags.event_insert = _INSERT
	doc.insert()
	return automatic.start(doc.name).name
