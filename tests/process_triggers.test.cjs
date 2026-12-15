const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const vm = require("node:vm");

function desk(call) {
	let refresh;
	const buttons = [];
	const frm = {
		doctype: "Publication",
		doc: { name: "sample" },
		is_new: () => false,
		add_custom_button: (label) => buttons.push(label),
	};
	const frappe = {
		call,
		boot: { process_engine_source_doctypes: [frm.doctype] },
		ui: { form: { on(doctype, event, handler) {
			assert.equal(doctype, frm.doctype);
			assert.equal(event, "refresh");
			refresh = handler;
		} } },
	};
	const script = require.resolve("../process_engine/public/js/process_triggers.js");
	vm.runInNewContext(readFileSync(script, "utf8"), { window: {}, frappe, __: (text) => text });
	return { buttons, refresh() {
		// Desk rebuilds the toolbar on each form refresh.
		buttons.length = 0;
		return refresh(frm);
	} };
}

const eligible = { message: [{ button_label: "Publish" }] };

test("refresh rechecks approval in both directions for the same document", async () => {
	let approved = false;
	const form = desk(async ({ args }) => {
		assert.equal(args.source_name, "sample");
		return approved ? eligible : { message: [] };
	});
	await form.refresh();
	assert.deepEqual(form.buttons, []);
	approved = true;
	await form.refresh();
	assert.deepEqual(form.buttons, ["Publish"]);
	approved = false;
	await form.refresh();
	assert.deepEqual(form.buttons, []);
});

test("a late response cannot restore a revoked trigger", async () => {
	let resolveFirst;
	const form = desk(() => resolveFirst ? { message: [] } : new Promise((resolve) => { resolveFirst = resolve; }));
	const first = form.refresh();
	await form.refresh();
	resolveFirst(eligible);
	await first;
	assert.deepEqual(form.buttons, []);
});
