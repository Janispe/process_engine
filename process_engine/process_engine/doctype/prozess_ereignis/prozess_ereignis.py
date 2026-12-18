import frappe
from frappe.model.document import Document


class ProzessEreignis(Document):
	"""Internal transactional outbox, inaccessible to Desk users."""

	def validate(self):
		# Only the internal transaction writer can create or change envelopes.
		raise frappe.PermissionError

	def on_trash(self):
		if self.name.startswith("repeat-"):
			raise frappe.PermissionError
