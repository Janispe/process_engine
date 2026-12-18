import frappe
from frappe.model.document import Document

from process_engine.process_engine.processes.events import reserved_pairs, validate_trigger


class ProzessTriggerDefinition(Document):
	def validate(self):
		# Direct child saves do not run the parent controller.
		before = self.get_doc_before_save()
		if self.source_event or (before and before.source_event):
			frappe.only_for("System Manager")

		validate_trigger(self)
		if self.parent and frappe.db.get_value("Prozess Typ", self.parent, "is_active"):
			if (self.source_doctype.strip(), self.key.strip()) in reserved_pairs(exclude_row=self.name):
				frappe.throw(frappe._("Trigger-Schlüssel bereits vergeben."))

	def on_trash(self):
		if self.source_event:
			frappe.only_for("System Manager")
