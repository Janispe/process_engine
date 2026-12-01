from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Callable, Any

import frappe

from . import automatic, conditions
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, get_datetime, getdate, now_datetime, today

from process_engine.process_engine.integrations.temporal.adapters.process_adapter import (
	ACTION_BYPASS_COMPLETE,
	ACTION_CONFIRM_PRINT_TASK,
	ACTION_CREATE_LINKED_DOC,
	ACTION_EXPORT_FILE_TASK,
	ACTION_GENERATE_PRINT_TASK,
	ACTION_RUN_PYTHON_TASK,
	ACTION_SET_TASK_STATUS,
	get_target_status,
	is_status_action,
	is_task_action,
)
from process_engine.process_engine.integrations.temporal.config import get_default_backend_for_doctype
from process_engine.process_engine.integrations.temporal.orchestrator import (
	dispatch_action_and_wait,
	ensure_workflow_started,
)
from process_engine.process_engine.processes import linked_create
from process_engine.process_engine.processes.task_registry import (
	CreateLinkedDocTaskHandler,
	TASK_TYPE_CREATE_LINKED_DOC,
	TASK_TYPE_MANUAL_CHECK,
	TASK_TYPE_PAPERLESS_EXPORT,
	TASK_TYPE_PRINT_DOCUMENT,
	TaskHandlerContext,
	TaskHandlerRegistry,
	extract_task_config,
	normalize_task_type,
)

STATUS_ABGESCHLOSSEN = "Abgeschlossen"
STATUS_ABGESCHLOSSEN_BYPASS = "Abgeschlossen (Bypass)"
STATUS_IN_BEARBEITUNG = "In Bearbeitung"
STATUS_ABSCHLUSSPRUEFUNG = "Abschlusspruefung"

TODO_STATUS_ERLEDIGT = "Erledigt"
TODO_STATUS_OFFEN = "Offen"
BACKEND_LOCAL = "local"
BACKEND_TEMPORAL = "temporal"


@dataclass
class CompletionCheckResult:
	blockers: list[str]
	warnings: list[str]


def _default_payload_builder(_src: Document) -> dict:
	return {}


@dataclass(frozen=True)
class ProcessTrigger:
	"""Deklariert einen 'Prozess starten'-Button auf einem Quell-Doctype.

	Trigger-ID ist intern f"{source_doctype}::{key}". Der Key muss innerhalb
	desselben Quell-Doctypes eindeutig sein (validiert beim Registry-Lookup).
	"""

	key: str
	source_doctype: str
	button_label: str
	button_group: str = "Workflow"
	payload_builder: Callable[[Document], dict] = _default_payload_builder
	visibility_check: Callable[[Document], bool] | None = None
	# Phase 3: deklaratives Input-Mapping, ueber den payload_builder gelegt.
	# {payload_field: {"kind": "path"|"fixed"|"manual"|"none", "path"?: str, "value"?: any}}.
	# "path" -> path_resolver.resolve_path(source_doctype, source_name, path) (virtuell-bewusst);
	# "fixed" -> value; "manual"/"none" -> Feld bleibt leer (User fuellt es im neuen Formular).
	input_mapping: dict | None = None
	visibility_condition: tuple | None = None


@dataclass(frozen=True)
class ProcessRuntimeConfig:
	doctype: str
	process_version_doctype: str
	process_step_doctype: str
	default_process_type: str
	process_version_runtime_fieldname: str | None = "runtime_doctype"
	process_version_type_fieldname: str | None = "prozess_typ"
	both_process_type: str = "Beide"
	task_fieldname: str = "aufgaben"
	status_fieldname: str = "status"
	process_type_fieldname: str = "prozess_typ"
	process_version_fieldname: str = "prozess_version"
	process_version_label_fieldname: str = "prozess_version_label"
	task_handler_context: TaskHandlerContext = field(default_factory=TaskHandlerContext)
	task_handler_registry: TaskHandlerRegistry = field(default_factory=TaskHandlerRegistry)
	validators: tuple[Callable[[Document], None], ...] = ()
	update_hooks: tuple[Callable[[Document], None], ...] = ()
	completion_blockers: tuple[Callable[[Document], list[str]], ...] = ()
	triggers: tuple[ProcessTrigger, ...] = ()
	# Phase 4: zusaetzlicher Version-Filter fuer datengetriebene Prozesse.
	# Wenn gesetzt (z.B. "mieterwechsel"), filtert _get_active_process_version
	# zusaetzlich nach Prozess Version.prozess_typ. Sonst werden Versionen nur
	# nach runtime_doctype gefiltert.
	process_typ_filter: str | None = None


_PROCESS_RUNTIMES: dict[str, ProcessRuntimeConfig] = {}


def register_process_runtime(config: ProcessRuntimeConfig) -> ProcessRuntimeConfig:
	_PROCESS_RUNTIMES[config.doctype] = config
	return config


def get_process_runtime_config(doctype: str) -> ProcessRuntimeConfig | None:
	return _PROCESS_RUNTIMES.get((doctype or "").strip())


# === Plugin-Registry fuer datengetriebene Prozess-Typen (Phase 4) ===
#
# Domain-Code registriert hier seine Validator/Hook/Handler-Funktionen unter
# einem stabilen plugin_key. Prozess Typ-Docs waehlen via Prozess Plugin Reference
# welche aktiv sind. Damit kann Mutter Prozesstypen via UI definieren, ohne dass
# komplexe Domain-Logik in JSONLogic ausgedrueckt werden muss.


class ProcessPluginRegistry:
	_validators: dict[str, Callable[[Document], None]] = {}
	_update_hooks: dict[str, Callable[[Document], None]] = {}
	_completion_blockers: dict[str, Callable[[Document], list[str]]] = {}
	_custom_handlers: dict[str, Any] = {}  # BaseTaskHandler instances
	_payload_builders: dict[str, Callable[[Document], dict]] = {}
	_tag_builders: dict[str, Callable[[Document, str], list[str]]] = {}

	@classmethod
	def register_validator(cls, key: str, fn: Callable[[Document], None]) -> None:
		cls._validators[key] = fn

	@classmethod
	def register_update_hook(cls, key: str, fn: Callable[[Document], None]) -> None:
		cls._update_hooks[key] = fn

	@classmethod
	def register_completion_blocker(cls, key: str, fn: Callable[[Document], list[str]]) -> None:
		cls._completion_blockers[key] = fn

	@classmethod
	def register_custom_handler(cls, key: str, handler) -> None:
		cls._custom_handlers[key] = handler

	@classmethod
	def register_payload_builder(cls, key: str, fn: Callable[[Document], dict]) -> None:
		cls._payload_builders[key] = fn

	@classmethod
	def register_tag_builder(cls, key: str, fn: Callable[[Document, str], list[str]]) -> None:
		"""Tag-Builder fuer PaperlessExport/PrintDocument-Tasks: signature (doc, variant) -> list[str]."""
		cls._tag_builders[key] = fn

	@classmethod
	def list_keys(cls, kind: str) -> list[str]:
		mapping = {
			"validator": cls._validators,
			"update_hook": cls._update_hooks,
			"completion_blocker": cls._completion_blockers,
			"custom_handler": cls._custom_handlers,
			"payload_builder": cls._payload_builders,
			"tag_builder": cls._tag_builders,
		}
		return sorted(mapping.get(kind, {}).keys())


def _make_jinja_payload_builder(template_str: str) -> Callable[[Document], dict]:
	"""Erzeugt einen payload_builder, der ein Jinja2-Template gegen src auswertet
	und JSON parst. Template muss ein JSON-Objekt zurueckgeben."""
	template = (template_str or "").strip()

	def builder(src: Document) -> dict:
		if not template:
			return {}
		try:
			result_str = frappe.render_template(template, {"src": src, "frappe": frappe})
			data = json.loads(result_str)
			if isinstance(data, dict):
				return data
		except Exception:
			frappe.log_error(
				title="ProcessTrigger: Jinja-Payload-Template-Fehler",
				message=frappe.get_traceback(),
			)
		return {}

	return builder


def _parse_trigger_input_mapping(raw) -> dict | None:
	"""Parst input_mapping_json einer DB-Trigger-Zeile zu einem Dict (oder None)."""
	raw = (raw or "").strip()
	if not raw:
		return None
	try:
		data = json.loads(raw)
	except Exception:
		frappe.log_error(title="Prozess Trigger: input_mapping_json ungueltig", message=str(raw)[:500])
		return None
	return data if isinstance(data, dict) else None


def get_runtime_config_for_typ(prozess_typ_name: str) -> ProcessRuntimeConfig | None:
	"""Baut zur Laufzeit eine ProcessRuntimeConfig aus einem Prozess Typ-Doc.
	Plugins werden aus ProcessPluginRegistry aufgeloest (Code-defined).

	KRITISCH: ProcessPluginRegistry wird beim Import der Domain-Definitions-Module
	befuellt (z.B. processes/definitions/mieterwechsel.py). In einem frischen
	Web-Worker-Request muss der Import zwingend vorher erfolgen, sonst sind
	Validators/Hooks/Handlers leer und Prozess Instanzen wuerden ohne Mieterwechsel-
	Validierung gespeichert. Darum: ensure_process_runtimes_registered() am
	Anfang — idempotent und billig (Modul-Level-Cache)."""
	# Lazy import vermeidet Circular zwischen engine.py und processes/__init__.py
	from process_engine.process_engine.processes import ensure_process_runtimes_registered

	ensure_process_runtimes_registered()
	if not prozess_typ_name:
		return None
	if not frappe.db.exists("Prozess Typ", prozess_typ_name):
		return None
	typ = frappe.get_cached_doc("Prozess Typ", prozess_typ_name)
	if not bool(typ.is_active):
		return None

	def lookup(plugin_refs, registry: dict, kind: str):
		keys = [(r.plugin_key or "").strip() for r in (plugin_refs or [])]
		keys = [k for k in keys if k]
		missing = [k for k in keys if k not in registry]
		if missing:
			frappe.log_error(
				title=f"Prozess Typ {prozess_typ_name}: {kind}-Plugin(s) nicht registriert",
				message=f"Missing: {missing}",
			)
		return tuple(registry[k] for k in keys if k in registry)

	validators = lookup(typ.validators, ProcessPluginRegistry._validators, "validator")
	update_hooks = lookup(typ.update_hooks, ProcessPluginRegistry._update_hooks, "update_hook")
	completion_blockers = lookup(
		typ.completion_blockers, ProcessPluginRegistry._completion_blockers, "completion_blocker"
	)
	custom_handlers_dict = {}
	for r in typ.custom_task_handlers or []:
		k = (r.plugin_key or "").strip()
		if k and k in ProcessPluginRegistry._custom_handlers:
			custom_handlers_dict[k] = ProcessPluginRegistry._custom_handlers[k]

	# Tag-Builder (single, optional) — per Prozess Typ. Default = None faellt
	# auf _default_tag_builder in PaperlessExportTaskHandler/PrintDocumentTaskHandler.
	tag_builder_key = (typ.get("tag_builder_plugin_key") or "").strip()
	tag_builder_fn = ProcessPluginRegistry._tag_builders.get(tag_builder_key) if tag_builder_key else None

	triggers = tuple(
		ProcessTrigger(
			key=(t.key or "").strip(),
			source_doctype=(t.source_doctype or "").strip(),
			button_label=(t.button_label or "").strip(),
			button_group=(t.button_group or "Workflow").strip() or "Workflow",
			payload_builder=_make_jinja_payload_builder(t.payload_template or ""),
			input_mapping=_parse_trigger_input_mapping(t.get("input_mapping_json")),
			visibility_condition=conditions.parse(t.get("visibility_when")),
		)
		for t in (typ.triggers or [])
	)

	return ProcessRuntimeConfig(
		doctype="Prozess Instanz",
		process_version_doctype="Prozess Version",
		process_step_doctype="Prozess Schritt",
		default_process_type=(typ.default_process_type or typ.name).strip(),
		process_version_runtime_fieldname="runtime_doctype",
		process_version_type_fieldname=None,
		both_process_type="Beide",
		task_handler_context=TaskHandlerContext(
			runtime_doctype="Prozess Instanz",
			file_detail_doctype="Prozess Aufgabe Datei",
			file_detail_doctype_field="prozess_doctype",
			file_detail_name_field="prozess_name",
			print_detail_doctype="Prozess Aufgabe Druck",
			print_detail_doctype_field="prozess_doctype",
			print_detail_name_field="prozess_name",
			tag_builder=tag_builder_fn,
			custom_handlers=custom_handlers_dict,
		),
		validators=validators,
		update_hooks=update_hooks,
		completion_blockers=completion_blockers,
		triggers=triggers,
		process_typ_filter=prozess_typ_name,
	)


class BaseProcessDocument(Document):
	def _engine(self) -> "ProcessEngine":
		# Switch fuer datengetriebenen generischen Prozess Instanz Doctype
		if self.doctype == "Prozess Instanz":
			return ProcessEngine.for_instance(self)
		return ProcessEngine.for_doctype(self.doctype)

	def before_insert(self) -> None:
		self._engine().before_insert(self)

	def validate(self) -> None:
		self._engine().validate(self)

	def after_insert(self) -> None:
		self._engine().after_insert(self)

	def on_update(self) -> None:
		self._engine().on_update(self)

	def on_submit(self) -> None:
		self._engine().on_submit(self)


class ProcessEngine:
	def __init__(self, config: ProcessRuntimeConfig):
		self.config = config

	@classmethod
	def for_doctype(cls, doctype: str) -> "ProcessEngine":
		# Prozess Instanz hat kein einzelnes Doctype-weites Config — pro Instanz
		# wird der ProcessTyp gelesen. Aufrufer muss for_instance() oder
		# for_doctype_and_docname() nutzen.
		if (doctype or "").strip() == "Prozess Instanz":
			frappe.throw(
				_("Prozess Instanz ist datengetrieben — nutze ProcessEngine.for_instance(doc) oder for_doctype_and_docname(doctype, docname).")
			)
		config = get_process_runtime_config(doctype)
		if not config:
			frappe.throw(_("Kein Process Runtime fuer Doctype registriert: {0}").format(doctype))
		return cls(config)

	@classmethod
	def for_instance(cls, doc: Document) -> "ProcessEngine":
		"""Engine fuer ein Prozess Instanz-Doc, Config kommt aus doc.prozess_typ."""
		prozess_typ = (doc.get("prozess_typ") or "").strip()
		if not prozess_typ:
			frappe.throw(_("Prozess Instanz ohne prozess_typ — kein Runtime-Config moeglich."))
		config = get_runtime_config_for_typ(prozess_typ)
		if not config:
			frappe.throw(_("Prozess Typ '{0}' existiert nicht oder ist inaktiv.").format(prozess_typ))
		return cls(config)

	@classmethod
	def for_doctype_and_docname(cls, doctype: str, docname: str) -> "ProcessEngine":
		"""Convenience: API-Whitelist-Methoden haben oft nur (doctype, docname)."""
		if (doctype or "").strip() == "Prozess Instanz":
			doc = frappe.get_doc(doctype, docname)
			return cls.for_instance(doc)
		return cls.for_doctype(doctype)

	def before_insert(self, doc: Document) -> None:
		self._ensure_orchestrator_backend_default(doc)
		self._ensure_process_type_default(doc)
		self._ensure_process_version_and_seed_tasks(doc)
		self._ensure_task_detail_rows(doc)

	def validate(self, doc: Document) -> None:
		self._ensure_orchestrator_backend_default(doc)
		self._validate_orchestrator_backend_lock(doc)
		self._ensure_process_type_default(doc)
		self._validate_version_lock(doc)
		automatic.prepare(self, doc)
		for fn in self.config.validators:
			fn(doc)
		self._sync_tasks_with_todos(doc)
		for fn in self.config.update_hooks:
			fn(doc)
		self._validate_bypass_fields(doc)
		self._ensure_task_detail_rows(doc)
		self._sync_task_fulfillment_state(doc)
		self._run_auto_steps(doc)
		self._sync_task_fulfillment_state(doc)
		self._sync_runtime_timestamps(doc)
		if (doc.get(self.config.status_fieldname) or "").strip() in {STATUS_ABGESCHLOSSEN, STATUS_ABGESCHLOSSEN_BYPASS}:
			self.validate_completion(doc)

	def after_insert(self, doc: Document) -> None:
		self._ensure_task_detail_rows(doc)
		rows = linked_create.opted_rows(doc)
		self.sync_linked_create_assignments(doc, rows)
		# Assignments link back to the instance, so on insert they are created only
		# after the parent and its child rows exist.
		for row in rows:
			if row.todo:
				frappe.db.set_value(row.doctype, row.name, "todo", row.todo, update_modified=False)
		if self.is_temporal_backend(doc):
			ensure_workflow_started(doc, actor=frappe.session.user)

	def on_update(self, doc: Document) -> None:
		self._ensure_todos_if_started(doc)
		automatic.enqueue_ready(self, doc)
		if doc.flags.automatic_execution:
			return
		if (doc.get(self.config.status_fieldname) or "").strip() in {
			STATUS_ABSCHLUSSPRUEFUNG,
			STATUS_ABGESCHLOSSEN,
			STATUS_ABGESCHLOSSEN_BYPASS,
		}:
			try:
				self.trigger_paperless_export_for_files(doc)
			except Exception:
				frappe.msgprint(
					_("Paperless-Export ist fehlgeschlagen. Bitte pruefen und erneut ausloesen."),
					indicator="orange",
				)

	def on_submit(self, doc: Document) -> None:
		self.validate_completion(doc)
		self.trigger_paperless_export_for_files(doc)

	def is_temporal_backend(self, doc: Document) -> bool:
		return (doc.get("orchestrator_backend") or "").strip() == BACKEND_TEMPORAL

	def get_completion_blockers(self, docname: str) -> dict:
		doc = frappe.get_doc(self.config.doctype, docname)
		res = self.validate_completion(doc, raise_exception=False)
		return {"blockers": res.blockers, "warnings": res.warnings}

	def get_seed_tasks_preview(self, process_type: str | None = None) -> dict:
		typ = (process_type or "").strip() or self.config.default_process_type
		version = self._get_active_process_version(typ)
		if not version or not version.get("name"):
			frappe.throw(
				_("Keine aktive Prozessversion fuer {0} ({1}) gefunden.").format(self.config.doctype, typ)
			)
		return {
			"prozess_version": version.get("name"),
			"prozess_version_label": (version.get("version_key") or version.get("titel") or "").strip(),
			"tasks": self._build_seed_rows_from_version(version.get("name"), typ),
		}

	def validate_completion(self, doc: Document, *, raise_exception: bool = True) -> CompletionCheckResult:
		result = self._collect_completion_result(doc)
		if raise_exception and result.blockers:
			msg = "<br>".join(f"- {frappe.as_unicode(item)}" for item in result.blockers)
			frappe.throw(_("{0} kann nicht abgeschlossen werden:<br>{1}").format(doc.doctype, msg))
		return result

	def dispatch_workflow_action(self, docname: str, action: str, payload_json: str | None = None, timeout_seconds: int = 5) -> dict:
		doc = frappe.get_doc(self.config.doctype, docname)
		doc.check_permission("write")
		action = (action or "").strip()
		payload = {}
		if payload_json:
			try:
				decoded = json.loads(payload_json)
				if isinstance(decoded, dict):
					payload = decoded
			except Exception:
				payload = {}

		if self.is_temporal_backend(doc):
			if action == ACTION_SET_TASK_STATUS:
				row = self.get_task_row(doc, payload.get("row_name") or payload.get("aufgabe_row_name"))
				if linked_create.opted_config(doc, row):
					linked_create.unavailable()
			return dispatch_action_and_wait(
				doctype=doc.doctype,
				docname=doc.name,
				action=(action or "").strip(),
				payload=payload,
				actor=frappe.session.user,
				timeout_seconds=timeout_seconds,
			)

		try:
			res = self.dispatch_local(doc, action, payload, actor=frappe.session.user)
		except frappe.QueryDeadlockError:
			if action != ACTION_CREATE_LINKED_DOC:
				raise
			raise linked_create.LinkedCreateConflict(
				_("Die Erstellaufgabe wurde gleichzeitig geändert. Bitte neu laden.")
			) from None
		if not res.get("ok"):
			frappe.throw(res.get("message") or _("Workflow-Aktion fehlgeschlagen."))
		doc.reload()
		return {"ok": True, "backend": BACKEND_LOCAL, **res}

	def approve_bypass(self, docname: str, reason: str) -> dict:
		if not _user_can_bypass():
			frappe.throw(_("Nur Hausverwalter oder System Manager duerfen Bypass freigeben."))
		reason_text = (reason or "").strip()
		if not reason_text:
			frappe.throw(_("Bypass-Begruendung ist erforderlich."))
		doc = frappe.get_doc(self.config.doctype, docname)
		doc.check_permission("write")
		doc.db_set("bypass_freigabe", 1, update_modified=False)
		doc.db_set("bypass_begruendung", reason_text, update_modified=False)
		doc.db_set("bypass_freigegeben_von", frappe.session.user, update_modified=False)
		doc.db_set("bypass_freigegeben_am", now_datetime(), update_modified=False)
		return {"ok": True, "bypass_freigabe": 1, "bypass_freigegeben_von": frappe.session.user}

	def get_task_detail(self, docname: str, row_name: str) -> dict:
		doc = frappe.get_doc(self.config.doctype, docname)
		doc.check_permission("read")
		row = self.get_task_row(doc, row_name)
		handler = self._get_task_handler(row)
		handler.seed_detail(self.config.task_handler_context, doc, row, extract_task_config(row))
		return handler.get_detail_ref(self.config.task_handler_context, doc, row)

	def export_file_task_to_paperless(self, docname: str, row_name: str) -> dict:
		doc = frappe.get_doc(self.config.doctype, docname)
		doc.check_permission("write")
		if self.is_temporal_backend(doc):
			return self.dispatch_workflow_action(
				docname=doc.name,
				action=ACTION_EXPORT_FILE_TASK,
				payload_json=json.dumps({"row_name": row_name}, ensure_ascii=True),
			)
		row = self.get_task_row(doc, row_name)
		if automatic.enabled(self, doc, row):
			frappe.throw(_("Diese Aufgabe wird automatisch ausgeführt."))
		if self._has_release_condition(doc, row) or not self._task_visible(doc, row):
			self._require_task_unlocked(doc, row, ACTION_EXPORT_FILE_TASK)
		if normalize_task_type(getattr(row, "task_type", None)) != TASK_TYPE_PAPERLESS_EXPORT:
			frappe.throw(_("Diese Aufgabe ist kein paperless_export Typ."))
		try:
			res = self._get_task_handler(row).export(self.config.task_handler_context, doc, row)
		except Exception:
			context = self.config.task_handler_context
			if context.file_detail_doctype and context.file_detail_doctype_field and context.file_detail_name_field:
				detail_name = frappe.db.get_value(
					context.file_detail_doctype,
					{
						context.file_detail_doctype_field: doc.doctype,
						context.file_detail_name_field: doc.name,
						"aufgabe_row_name": row.name,
					},
					"name",
				)
				if detail_name:
					detail = frappe.get_doc(context.file_detail_doctype, detail_name)
					detail.paperless_status = "Fehler"
					detail.paperless_error = frappe.get_traceback()[-1000:]
					detail.save(ignore_permissions=True)
			raise
		doc.reload()
		return {"ok": True, **(res or {})}

	def generate_print_task_pdf(self, docname: str, row_name: str) -> dict:
		doc = frappe.get_doc(self.config.doctype, docname)
		doc.check_permission("write")
		if self.is_temporal_backend(doc):
			return self.dispatch_workflow_action(
				docname=doc.name,
				action=ACTION_GENERATE_PRINT_TASK,
				payload_json=json.dumps({"row_name": row_name}, ensure_ascii=True),
			)
		row = self.get_task_row(doc, row_name)
		if normalize_task_type(getattr(row, "task_type", None)) != TASK_TYPE_PRINT_DOCUMENT:
			frappe.throw(_("Diese Aufgabe ist kein print_document Typ."))
		res = self._get_task_handler(row).generate_pdf(self.config.task_handler_context, doc, row)
		doc.reload()
		return {"ok": True, **(res or {})}

	def confirm_print_task_filed(self, docname: str, row_name: str, confirmed: int = 1) -> dict:
		doc = frappe.get_doc(self.config.doctype, docname)
		doc.check_permission("write")
		if self.is_temporal_backend(doc):
			return self.dispatch_workflow_action(
				docname=doc.name,
				action=ACTION_CONFIRM_PRINT_TASK,
				payload_json=json.dumps({"row_name": row_name, "confirmed": int(confirmed or 0)}, ensure_ascii=True),
			)
		row = self.get_task_row(doc, row_name)
		if normalize_task_type(getattr(row, "task_type", None)) != TASK_TYPE_PRINT_DOCUMENT:
			frappe.throw(_("Diese Aufgabe ist kein print_document Typ."))
		res = self._get_task_handler(row).confirm_filed(self.config.task_handler_context, doc, row, confirmed)
		doc.reload()
		return {"ok": True, **(res or {})}

	def trigger_paperless_export_for_files(self, doc: Document) -> dict:
		result = {}
		for row in doc.get(self.config.task_fieldname) or []:
			if not row.pflicht or automatic.enabled(self, doc, row) or not self._task_visible(doc, row):
				continue
			if self._has_release_condition(doc, row) and not self._is_task_unlocked(doc, row):
				continue
			if normalize_task_type(getattr(row, "task_type", None)) != TASK_TYPE_PAPERLESS_EXPORT:
				continue
			try:
				result[row.name] = self._get_task_handler(row).export(self.config.task_handler_context, doc, row)
			except Exception:
				continue
		return result

	def get_task_row(self, doc: Document, row_name: str):
		needle = (row_name or "").strip()
		if not needle:
			frappe.throw(_("Aufgabenzeile fehlt."))
		for row in doc.get(self.config.task_fieldname) or []:
			if (row.name or "") == needle:
				return row
		frappe.throw(_("Aufgabenzeile nicht gefunden: {0}").format(needle))

	def dispatch_local(self, doc: Document, action: str, payload: dict[str, Any] | None = None, actor: str = "") -> dict:
		payload = payload or {}
		a = (action or "").strip()
		if int(doc.docstatus or 0) == 2:
			return {"ok": False, "status": doc.status, "docstatus": int(doc.docstatus or 0), "message": "Dokument ist storniert"}
		if is_status_action(a):
			target = get_target_status((doc.status or "").strip(), a)
			if not target:
				return {"ok": False, "status": doc.status, "docstatus": int(doc.docstatus or 0), "message": f"Transition nicht erlaubt: {doc.status} -> {a}"}
			self._persist_status_action(doc, target_status=target, action=a, payload=payload, actor=actor)
			return {"ok": True, "status": doc.status, "docstatus": int(doc.docstatus or 0), "message": f"Status aktualisiert: {doc.status}"}
		if is_task_action(a):
			meta = self._run_task_action(doc, a, payload)
			doc.reload()
			return {"ok": True, "status": doc.status, "docstatus": int(doc.docstatus or 0), "message": f"Task-Aktion ausgefuehrt: {a}", "meta": meta}
		return {"ok": False, "status": doc.status, "docstatus": int(doc.docstatus or 0), "message": f"Unbekannte Aktion: {a}"}

	def _run_task_action(self, doc: Document, action: str, payload: dict[str, Any]) -> dict:
		if action == ACTION_CREATE_LINKED_DOC and doc.doctype == linked_create.INSTANCE:
			return self._create_linked(doc.name, payload)

		doc.flags.from_temporal_activity = True
		row = self.get_task_row(doc, payload.get("row_name") or payload.get("aufgabe_row_name"))
		handler = self._get_task_handler(row)
		is_automatic = automatic.enabled(self, doc, row)
		if is_automatic and action != ACTION_SET_TASK_STATUS:
			frappe.throw(_("Diese Aufgabe wird automatisch ausgeführt."))
		res: dict[str, Any] = {}
		if action == ACTION_SET_TASK_STATUS:
			if linked_create.opted_config(doc, row):
				linked_create.unavailable()
			target_status = (payload.get("status") or "Offen").strip()
			if target_status not in {"Offen", "In Arbeit", "Erledigt"}:
				frappe.throw(f"Ungueltiger Aufgabenstatus: {target_status}")
			if is_automatic and target_status == TODO_STATUS_ERLEDIGT:
				frappe.throw(_("Nur eine erfolgreiche automatische Ausführung schließt diese Aufgabe ab."))
			if target_status == TODO_STATUS_ERLEDIGT and not self._is_task_unlocked(doc, row):
				frappe.throw(_("Aufgabe ist noch nicht freigegeben."))
			row.status = target_status
			doc.save(ignore_permissions=True)
			res = {"status": target_status}
		elif action == ACTION_EXPORT_FILE_TASK:
			self._require_task_unlocked(doc, row, action)
			res = handler.export(self.config.task_handler_context, doc, row) or {}
			doc.reload()
			doc.flags.from_temporal_activity = True
			doc.save(ignore_permissions=True)
		elif action == ACTION_GENERATE_PRINT_TASK:
			self._require_task_unlocked(doc, row, action)
			res = handler.generate_pdf(self.config.task_handler_context, doc, row) or {}
			doc.reload()
			doc.flags.from_temporal_activity = True
			doc.save(ignore_permissions=True)
		elif action == ACTION_CONFIRM_PRINT_TASK:
			self._require_task_unlocked(doc, row, action)
			res = handler.confirm_filed(self.config.task_handler_context, doc, row, int(payload.get("confirmed") or 0)) or {}
			doc.reload()
			doc.flags.from_temporal_activity = True
			doc.save(ignore_permissions=True)
		elif action == ACTION_RUN_PYTHON_TASK:
			self._require_task_unlocked(doc, row, action)
			res = handler.run_action(self.config.task_handler_context, doc, row, payload) or {}
			doc.reload()
			doc.flags.from_temporal_activity = True
			doc.save(ignore_permissions=True)
		elif action == ACTION_CREATE_LINKED_DOC:
			# Phase 5c: erstellt linked doc + schreibt Name in payload_json + Task auf Erledigt.
			# Task-Type-Guard: nur create_linked_doc-Tasks haben die Methode.
			if (row.task_type or "").strip() != TASK_TYPE_CREATE_LINKED_DOC:
				frappe.throw(_("Aktion 'create_linked_doc' ist nur fuer create_linked_doc-Aufgaben verfuegbar."))
			self._require_task_unlocked(doc, row, action)
			res = handler.create_linked_doc(
				self.config.task_handler_context, doc, row,
				user_values=payload.get("user_values") or {},
			) or {}
			doc.reload()
			doc.flags.from_temporal_activity = True
		else:
			frappe.throw(f"Unbekannte Task-Aktion: {action}")
		return res

	def _create_linked(self, docname, payload):
		doc = frappe.get_doc(linked_create.INSTANCE, docname, for_update=True)
		doc.check_permission("write")
		engine = self.for_instance(doc)
		row = engine.get_task_row(doc, payload.get("row_name") or payload.get("aufgabe_row_name"))
		handler = engine._get_task_handler(row)
		if row.task_type != TASK_TYPE_CREATE_LINKED_DOC or automatic.enabled(engine, doc, row):
			linked_create.unavailable()
		values = payload.get("user_values", {})
		if linked_create.opted_config(doc, row):
			with linked_create.request_transaction():
				return engine._execute_linked_create(linked_create.resolve(doc, row), values)
		engine._require_task_unlocked(doc, row, ACTION_CREATE_LINKED_DOC)
		doc.flags.from_temporal_activity = True
		return handler.create_linked_doc(engine.config.task_handler_context, doc, row, user_values=values or {})

	def _execute_linked_create(self, task, values, *, proposal_context=None):
		"""Execute a checked task under the instance lock held by the caller."""
		task.doc.check_permission("read")
		task.doc.check_permission("write")
		handler = self._get_task_handler(task.row)
		if type(handler) is not CreateLinkedDocTaskHandler:
			linked_create.unavailable()
		if proposal_context is not None and (task.doc.orchestrator_backend != BACKEND_LOCAL or proposal_context != task.context):
			linked_create.unavailable()
		effective = task.effective_values(values, proposal=proposal_context is not None, permission="write")
		return handler.create_checked(task, effective)

	def _persist_status_action(self, doc: Document, *, target_status: str, action: str, payload: dict[str, Any], actor: str) -> None:
		doc.flags.from_temporal_activity = True
		doc.status = target_status
		if action == ACTION_BYPASS_COMPLETE:
			reason = (payload.get("reason") or payload.get("begruendung") or "Temporal Bypass").strip()
			doc.bypass_freigabe = 1
			doc.bypass_begruendung = reason
			doc.bypass_freigegeben_von = actor or frappe.session.user
			if not doc.bypass_freigegeben_am:
				doc.bypass_freigegeben_am = frappe.utils.now_datetime()
		if target_status in {STATUS_ABGESCHLOSSEN, STATUS_ABGESCHLOSSEN_BYPASS} and int(doc.docstatus or 0) == 0:
			doc.submit()
		else:
			doc.save(ignore_permissions=True)

	def _ensure_orchestrator_backend_default(self, doc: Document) -> None:
		configured_default = get_default_backend_for_doctype(doc.doctype)
		current = (doc.orchestrator_backend or "").strip()
		if not current:
			doc.orchestrator_backend = configured_default
			return
		if doc.is_new() and current == BACKEND_LOCAL and configured_default == BACKEND_TEMPORAL:
			doc.orchestrator_backend = BACKEND_TEMPORAL

	def _validate_orchestrator_backend_lock(self, doc: Document) -> None:
		if doc.is_new():
			return
		try:
			before = doc.get_doc_before_save()
		except Exception:
			before = None
		if not before:
			return
		before_backend = (getattr(before, "orchestrator_backend", None) or BACKEND_LOCAL).strip()
		current_backend = (doc.orchestrator_backend or BACKEND_LOCAL).strip()
		if before_backend != current_backend:
			frappe.throw(_("Orchestrator Backend darf bei bestehenden Prozessdokumenten nicht geaendert werden."))
		if not self.is_temporal_backend(doc) or getattr(doc.flags, "from_temporal_activity", False):
			return
		before_status = (getattr(before, "status", None) or "").strip()
		current_status = (doc.status or "").strip()
		if before_status != current_status:
			frappe.throw(_("Status darf fuer Temporal-Dokumente nur ueber Workflow-Aktionen geaendert werden."))

	def _ensure_process_type_default(self, doc: Document) -> None:
		fieldname = self.config.process_type_fieldname
		if not (doc.get(fieldname) or "").strip():
			doc.set(fieldname, self.config.default_process_type)

	def _ensure_process_version_and_seed_tasks(self, doc: Document) -> None:
		version_field = self.config.process_version_fieldname
		if (doc.get(version_field) or "").strip():
			self._validate_selected_process_version(doc)
			if not doc.get(self.config.task_fieldname):
				self._seed_tasks_from_process_version(doc)
			return
		version = self._get_active_process_version(doc.get(self.config.process_type_fieldname))
		if not version:
			process_type = (doc.get(self.config.process_type_fieldname) or "").strip() or self.config.default_process_type
			frappe.throw(
				_("Keine aktive Prozessversion fuer {0} ({1}) gefunden.").format(self.config.doctype, process_type)
			)
		doc.set(version_field, version.get("name"))
		doc.set(
			self.config.process_version_label_fieldname,
			(version.get("version_key") or version.get("titel") or "").strip(),
		)
		self._seed_tasks_from_process_version(doc)

	def _require_task_unlocked(self, doc: Document, row, action: str) -> None:
		"""Wirft, wenn die Task durch offene Pflicht-Vorgaenger gesperrt ist.

		Schuetzt alle side-effect Task-Actions (export/generate/confirm/run/create_linked)
		vor Aufrufen via API/Temporal/stale UI vor offenen DAG-Vorgaengern. Status-
		Umschalter haben ihren eigenen Guard im set_task_status-Branch."""
		if not self._task_visible(doc, row) or (
			(row.pflicht or self._has_release_condition(doc, row)) and not self._is_task_unlocked(doc, row)
		):
			frappe.throw(_("Aufgabe ist noch nicht freigegeben (Aktion '{0}').").format(action))

	def _task_filled_payload_fields(self, doc: Document) -> set[str]:
		"""Phase 9: liest payload_output-Zeilen aus schritt_io. Pflicht-Filter
		bleibt: nur Outputs von Pflicht-Schritten zaehlen, sonst kann ein
		optionaler Schritt die reqd-Pflicht heimlich aushebeln.
		"""
		filled: set[str] = set()
		version_name = (doc.get(self.config.process_version_fieldname) or "").strip()
		if not version_name or not frappe.db.exists("Prozess Version", version_name):
			return filled
		try:
			version = frappe.get_cached_doc("Prozess Version", version_name)
		except Exception:
			return filled
		pflicht_step_keys: set[str] = set()
		for schritt in (version.get("schritte") or []):
			if int(schritt.get("pflicht") or 0):
				key = (schritt.get("step_key") or "").strip()
				if key:
					pflicht_step_keys.add(key)
		for row in (version.get("schritt_io") or []):
			if (row.get("kind") or "").strip() != "payload_output":
				continue
			sk = (row.get("step_key") or "").strip()
			if sk not in pflicht_step_keys:
				continue
			target = (row.get("target") or "").strip()
			if target:
				filled.add(target)
		return filled

	def _validate_version_lock(self, doc: Document) -> None:
		self._validate_selected_process_version(doc)
		if doc.is_new():
			return
		try:
			before = doc.get_doc_before_save()
		except Exception:
			before = None
		if not before:
			return
		before_version = (getattr(before, self.config.process_version_fieldname, None) or "").strip()
		before_typ = (getattr(before, self.config.process_type_fieldname, None) or "").strip()
		current_version = (doc.get(self.config.process_version_fieldname) or "").strip()
		current_typ = (doc.get(self.config.process_type_fieldname) or "").strip()
		if before_version and current_version and before_version != current_version:
			frappe.throw(_("Prozessversion darf bei bestehenden Prozessdokumenten nicht geaendert werden."))
		if before_typ and current_typ and before_typ != current_typ:
			frappe.throw(_("Prozess-Typ darf bei bestehenden Prozessdokumenten nicht geaendert werden."))

	def _sync_tasks_with_todos(self, doc: Document) -> None:
		engine_owned = {row.name for row in linked_create.opted_rows(doc)}
		for row in doc.get(self.config.task_fieldname) or []:
			if row.name in engine_owned or not self._task_visible(doc, row):
				continue
			if automatic.enabled(self, doc, row):
				if not doc.is_new():
					self._sync_todo_from_row(doc, row)
				continue
			todo_name = (row.todo or "").strip()
			if todo_name:
				todo_status = frappe.db.get_value("ToDo", todo_name, "status")
				if todo_status == "Closed" and row.status != TODO_STATUS_ERLEDIGT:
					row.status = TODO_STATUS_ERLEDIGT
				elif todo_status in {"Open", "Cancelled", None} and row.status == TODO_STATUS_ERLEDIGT:
					row.status = TODO_STATUS_OFFEN
			self._sync_todo_from_row(doc, row)

	def sync_linked_create_assignments(self, doc: Document, rows) -> None:
		"""Synchronize the assignment identified by each verified Engine row."""
		for row in rows:
			todo = None
			if row.todo and frappe.db.get_value("ToDo", row.todo, "name", for_update=True):
				todo = frappe.get_doc("ToDo", row.todo, for_update=True)
				if (todo.reference_type, todo.reference_name) != (doc.doctype, doc.name):
					linked_create.unavailable()
			if row.verantwortlich:
				self._write_task_assignment(doc, row, todo)
			else:
				if todo and todo.status == "Open":
					todo.status = "Cancelled"
					todo.save(ignore_permissions=True)
				row.todo = None

	def _sync_todo_from_row(self, doc: Document, row) -> None:
		if not doc.name or not row.verantwortlich:
			return
		todo_name = (row.todo or "").strip()
		todo = frappe.get_doc("ToDo", todo_name) if todo_name and frappe.db.exists("ToDo", todo_name) else None
		self._write_task_assignment(doc, row, todo)

	def _write_task_assignment(self, doc, row, todo_doc) -> None:
		if not todo_doc:
			todo_doc = frappe.get_doc(
				{
					"doctype": "ToDo",
					"allocated_to": row.verantwortlich,
					"description": f"{doc.doctype} {doc.name}: {row.aufgabe}",
					"reference_type": doc.doctype,
					"reference_name": doc.name,
					"status": "Open",
					"date": row.faellig_am,
				}
			).insert(ignore_permissions=True)
			row.todo = todo_doc.name
		changed = False
		if todo_doc.allocated_to != row.verantwortlich:
			todo_doc.allocated_to = row.verantwortlich
			changed = True
		if row.faellig_am and str(todo_doc.date or "") != str(row.faellig_am):
			todo_doc.date = row.faellig_am
			changed = True
		target_status = "Closed" if row.status == TODO_STATUS_ERLEDIGT else "Open"
		if todo_doc.status != target_status:
			todo_doc.status = target_status
			changed = True
		if changed:
			todo_doc.save(ignore_permissions=True)

	def _ensure_todos_if_started(self, doc: Document) -> None:
		try:
			before = doc.get_doc_before_save()
		except Exception:
			before = None
		before_status = (getattr(before, "status", None) or "").strip() if before else ""
		current_status = (doc.status or "").strip()
		if current_status != STATUS_IN_BEARBEITUNG and before_status != "":
			return
		if current_status == STATUS_IN_BEARBEITUNG and before_status != STATUS_IN_BEARBEITUNG:
			engine_owned = {row.name for row in linked_create.opted_rows(doc)}
			for row in doc.get(self.config.task_fieldname) or []:
				if row.verantwortlich and row.name not in engine_owned:
					self._sync_todo_from_row(doc, row)

	def _validate_bypass_fields(self, doc: Document) -> None:
		if (doc.status or "").strip() != STATUS_ABGESCHLOSSEN_BYPASS:
			return
		if not doc.bypass_freigabe:
			frappe.throw(_("Bypass-Abschluss erfordert eine Bypass-Freigabe."))
		if not (doc.bypass_begruendung or "").strip():
			frappe.throw(_("Bypass-Abschluss erfordert eine Begruendung."))
		if not _user_can_bypass():
			frappe.throw(_("Nur Hausverwalter oder System Manager duerfen den Bypass-Abschluss durchfuehren."))
		if not doc.bypass_freigegeben_von:
			doc.bypass_freigegeben_von = frappe.session.user
		if not doc.bypass_freigegeben_am:
			doc.bypass_freigegeben_am = get_datetime(now_datetime())

	def _ensure_task_detail_rows(self, doc: Document) -> None:
		if not doc.name:
			return
		if doc.is_new() and not frappe.db.exists(doc.doctype, doc.name):
			return
		for row in doc.get(self.config.task_fieldname) or []:
			if not row.name:
				continue
			self._get_task_handler(row).seed_detail(self.config.task_handler_context, doc, row, extract_task_config(row))

	def _sync_task_fulfillment_state(self, doc: Document) -> None:
		# Spiegelt den Guard aus _ensure_task_detail_rows: vor dem ersten DB-Insert ist
		# die Live-Config einer Aufgabe noch nicht aufloesbar (extract_task_config holt die
		# Prozess Version ueber den noch nicht persistierten Parent). is_fulfilled wuerde dann
		# fuer print_document/paperless ein Detail mit leerem Pflichtfeld anlegen wollen
		# (MandatoryError). Frisch erzeugte Aufgaben sind ohnehin noch nicht erfuellt — der
		# erste Save nach dem Insert synct den Zustand mit aufloesbarer Config.
		if doc.is_new() and not frappe.db.exists(doc.doctype, doc.name):
			return
		for row in doc.get(self.config.task_fieldname) or []:
			if automatic.enabled(self, doc, row):
				continue
			handler = self._get_task_handler(row)
			res = handler.is_fulfilled(self.config.task_handler_context, doc, row)
			fulfilled = bool(res.fulfilled)
			row.erfuellt = 1 if fulfilled else 0
			if fulfilled:
				if not row.erfuellt_am:
					row.erfuellt_am = now_datetime()
				if not row.erfuellt_von:
					row.erfuellt_von = frappe.session.user
			else:
				row.erfuellt_am = None
				row.erfuellt_von = None
			if normalize_task_type(getattr(row, "task_type", None)) != TASK_TYPE_MANUAL_CHECK:
				if fulfilled:
					row.status = TODO_STATUS_ERLEDIGT
				elif (row.status or "").strip() == TODO_STATUS_ERLEDIGT:
					row.status = TODO_STATUS_OFFEN

	def _run_auto_steps(self, doc: Document) -> None:
		"""Fuehrt is_auto-Schritte (z.B. derive) automatisch aus, sobald sie freigegeben
		sind. Fixpunkt-Schleife: der Output eines Auto-Schritts kann den naechsten
		freischalten. Laeuft in validate() VOR dem Save, mutiert nur doc/Row in-memory
		(der laufende Save persistiert) — keine verschachtelten Saves.
		"""
		# Gleiche Guard wie _sync_task_fulfillment_state: vor dem ersten DB-Insert ist die
		# Live-Config einer Aufgabe (extract_task_config ueber die Prozess Version) nicht
		# aufloesbar.
		rows = doc.get(self.config.task_fieldname) or []
		initial = doc.is_new() and not frappe.db.exists(doc.doctype, doc.name)
		if initial and not any(automatic.enabled(self, doc, row) for row in rows):
			return
		progressed, guard = True, 0
		while progressed and guard < 50:
			progressed, guard = False, guard + 1
			for row in rows:
				handler = self._get_task_handler(row)
				if not getattr(handler, "is_auto", False) or automatic.enabled(self, doc, row):
					continue
				if (row.status or "").strip() == TODO_STATUS_ERLEDIGT:
					continue
				if not self._is_task_unlocked(doc, row):
					continue
				# Nicht nur "freigegeben" (DAG), sondern auch "Inputs wirklich da": ein derive
				# darf erst laufen, wenn seine Quelle im Payload steht — sonst wuerde es mit
				# leerem Input vorzeitig abschliessen und spaeter eintreffende Werte ignorieren.
				if initial:
					step = self.step_definition(doc, row)
					if step:
						row.flags.initial_task_config = extract_task_config(step)
				try:
					if not handler.can_auto_run(self.config.task_handler_context, doc, row):
						continue
					handler.run_action(self.config.task_handler_context, doc, row, {})
				except Exception:
					frappe.log_error(
						title="Auto-Run-Schritt fehlgeschlagen",
						message=frappe.get_traceback(),
					)
					continue
				finally:
					if initial:
						row.flags.pop("initial_task_config", None)
				# run_action setzt row.status=Erledigt + payload_set; erfuellt-Flag fuer die
				# Unlock-Kette des naechsten Auto-Schritts nachziehen.
				row.erfuellt = 1
				row.erfuellt_am = row.erfuellt_am or now_datetime()
				row.erfuellt_von = row.erfuellt_von or frappe.session.user
				progressed = True

	def _sync_runtime_timestamps(self, doc: Document) -> None:
		status = (doc.status or "").strip()
		if status == STATUS_IN_BEARBEITUNG and not getattr(doc, "started_at", None):
			doc.started_at = now_datetime()
		if status in {STATUS_ABGESCHLOSSEN, STATUS_ABGESCHLOSSEN_BYPASS}:
			if not getattr(doc, "completed_at", None):
				doc.completed_at = now_datetime()
		else:
			doc.completed_at = None

	def _collect_completion_result(self, doc: Document) -> CompletionCheckResult:
		blockers: list[str] = []
		warnings: list[str] = []
		rows = doc.get(self.config.task_fieldname) or []
		if not rows:
			blockers.append(_("Keine Aufgaben konfiguriert. Bitte Prozessversion pruefen."))
		for row in rows:
			if not self._task_visible(doc, row):
				continue
			if row.pflicht and (row.status or "").strip() != TODO_STATUS_ERLEDIGT:
				blockers.append(_("Pflichtaufgabe offen: {0}").format(row.aufgabe))
			fulfilled = row.erfuellt if automatic.enabled(self, doc, row) else (
				self._get_task_handler(row).is_fulfilled(self.config.task_handler_context, doc, row).fulfilled
			)
			if row.pflicht and not fulfilled:
				blockers.append(_("Pflichtaufgabe fachlich nicht erfuellt: {0}").format(row.aufgabe))
			if row.pflicht and not self._is_task_unlocked(doc, row):
				blockers.append(_("Pflichtaufgabe noch nicht freigegeben: {0}").format(row.aufgabe))
		blockers.extend(self._payload_required_blockers(doc))
		for fn in self.config.completion_blockers:
			blockers.extend(fn(doc))
		return CompletionCheckResult(blockers=blockers, warnings=warnings)

	def _payload_required_blockers(self, doc: Document) -> list[str]:
		"""Completion-Blocker fuer reqd-markierte Payload-Specs.

		Bewusst NICHT in validate() — Pattern wie Mieterwechsel-Domain-Validator:
		strikte Pflichten erst beim Abschluss-Versuch, weil viele reqd-Felder
		erst im Lauf des Prozesses (z.B. ueber create_linked_doc-Tasks) befuellt
		werden. Felder, die durch create_linked_doc-Tasks befuellt werden, sind
		ausgenommen — der Task selbst ist Pflichtaufgabe, das Pflicht-Bit wandert
		dort hin.
		"""
		if doc.doctype != "Prozess Instanz":
			return []
		# Phase 7: Specs leben pro Version, nicht mehr auf dem Typ.
		version_name = (doc.get(self.config.process_version_fieldname) or "").strip()
		if not version_name or not frappe.db.exists("Prozess Version", version_name):
			return []
		version = frappe.get_cached_doc("Prozess Version", version_name)
		reqd_specs = [s for s in (version.payload_field_specs or []) if int(s.reqd or 0)]
		if not reqd_specs:
			return []
		task_filled_fields = self._task_filled_payload_fields(doc)
		blockers: list[str] = []
		for s in reqd_specs:
			fn = (s.fieldname or "").strip()
			if not fn or fn in task_filled_fields:
				continue
			val = doc.payload(fn) if hasattr(doc, "payload") else None
			if val in (None, "", 0):
				blockers.append(_("Pflichtfeld fehlt im Payload: {0}").format(s.label or fn))
		return blockers

	def step_definition(self, doc, row):
		version_name = doc.get(self.config.process_version_fieldname)
		if not version_name or not getattr(row, "step_key", None):
			return None
		try:
			version = frappe.get_cached_doc(self.config.process_version_doctype, version_name)
		except frappe.DoesNotExistError:
			return None
		return next((step for step in version.get("schritte") or [] if step.step_key == row.step_key), None)

	def _task_condition(self, doc, row, field):
		step = self.step_definition(doc, row)
		raw = step.get(field) if step else None
		if not raw:
			return True
		return conditions.matches(conditions.parse(raw), conditions.document_values(doc), conditions.process_payload(doc))

	def _has_release_condition(self, doc, row):
		step = self.step_definition(doc, row)
		return bool(step and conditions.parse(step.get("freigabe_wenn"))[1])

	def _task_visible(self, doc, row):
		return self._task_condition(doc, row, "sichtbar_wenn")

	def _is_task_unlocked(self, doc: Document, row) -> bool:
		step = self.step_definition(doc, row) if row.get("task_type") == TASK_TYPE_CREATE_LINKED_DOC else None
		if step and (step.get("automatisch") or extract_task_config(step).get("allow_ai_proposals")):
			version = frappe.get_cached_doc(self.config.process_version_doctype, doc.get(self.config.process_version_fieldname))
			return linked_create.release_context(self, doc, row, version) is not None
		rows = doc.get(self.config.task_fieldname) or []
		by_key = {r.step_key.strip(): r for r in rows if (r.get("step_key") or "").strip()}
		return self._task_release_context(doc, row, by_key, self._runtime_dependencies) is not None

	def _runtime_dependencies(self, row):
		raw = (row.get("depends_on_json") or "").strip()
		try:
			deps = json.loads(raw) if raw else []
		except (ValueError, TypeError):
			frappe.log_error(
				title="Prozess: depends_on_json defekt",
				message=f"Step {row.step_key}, raw={raw!r}",
			)
			return None
		if not isinstance(deps, list) or any(dep is not None and not isinstance(dep, str) for dep in deps):
			return None
		return [key.strip() for key in [*deps, row.get("parent_step_key")] if key and key.strip()]

	def _task_release_context(self, doc, row, by_key, dependencies, *, strict=False):
		"""Collect completed visible predecessors. Hidden steps still lead to their ancestors."""
		if not self._task_visible(doc, row) or not self._task_condition(doc, row, "freigabe_wenn"):
			return None
		target = (row.step_key or "").strip()
		context = {}
		if not target:
			return context
		pending = [row]
		seen = {target}
		while pending:
			deps = dependencies(pending.pop())
			if deps is None:
				return None
			for key in deps:
				if key in seen:
					continue
				seen.add(key)
				parent = by_key.get(key)
				if parent is None:
					if strict:
						return None
					continue
				if self._task_visible(doc, parent):
					if not parent.erfuellt or (strict and parent.status != TODO_STATUS_ERLEDIGT):
						return None
					context[key] = [parent.name, parent.status, parent.erfuellt_von, str(parent.erfuellt_am or "")]
				pending.append(parent)
		return context

	def _get_active_process_version(self, process_type: str | None) -> dict | None:
		typ = (process_type or "").strip() or self.config.default_process_type
		today_dt = getdate(today())
		filters: dict[str, Any] = {"is_active": 1}
		fields = ["name", "version_key", "titel", "gueltig_ab", "gueltig_bis", "modified"]
		runtime_field = (self.config.process_version_runtime_fieldname or "").strip()
		if runtime_field:
			filters[runtime_field] = self.config.doctype
			fields.append(runtime_field)
		# Phase 4: bei Prozess Instanz zusaetzlich nach prozess_typ filtern, sonst
		# wuerden alle Versionen verschiedener Prozess-Typen kollidieren.
		if (self.config.process_typ_filter or "").strip():
			filters["prozess_typ"] = self.config.process_typ_filter
			fields.append("prozess_typ")
		version_type_field = (self.config.process_version_type_fieldname or "").strip()
		if version_type_field:
			filters[version_type_field] = ("in", [typ, self.config.both_process_type])
			fields.append(version_type_field)
		candidates = frappe.get_all(self.config.process_version_doctype, filters=filters, fields=fields, order_by="modified desc")
		usable: list[dict] = []
		for row in candidates or []:
			if row.get("gueltig_ab") and getdate(row.get("gueltig_ab")) > today_dt:
				continue
			if row.get("gueltig_bis") and getdate(row.get("gueltig_bis")) < today_dt:
				continue
			usable.append(row)
		if not usable:
			return None
		def _sort_key(row: dict) -> tuple:
			if version_type_field:
				return (
					1 if row.get(version_type_field) == typ else 0,
					row.get("gueltig_ab") or "0001-01-01",
					row.get("modified") or "",
				)
			return (row.get("gueltig_ab") or "0001-01-01", row.get("modified") or "")

		usable.sort(key=_sort_key, reverse=True)
		return usable[0]

	def _validate_selected_process_version(self, doc: Document) -> None:
		version_name = (doc.get(self.config.process_version_fieldname) or "").strip()
		if not version_name:
			return
		if not frappe.db.exists(self.config.process_version_doctype, version_name):
			frappe.throw(_("Prozessversion wurde nicht gefunden: {0}").format(version_name))
		runtime_field = (self.config.process_version_runtime_fieldname or "").strip()
		if not runtime_field:
			return
		runtime_doctype = (
			frappe.db.get_value(self.config.process_version_doctype, version_name, runtime_field) or ""
		).strip()
		if runtime_doctype and runtime_doctype != self.config.doctype:
			frappe.throw(
				_("Prozessversion {0} gehoert zu {1}, nicht zu {2}.").format(
					version_name, runtime_doctype, self.config.doctype
				)
			)

	def _seed_tasks_from_process_version(self, doc: Document) -> None:
		if doc.get(self.config.task_fieldname):
			return
		version_name = (doc.get(self.config.process_version_fieldname) or "").strip()
		if not version_name or not frappe.db.exists(self.config.process_version_doctype, version_name):
			frappe.throw(_("Prozessversion fehlt oder existiert nicht fuer {0}.").format(doc.doctype))
		rows = self._build_seed_rows_from_version(version_name, doc.get(self.config.process_type_fieldname))
		if not rows:
			frappe.throw(_("Aktive Prozessversion hat keine Schritte: {0}").format(version_name))
		for row in rows:
			doc.append(self.config.task_fieldname, row)

	def _build_seed_rows_from_version(self, version_name: str, process_type: str | None) -> list[dict]:
		steps = frappe.get_all(
			self.config.process_step_doctype,
			filters={"parenttype": self.config.process_version_doctype, "parent": version_name},
			fields=[
				"step_key",
				"parent_step_key",
				"titel",
				"pflicht",
				"task_type",
				"handler_key",
				"mapping_flag",
				"dokument_typ_tag",
				"print_format",
				"konfig_json",
				"sichtbar_fuer_prozess_typ",
				"default_faelligkeit_tage",
				"standard_verantwortlich_rolle",
				"reihenfolge",
			],
			order_by="reihenfolge asc, idx asc",
		)

		# Phase 9: DAG primaer aus schritt_io ableiten:
		# Deps(T) = {producer von jedem payload_input(T)} ∪ {step_input(T)}.
		# Fallback auf schritt_kanten nur fuer Versionen ohne schritt_io
		# (Migration-only — Phase 10 entfernt das).
		io_rows = frappe.get_all(
			"Prozess Schritt IO",
			filters={"parent": version_name, "parenttype": self.config.process_version_doctype},
			fields=["step_key", "kind", "target"],
		)
		deps_by_step: dict[str, list[str]] = {}
		if io_rows:
			# Producer-Map: payload-field → step_key der writenden Task
			producer_by_field: dict[str, str] = {}
			for row in io_rows:
				if (row.get("kind") or "").strip() == "payload_output":
					target = (row.get("target") or "").strip()
					sk = (row.get("step_key") or "").strip()
					if target and sk:
						producer_by_field[target] = sk
			for row in io_rows:
				sk = (row.get("step_key") or "").strip()
				if not sk:
					continue
				kind = (row.get("kind") or "").strip()
				target = (row.get("target") or "").strip()
				if not target:
					continue
				if kind == "payload_input":
					producer = producer_by_field.get(target)
					if producer and producer != sk:
						deps_by_step.setdefault(sk, []).append(producer)
				elif kind == "step_input":
					if target != sk:
						deps_by_step.setdefault(sk, []).append(target)
		else:
			# Fallback: alte schritt_kanten — Migration-only
			edges = frappe.get_all(
				"Prozess Schritt Kante",
				filters={"parent": version_name, "parenttype": self.config.process_version_doctype},
				fields=["step_key", "depends_on_step_key"],
			)
			for e in edges or []:
				sk = (e.get("step_key") or "").strip()
				dep = (e.get("depends_on_step_key") or "").strip()
				if not sk or not dep:
					continue
				deps_by_step.setdefault(sk, []).append(dep)

		# Pass 1: sichtbare step_keys vorab bestimmen, damit Pass 2 Deps darauf filtern kann
		visible_step_keys: set[str] = {
			(step.get("step_key") or "").strip()
			for step in steps or []
			if self._step_visible(step.get("sichtbar_fuer_prozess_typ"), process_type)
			and (step.get("step_key") or "").strip()
		}

		rows = []
		for step in steps or []:
			if not self._step_visible(step.get("sichtbar_fuer_prozess_typ"), process_type):
				continue
			faellig_am = None
			if step.get("default_faelligkeit_tage") is not None:
				try:
					faellig_am = add_days(today(), int(step.get("default_faelligkeit_tage") or 0))
				except Exception:
					faellig_am = None
			verantwortlich = self._find_default_user_for_role(step.get("standard_verantwortlich_rolle"))
			task_type = normalize_task_type(step.get("task_type"))
			handler_key = (step.get("handler_key") or "").strip() or task_type
			# Phase 10: kein Config-Snapshot mehr auf der Aufgabe — Config wird zur Laufzeit
			# live aus der Prozess Version aufgeloest. Hier nur noch die Vorlagen-Config
			# validieren (frueh fehlschlagen, falls eine Schritt-Konfig kaputt ist).
			self.config.task_handler_registry.get_handler(handler_key=handler_key, task_type=task_type, context=self.config.task_handler_context).validate_config(frappe._dict(step))

			step_key = (step.get("step_key") or "").strip()
			legacy_parent = (step.get("parent_step_key") or "").strip()
			raw_deps = list(deps_by_step.get(step_key, []))
			if legacy_parent and legacy_parent not in raw_deps:
				raw_deps.append(legacy_parent)
			# Filtere Deps auf nur-sichtbare Steps (sonst blockieren Prozess-Varianten an unsichtbaren Steps)
			deps = list(dict.fromkeys(d for d in raw_deps if d in visible_step_keys))
			rows.append(
				{
					"aufgabe": (step.get("titel") or "").strip(),
					"title": (step.get("titel") or "").strip(),
					"status": TODO_STATUS_OFFEN,
					"pflicht": 1 if step.get("pflicht") else 0,
					"task_type": task_type,
					"handler_key": handler_key,
					"step_key": step_key,
					"parent_step_key": legacy_parent,
					"depends_on_json": json.dumps(deps),
					"mapping_flag": (step.get("mapping_flag") or "").strip(),
					"faellig_am": faellig_am,
					"verantwortlich": verantwortlich,
				}
			)
		return rows


	def _step_visible(self, visible_for: str | None, process_type: str | None) -> bool:
		visible = (visible_for or "").strip() or self.config.both_process_type
		typ = (process_type or "").strip() or self.config.default_process_type
		return visible in {self.config.both_process_type, typ}

	def _find_default_user_for_role(self, role_name: str | None) -> str | None:
		role = (role_name or "").strip()
		if not role:
			return None
		rows = frappe.db.sql(
			"""
			SELECT hr.parent
			FROM `tabHas Role` hr
			INNER JOIN `tabUser` u ON u.name = hr.parent
			WHERE hr.role = %(role)s
			  AND u.enabled = 1
			  AND u.user_type = 'System User'
			ORDER BY hr.parent asc
			LIMIT 1
			""",
			{"role": role},
			as_dict=True,
		)
		return (rows[0].get("parent") or "").strip() if rows else None

	def _get_task_handler(self, row) -> Any:
		return self.config.task_handler_registry.get_handler(
			handler_key=(getattr(row, "handler_key", None) or "").strip(),
			task_type=getattr(row, "task_type", None),
			context=self.config.task_handler_context,
		)


def _user_can_bypass() -> bool:
	roles = set(frappe.get_roles(frappe.session.user) or [])
	return bool({"System Manager", "Hausverwalter"}.intersection(roles))
