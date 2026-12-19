"""One receipt per source, target type and occurrence, independent of rule keys."""

import json
from hashlib import sha256
from uuid import uuid4

import frappe
from frappe import _


def digest(*values):
	return sha256(json.dumps(values, default=str, sort_keys=True).encode()).hexdigest()


def provider(row):
	from . import ProcessPluginRegistry, ensure_process_runtimes_registered

	loaded = ensure_process_runtimes_registered()
	if not loaded and row.get("event_source_key") and row.event_cause_key not in ProcessPluginRegistry._event_causes:
		from .routing import AdapterUnavailable

		raise AdapterUnavailable("Event cause registration unavailable")
	fn = ProcessPluginRegistry._event_causes.get(row.event_cause_key)
	if not callable(fn) or not (row.event_action == "follow_up" or (row.event_action == "wake" and row.get("event_source_key"))):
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


def identify(source, method, row):
	cause = provider(row)(source, method)
	if isinstance(cause, str) and cause.strip():
		return "repeat-" + digest(source.doctype, source.name, row.parent, cause)


def reserve(source, receipt, rules):
	from .events import OUTBOX, _eligible_payload

	# A replay needs neither a mapping evaluation nor access to a newer tip.
	# This snapshot read is only a shortcut. The insert below arbitrates races.
	if frappe.db.get_value(OUTBOX, receipt, "name"):
		return
	matches = []
	for row, args in rules:
		payload = _eligible_payload(row, source)
		if payload is not None:
			matches.append((row, args, payload))
	previous = None
	if len(matches) == 1:
		row, args, payload = matches[0]
		previous = tip(source, row)
	if not previous:
		return store(receipt, None)
	args.extend([previous, digest(payload)])
	return store(receipt, args)


def store(receipt, args, *, failed=False):
	from .events import OUTBOX

	# Insert first: locking a missing primary key creates conflicting gap locks.
	# Hash-autoname db_insert would retry a duplicate with a different name.
	marker = uuid4().hex
	now = frappe.utils.now_datetime()
	frappe.db.bulk_insert(
		OUTBOX,
		["name", "creation", "modified", "owner", "modified_by", "event_args", "consumed", "failed"],
		[(receipt, now, now, "Administrator", "Administrator", marker, 1, 0)],
		ignore_duplicates=True,
	)
	if frappe.db.get_value(OUTBOX, receipt, "event_args", for_update=True) != marker:
		return
	if not args:
		consume(receipt, failed=failed)
		return
	frappe.db.set_value(OUTBOX, receipt, {
		"event_args": json.dumps(args), "consumed": 0,
	}, update_modified=False)
	return receipt


def consume(delivery, failed=False):
	from .events import OUTBOX

	# Keep only the opaque receipt. Do not retain actor, source or cause in the envelope.
	frappe.db.set_value(OUTBOX, delivery, {
		"consumed": 1, "failed": int(failed), "event_args": "[]",
	}, update_modified=False)
