import frappe
from frappe.model.document import Document


class ProzessTriggerDefinition(Document):
	def validate(self):
		# Direct child saves do not run the parent controller.
		before = self.get_doc_before_save()
		if self.source_event or (before and before.source_event):
			frappe.only_for("System Manager")

	def on_trash(self):
		if self.source_event:
			frappe.only_for("System Manager")
