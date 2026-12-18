from frappe.model.document import Document


class ProzessEreignis(Document):
	"""Internal transactional outbox, inaccessible to Desk users."""
