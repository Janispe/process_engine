const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const vm = require("node:vm");

function desk(call) {
	let refresh;
	const buttons = [];
	const handlers = [];
	const frm = {
		doctype: "Publication",
		doc: { name: "sample", modified: "now" },
		is_new: () => false,
		is_dirty: () => false,
		add_custom_button(label, action) { buttons.push(label); handlers.push(action); },
	};
	const frappe = {
		call, session: { user: "Tester" },
		get_route: () => ["Form", frm.doctype, frm.doc.name],
		show_alert() {}, msgprint() {},
		boot: { process_engine_source_doctypes: [frm.doctype] },
		ui: { form: { on(doctype, event, handler) {
			assert.equal(doctype, frm.doctype);
			assert.equal(event, "refresh");
			refresh = handler;
		} } },
	};
	const storage = new Map();
	const jquery = () => ({
		text() { return this; },
		on(event, click) { this.click = click; return this; },
		appendTo(container) { container.push(this.click); },
	});
	const script = require.resolve("../process_engine/public/js/process_triggers.js");
	vm.runInNewContext(readFileSync(script, "utf8"), { $: jquery, window: { sessionStorage: {
		getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
		removeItem: key => storage.delete(key),
	} }, crypto: require("node:crypto").webcrypto, frappe, __: (text) => text });
	return { buttons, handlers, frappe, frm, refresh() {
		// Desk rebuilds the toolbar on each form refresh.
		buttons.length = handlers.length = 0;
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

function actions(mode, execute) {
	const form = desk(async ({ args }) => args.trigger_id ? execute(args) : { message: [
		{ revision: form.revision, desk_action: mode, button_label: mode, trigger_id: "Publication::check", modified: "now" },
	] });
	form.routes = [];
	form.prompts = [];
	form.frappe.set_route = (...args) => form.routes.push(args);
	form.frappe.confirm = (question, yes) => {
		form.prompts.push(question);
		yes();
		return { $wrapper: { one() {} } };
	};
	return form;
}

test("unanswered start retains its intent through refresh, success releases it", async () => {
	const intents = [];
	const form = actions("Neu starten", async ({ intent }) => {
		intents.push(intent);
		if (intents.length === 1) throw Error("response lost");
		return { message: { open: "result" } };
	});
	for (let i = 0; i < 3; i++) {
		await form.refresh();
		await Promise.all([form.handlers[0](), form.handlers[0]()]);
	}
	assert.equal(intents.length, 3);
	assert.equal(intents[0], intents[1]);
	assert.notEqual(intents[1], intents[2]);
	assert.match(form.prompts[1], /wiederholen/);
	assert.equal(form.routes.length, 2);
});

test("late result on another route cannot navigate away", async () => {
	const form = actions("Starten oder öffnen", async () => {
		form.frappe.get_route = () => ["List", "Publication"];
		return { message: { open: "result" } };
	});
	await form.refresh();
	await form.handlers[0]();
	assert.equal(form.routes.length, 0);
});

test("dirty or changed forms cannot submit", async () => {
	let requests = 0;
	const form = actions("Vorhandenen öffnen", async () => { requests++; });
	await form.refresh();
	form.frm.is_dirty = () => true;
	await form.handlers[0]();
	await form.refresh();
	assert.equal(form.buttons.length, 0);
	assert.equal(requests, 0);
});

test("selection requires an explicit action and retries a lost new start", async () => {
	const intents = [];
	const form = actions("Auswählen", async ({ intent }) => {
		if (!intent) return { message: { choices: [{ name: "One", selection: "one" }], allow_new: true } };
		intents.push(intent);
		if (intents.length === 1) throw Error("lost");
		return { message: { open: "Two" } };
	});
	form.frappe.ui.Dialog = class {
		fields_dict = { choices: { $wrapper: [] } };
		$wrapper = { one() {} };
		show() { this.fields_dict.choices.$wrapper[1](); }
		hide() {}
	};
	await form.refresh();
	await form.handlers[0]();
	await form.handlers[0]();
	assert.equal(intents.length, 2);
	assert.equal(intents[0], intents[1]);
	assert.deepEqual(form.routes, [["Form", "Prozess Instanz", "Two"]]);
});

test("replacing a trigger after a lost response does not replay with the new revision", async () => {
	let requests = 0;
	const form = actions("Neu starten", async () => { requests++; throw Error("lost"); });
	for (const revision of ["original", "replacement"]) {
		form.revision = revision;
		await form.refresh();
		await form.handlers[0]();
	}
	assert.equal(requests, 1);
});

test("declining a failed start retry still allows read-only selection", async () => {
	let starts = 0;
	const form = actions("Auswählen", async ({ intent, selection }) => {
		if (intent) { starts++; throw Error("denied"); }
		if (selection === "one") return { message: { open: "One" } };
		return { message: { choices: [{ name: "One", selection: "one" }], allow_new: true } };
	});
	form.frappe.ui.Dialog = class {
		fields_dict = { choices: { $wrapper: [] } };
		$wrapper = { one() {} };
		show() { this.fields_dict.choices.$wrapper.at(-1)(); }
		hide() {}
	};
	await form.refresh();
	await form.handlers[0]();
	form.frappe.confirm = (_, yes, no) => { no(); return { $wrapper: { one() {} } }; };
	await form.handlers[0]();
	assert.equal(starts, 1);
	assert.deepEqual(form.routes, [["Form", "Prozess Instanz", "One"]]);
});

test("discard a stale rejected request separately before a fresh confirmed start", async () => {
	const requests = [];
	const form = actions("Neu starten", async (args) => {
		requests.push(args);
		if (requests.length === 1) throw Error("stale revision");
		return { message: { open: "Fresh" } };
	});
	form.revision = "original";
	await form.refresh();
	await form.handlers[0]();
	form.revision = "changed";
	await form.refresh();
	await form.handlers[0]();
	assert.equal(requests.length, 1);
	assert.match(form.prompts[1], /verwerfen/);
	await form.handlers[0]();
	assert.match(form.prompts[2], /neuen Vorgang starten/);
	assert.equal(requests.length, 2);
	assert.notEqual(requests[0].intent, requests[1].intent);
	assert.equal(requests[1].revision, "changed");
	assert.deepEqual(form.routes, [["Form", "Prozess Instanz", "Fresh"]]);
});

test("routed triggers never offer producer paths in the mapping dialog", () => {
	const messages = [];
	const context = {
		frappe: {
			ui: { form: { on() {} } },
			msgprint(message) { messages.push(message); },
			call() { assert.fail("unexpected producer field lookup"); },
		},
		__: (message) => message,
	};
	const script = "process_engine/process_engine/doctype/prozess_typ/prozess_typ.js";
	vm.runInNewContext(readFileSync(script, "utf8"), context);
	context._open_trigger_mapping_dialog({}, { source_doctype: "ToDo", event_source_key: "notes" });
	assert.match(messages[0], /JSON.*Prozessquelle/);
});
