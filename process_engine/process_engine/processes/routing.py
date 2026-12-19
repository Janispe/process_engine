"""Explicit, verified event routing. No fallback to the triggering document."""

from collections import defaultdict
from contextlib import contextmanager
from json import JSONDecodeError

import frappe
from frappe import _

from . import conditions, recurrence
from .recurrence import digest


@contextmanager
def _private_checks():
	"""Do not relay messages from indirect document lookups to the producer."""
	messages = frappe.local.message_log
	start = len(messages)
	try:
		yield
	finally:
		del messages[start:]


def adapter(row):
	from . import ProcessPluginRegistry, ensure_process_runtimes_registered

	ensure_process_runtimes_registered()
	value = ProcessPluginRegistry._event_sources.get(row.event_source_key)
	if (not value or value.trigger_doctype != row.source_doctype
		or row.event_action not in ("wake", "follow_up") or not row.event_cause_key):
		frappe.throw(_("Ungültige Zuordnung zur Prozessquelle."))
	return value


def _references(doc, method, cause, provider):
	from . import EventSourceRef

	refs = defaultdict(set)
	owners = {}
	for ref in provider.resolve(doc, method, cause):
		if not isinstance(ref, EventSourceRef) or not all(
			isinstance(s, str) and s and s.strip() == s for s in (ref.name, ref.evidence)
		):
			raise ValueError
		if owners.setdefault(ref.evidence, ref.name) != ref.name:
			raise ValueError
		refs[ref.name].add(ref.evidence)
	return refs


@_private_checks()
def capture(doc, method, candidates):
	from . import automatic, events

	try:
		automatic._authorize_actor(frappe.session.user)
	except frappe.PermissionError:
		return []
	if not doc.has_permission("read"):
		return []
	groups = defaultdict(list)
	blocked_types = set()
	for row, args in candidates:
		try:
			provider = adapter(row)
			cause = recurrence.provider(row)(doc, method)
			if not isinstance(cause, str) or not cause.strip():
				continue
			refs = _references(doc, method, cause, provider)
		except frappe.QueryDeadlockError:
			raise
		except Exception:
			# Only rules for this type can overlap the failed resolution.
			blocked_types.add(row.parent)
			continue
		for name, evidence in refs.items():
			key = (provider.source_doctype, name, row.parent, cause)
			groups[key].append((row, args, sorted(evidence)))

	pending = []
	for key, rules in sorted(groups.items()):
		doctype, name, typ, cause = key
		if typ in blocked_types:
			continue
		receipt = "repeat-" + digest("route-v1", doc.doctype, doc.name, doctype, name, typ, cause)
		if frappe.db.get_value(events.OUTBOX, receipt, "name"):
			continue
		envelope = None
		if len(rules) == 1:
			row, args, evidence = rules[0]
			if events._unique(row):
				result = _check(doc, row, name, cause, evidence)
				if result:
					envelope = args + ["route-v1", name, cause, evidence, result[0]]
		if recurrence.store(receipt, envelope):
			pending.append(receipt)
	return pending


@_private_checks()
def _check(doc, row, name, cause, evidence):
	from . import EventSourceRef, events

	provider = adapter(row)
	try:
		source = frappe.get_doc(provider.source_doctype, name, for_update=True)
		if source.name != name or not source.has_permission("read"):
			return
		try:
			for token in evidence:
				ref = EventSourceRef(name, token)
				if provider.verify(doc, row.source_event, cause, ref, source) is not True:
					return
		except frappe.QueryDeadlockError:
			raise
		except Exception:
			return
		try:
			payload = events._eligible_payload(row, source)
		except JSONDecodeError:
			return
		if payload is None:
			return
		if row.event_action == "wake":
			target = _wait(source, row, payload)
		else:
			target = _previous(source, row)
		if not target:
			return
		state = digest(provider.version, doc.creation, doc.docstatus, doc.modified,
			source.doctype, source.name, source.creation, source.docstatus, source.modified,
			payload, target)
		return state, source, payload, target
	except (frappe.DoesNotExistError, frappe.PermissionError, frappe.ValidationError):
		return None


def _previous(source, row):
	from . import ProcessEngine, events

	if not frappe.has_permission(events.INSTANCE, "create") or not frappe.has_permission(events.INSTANCE, "write"):
		return
	tip = recurrence.tip(source, row)
	if not tip:
		return
	versions = frappe.db.get_values("Prozess Version", {
		"prozess_typ": row.parent, "runtime_doctype": events.INSTANCE, "is_active": 1,
	}, ["name", "modified", "gueltig_ab", "gueltig_bis"], as_dict=True, for_update=True)
	valid = [v for v in versions if ProcessEngine._valid_on(v, frappe.utils.getdate())]
	if len(valid) == 1:
		return tip[0], valid[0].name, valid[0].modified, tip[1]


def _wait(source, row, values):
	from . import automatic, deadlines, events

	names = frappe.db.get_values(events.INSTANCE, {
		"quelle_doctype": source.doctype, "quelle_name": source.name,
		"prozess_typ": row.parent, "status": "In Bearbeitung", "docstatus": 0,
	}, "name", for_update=True)
	if len(names) != 1:
		return
	doc = automatic._locked(names[0][0])
	if not doc.has_permission("read") or not doc.has_permission("write"):
		return
	rows = [r for r in doc.aufgaben if r.step_key == row.wait_step.strip()]
	if len(rows) != 1:
		return
	locked = deadlines._locked(doc.name, rows[0].name)
	if not locked:
		return
	doc, task, step = locked
	payload = automatic._payload(doc)
	payload.update(values)
	if step.wait_when and not conditions.matches(conditions.parse(step.wait_when), {}, payload):
		return
	return doc.name, doc.prozess_version, task.name, task.wait_generation, step.wait_when, payload


def dispatch(doc, row, binding):
	from . import deadlines, events

	if len(binding) != 5 or binding[0] != "route-v1":
		return
	_, name, cause, evidence, state = binding
	result = _check(doc, row, name, cause, evidence)
	if not result or state != result[0]:
		return
	_, source, payload, target = result
	if row.event_action == "wake":
		return deadlines.wake(target[0], row.wait_step.strip(), payload)
	link = {"quelle_doctype": source.doctype, "quelle_name": source.name}
	identity = digest("follow_up", row.parent, target[0])
	return events._start(link, row.parent, identity, target[0], payload, target[1])
