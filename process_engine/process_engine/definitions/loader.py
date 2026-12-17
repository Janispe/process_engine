"""Load installed consumer definitions after schema synchronization."""

from pathlib import Path

import frappe

from ..processes import ProcessPluginRegistry, ProcessRuntimeConfig, ensure_process_runtimes_registered
from ..processes.engine import _PROCESS_RUNTIMES
from ..processes.task_registry import TaskHandlerContext
from .schema import (
	TYPE, VERSION, canonical, child, definition, digest, envelope, fields, parse, require, root, segment,
)


def _read(path, app, name, doctype):
	record = parse(path.read_text(encoding="utf-8"))
	data = record["definition"]
	initial = record["initial"]
	require(type(initial) is bool, "Invalid initial marker")
	expected = envelope(app, name, data, initial)
	require(canonical(record) == canonical(expected), f"Invalid schema, source or checksum: {path.name}")
	require(path.name == expected["source"]["path"].split("/")[-1], "File name mismatch")
	return frappe.get_doc({"doctype": doctype, **fields(doctype, data)}), record


def _runtime(typ):
	"""Resolve the file's plugins before its type exists in the database."""
	ensure_process_runtimes_registered()
	registry = ProcessPluginRegistry
	handlers = {}
	for table, plugins in (
		("validators", registry._validators),
		("update_hooks", registry._update_hooks),
		("completion_blockers", registry._completion_blockers),
		("custom_task_handlers", registry._custom_handlers),
	):
		for row in typ.get(table):
			key = row.plugin_key
			require(plugins.get(key) is not None, f"Missing plugin: {key}")
			if table == "custom_task_handlers":
				handlers[key] = plugins[key]
	tag = typ.tag_builder_plugin_key
	require(not tag or registry._tag_builders.get(tag) is not None, "Missing tag builder")
	return ProcessRuntimeConfig(
		doctype="Prozess Instanz",
		process_version_doctype=VERSION,
		process_step_doctype="Prozess Schritt",
		default_process_type=typ.default_process_type or typ.name1,
		task_handler_context=TaskHandlerContext(runtime_doctype="Prozess Instanz", custom_handlers=handlers),
	)


def _validate(doc, record, runtime=None):
	# A disposable document supplies the pending type's handler context only
	# during preflight. The real insert uses the unmodified controller.
	probe = frappe.get_doc({"doctype": doc.doctype, **fields(doc.doctype, record["definition"])})
	if runtime and probe.runtime_doctype == runtime.doctype:
		probe._get_runtime_config = lambda: runtime
	probe.validate()
	require(digest(definition(probe)) == record["sha256"], "Controller would change definition")


def _conflict(doctype, key, record, diagnostics):
	site = frappe.get_doc(doctype, key)
	try:
		actual = digest(definition(site))
	except (ValueError, TypeError):
		actual = "invalid"
	if actual != record["sha256"] or (doctype == TYPE and not site.is_active):
		diagnostics.append({
			"event": "conflict", "source": record["source"], "site": actual, "incoming": record["sha256"],
		})
		return True
	return False


def _check_trigger_ids(pending):
	"""Reserve active trigger IDs using the same trimmed pairs as triggers._iter_triggers."""
	incoming = [
		row for doc, _ in pending if doc.doctype == TYPE and doc.is_active for row in doc.triggers
	]
	if not incoming:
		return

	def pair(row):
		return (row.source_doctype or "").strip(), (row.key or "").strip()

	# _runtime registered code runtimes during preflight. Read active DB rows
	# directly so a temporarily missing plugin cannot hide an occupied ID.
	taken = {pair(row) for config in _PROCESS_RUNTIMES.values() for row in config.triggers or ()}
	active = frappe.get_all(TYPE, filters={"is_active": 1}, pluck="name")
	if active:
		rows = frappe.get_all(
			"Prozess Trigger Definition",
			filters={"parenttype": TYPE, "parentfield": "triggers", "parent": ["in", active]},
			fields=["source_doctype", "key"],
		)
		taken.update(pair(row) for row in rows)
	for row in incoming:
		source, key = pair(row)
		require(source and key, "Empty trigger source or key")
		require((source, key) not in taken, f"Duplicate trigger: {source}::{key}")
		taken.add((source, key))


def _plan(app, diagnostics):
	base = root(app)
	pending = []
	seen = set()
	types = set()
	for version in base.glob("*/versions/*.json"):
		folder = child(base, segment(version.parent.parent.name))
		require(child(folder, "type.json").is_file(), f"Missing type.json for {folder.name}")
	for path in sorted(base.glob("*/type.json")):
		name = segment(path.parent.name)
		require(name.casefold() not in types, "Duplicate type name")
		types.add(name.casefold())
		folder = child(base, name)
		typ, record = _read(child(folder, "type.json"), app, name, TYPE)
		_validate(typ, record)
		runtime = _runtime(typ)
		exists = frappe.db.exists(TYPE, name)
		blocked = exists and _conflict(TYPE, name, record, diagnostics)
		if not exists:
			pending.append((typ, record))
		marked = False
		versions = child(folder, "versions")
		for file in sorted(versions.glob("*.json")):
			doc, version = _read(child(versions, file.name), app, name, VERSION)
			key = doc.version_key
			require(key.casefold() not in seen, "Duplicate version key")
			seen.add(key.casefold())
			require(not (marked and version["initial"]), "Multiple initial versions")
			marked |= version["initial"]
			_validate(doc, version, runtime)
			if blocked or not typ.is_active:
				diagnostics.append({"event": "deferred", "source": version["source"]})
			elif frappe.db.exists(VERSION, key):
				_conflict(VERSION, key, version, diagnostics)
			else:
				pending.append((doc, version))
	_check_trigger_ids(pending)
	return pending


def _log(diagnostics):
	# A database error log in this transaction would disappear on migrate rollback.
	if diagnostics:
		path = Path(frappe.get_site_path("logs", "process_definitions.log"))
		path.parent.mkdir(parents=True, exist_ok=True)
		with path.open("a", encoding="utf-8") as stream:
			for entry in diagnostics:
				stream.write(canonical({"time": frappe.utils.now(), **entry}) + "\n")


def import_definitions(app):
	"""Call from a consumer's after_migrate hook. The caller owns the transaction."""
	frappe.only_for("System Manager")
	diagnostics = []
	savepoint = "process_definitions"
	frappe.db.savepoint(savepoint)
	try:
		pending = _plan(app, diagnostics)
		for doc, record in pending:
			doc.insert()
			stored = frappe.get_doc(doc.doctype, doc.name)
			require(digest(definition(stored)) == record["sha256"], "Stored definition changed")
			if doc.doctype == VERSION:
				require(not stored.is_active and not stored.wurde_aktiviert, "Unexpected activation")
		_log(diagnostics)
	except Exception as exc:
		frappe.db.rollback(save_point=savepoint)
		diagnostics.append({"event": "failed", "app": app, "error": type(exc).__name__})
		_log(diagnostics)
		raise
	return len(pending)
