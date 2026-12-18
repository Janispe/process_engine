from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document

from process_engine.process_engine.processes.events import reserved_pairs, rule_digest, validate_trigger
from process_engine.process_engine.processes.conditions import validate_row


def _event_rules(doc):
	"""Compare stored configuration, excluding Frappe bookkeeping and Desk rows."""
	if not doc:
		return []
	return [
		(row.name, rule_digest(row), row.button_label, row.button_group)
		for row in doc.triggers or [] if row.source_event
	]


def _desk_rules(doc):
	if not doc:
		return []
	return [
		(row.name, row.desk_action, rule_digest(row), row.button_label, row.button_group)
		for row in doc.triggers or [] if row.get("desk_action")
	]


class ProzessTyp(Document):
	def validate(self) -> None:
		before = self.get_doc_before_save()
		rules = _event_rules(self) + _desk_rules(self)
		if rules != _event_rules(before) + _desk_rules(before) or (rules and before and self.is_active != before.is_active):
			frappe.only_for("System Manager")
		for row in self.triggers or []:
			validate_row(row, "visibility_when")
			validate_trigger(row)
			if row.get("desk_action"):
				from ...processes import desk
				desk.validate_rule(row)
		self._validate_trigger_uniqueness()
		self._validate_plugin_keys_unique()

	def before_save(self) -> None:
		# Import preflight validates unnamed copies, then checks the whole pending batch.
		if self.is_active and self.triggers:
			self._validate_trigger_uniqueness(reserved_pairs(self.name))

	def _validate_trigger_uniqueness(self, seen=None) -> None:
		if seen is None:
			seen = set()
		for t in self.get("triggers") or []:
			key = (t.source_doctype or "").strip()
			tkey = (t.key or "").strip()
			if not key or not tkey:
				continue
			pair = (key, tkey)
			if pair in seen:
				frappe.throw(
					_("Doppelter Trigger '{0}' auf Quell-Doctype '{1}'.").format(tkey, key)
				)
			seen.add(pair)

	def _validate_plugin_keys_unique(self) -> None:
		for field in ("validators", "update_hooks", "completion_blockers", "custom_task_handlers"):
			seen: set[str] = set()
			for row in self.get(field) or []:
				key = (row.plugin_key or "").strip()
				if not key:
					continue
				if key in seen:
					frappe.throw(
						_("Doppelter Plugin-Key '{0}' im Feld {1}.").format(key, field)
					)
				seen.add(key)
