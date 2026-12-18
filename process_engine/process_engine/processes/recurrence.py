"""One receipt per source, target type and occurrence, independent of rule keys."""

import json
from hashlib import sha256

import frappe
from frappe import _


def digest(*values):
	return sha256(json.dumps(values, default=str, sort_keys=True).encode()).hexdigest()


def provider(row):
	from . import ProcessPluginRegistry, ensure_process_runtimes_registered

	ensure_process_runtimes_registered()
	fn = ProcessPluginRegistry._event_causes.get(row.event_cause_key)
	if row.event_action != "follow_up" or not callable(fn):
		frappe.throw(_("Ungültiger Anlass-Provider für Trigger {0}.").format(row.key))
	return fn


def tip(source, row):
	"""Require one connected, fully closed path, including when both types coincide."""
	from .events import INSTANCE

	root, target = row.previous_type.strip(), row.parent
	nodes = frappe.db.get_values(INSTANCE, {
		"quelle_doctype": source.doctype, "quelle_name": source.name,
		"prozess_typ": ["in", [root, target]],
	}, ["name", "prozess_typ", "previous_instance", "status", "docstatus", "modified"],
		as_dict=True, for_update=True)
	children = {}
	for node in nodes:
		parent = node.previous_instance or None
		if (
			parent in children or node.prozess_typ != (target if parent else root)
			or node.docstatus == 2 or node.status not in ("Abgeschlossen", "Abgeschlossen (Bypass)")
		):
			return
		children[parent] = node
	current = None
	for _index in range(len(nodes)):
		node = children.get(current)
		if not node:
			return  # disconnected cycle or missing parent
		current = node.name
	if current:
		frappe.get_doc(INSTANCE, current, for_update=True).check_permission("read")
		return [current, digest(node.modified, node.status, node.docstatus, source.creation, source.docstatus)]


def reserve(source, method, row, args):
	from .events import OUTBOX, _eligible_payload

	cause = provider(row)(source, method)
	if not isinstance(cause, str) or not cause.strip():
		return
	receipt = "repeat-" + digest(source.doctype, source.name, row.parent, cause)
	# Source writes serialize capture. A replay must never replace a pending binding.
	if frappe.db.get_value(OUTBOX, receipt, "name", for_update=True):
		return
	payload = _eligible_payload(row, source)
	if payload is None:
		return
	previous = tip(source, row)
	if previous:
		args.extend([previous, digest(payload)])
	entry = frappe.get_doc({
		"doctype": OUTBOX, "name": receipt, "owner": "Administrator", "modified_by": "Administrator",
		"event_args": json.dumps(args) if previous else "[]", "consumed": int(not previous), "failed": 0,
	})
	entry.db_insert()
	if previous:
		return entry


def consume(delivery, failed=False):
	from .events import OUTBOX

	# Keep only the opaque receipt. Do not retain actor, source or cause in the envelope.
	frappe.db.set_value(OUTBOX, delivery, {
		"consumed": 1, "failed": int(failed), "event_args": "[]",
	}, update_modified=False)
