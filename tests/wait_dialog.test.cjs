const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const vm = require("node:vm");

test("wait actions preserve unsaved input before opening and submitting", async () => {
	let dirty = true, submit, calls = 0, notices = 0;
	const frm = {
		doc: { name: "sample" },
		is_dirty: () => dirty,
		reload_doc: () => assert.fail("unexpected reload"),
	};
	const frappe = {
		ui: { form: { on() {} } },
		msgprint() { notices++; },
		async call() { calls++; return { message: { fields: [] } }; },
		prompt(fields, callback) { submit = callback; },
	};
	const context = { frappe, __: (text) => text };
	const script = require.resolve("../process_engine/process_engine/doctype/prozess_instanz/prozess_instanz.js");
	vm.runInNewContext(readFileSync(script, "utf8"), context);
	const open = () => context._pe_wait_dialog(frm, { name: "row" }, { key: "reschedule" });
	await open();
	assert.equal(calls, 0);
	dirty = false;
	await open();
	dirty = true;
	await submit({ due: "2030-01-01" });
	assert.equal(calls, 1);
	assert.equal(notices, 2);
});
