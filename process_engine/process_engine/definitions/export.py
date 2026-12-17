"""Administrative bench entry point."""

import frappe

from .schema import TYPE, VERSION, canonical, child, definition, envelope, require, root, segment


def export_type(app, name1, initial_version_key=None):
	frappe.only_for("System Manager")
	base = root(app)
	name = segment(name1)
	keys = frappe.get_all(VERSION, filters={"prozess_typ": name}, pluck="name", order_by="name")
	require(initial_version_key is None or initial_version_key in keys, "Unknown initial version")
	files = {}
	for doctype, key in [(TYPE, name), *((VERSION, key) for key in keys)]:
		doc = frappe.get_doc(doctype, key)
		doc.check_permission("read")
		doc.check_permission("export")
		initial = doctype == VERSION and key == initial_version_key
		record = envelope(app, name, definition(doc), initial)
		path = child(base, *record["source"]["path"].split("/"))
		content = (canonical(record) + "\n").encode()
		if path.exists():
			require(path.read_bytes() == content, f"Refusing to overwrite {path.name}")
		else:
			files[path] = content
	for path, content in files.items():
		path.parent.mkdir(parents=True, exist_ok=True)
		with path.open("xb") as stream:
			stream.write(content)
	return len(files)
