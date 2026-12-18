/**
 * Generischer Helper, der "Prozess starten"-Buttons aus der ProcessRuntimeConfig
 * der process_engine-App auf Quell-Doctype-Forms haengt.
 *
 * Verwendung im jeweiligen Quell-Doctype-JS:
 *   frappe.ui.form.on("Mietvertrag", {
 *     refresh(frm) { process_engine.process_triggers.attach_to_form(frm); }
 *   });
 *
 * Der Server-Endpoint get_triggers_for_source liefert pro Quell-Doctype die
 * sichtbaren/erlaubten Trigger; build_trigger_payload baut die new_doc-Defaults
 * fuer den konkreten Source-Doc.
 */
(function () {
	window.process_engine = window.process_engine || {};
	// Backward-Compat-Alias: bestehender hausverwaltung-Code kann weiter ueber
	// window.hausverwaltung.process_triggers darauf zugreifen.
	window.hausverwaltung = window.hausverwaltung || {};

	// Only the latest refresh may add buttons to a form.
	const pending = new WeakMap();

	async function _fetch_triggers(doctype, name) {
		const { message } = await frappe.call({
			method: "process_engine.process_engine.processes.triggers.get_triggers_for_source",
			args: { source_doctype: doctype, source_name: name || null },
		});
		return message || [];
	}

	const busy = new WeakSet();

	function current(frm, request, name, trigger) {
		const [view, doctype, docname] = frappe.get_route();
		return view === "Form" && doctype === frm.doctype && docname === name
			&& pending.get(frm) === request && frm.doc.name === name && !frm.is_new()
			&& !frm.is_dirty() && frm.doc.docstatus !== 2 && frm.doc.modified === trigger.modified;
	}

	function confirmAction(question) {
		return new Promise((resolve) => {
			const dialog = frappe.confirm(question,
				() => resolve(true), () => resolve(false));
			dialog.$wrapper.one("hidden.bs.modal", () => resolve(false));
		});
	}

	function choose(result) {
		return new Promise((resolve) => {
			const dialog = new frappe.ui.Dialog({
				title: __("Vorgang auswählen"),
				fields: [{ fieldtype: "HTML", fieldname: "choices" }],
			});
			function option(label, value) {
				$('<button type="button" class="btn btn-default btn-block"></button>')
					.text(label).on("click", () => {
						resolve(value);
						dialog.hide();
					}).appendTo(dialog.fields_dict.choices.$wrapper);
			}
			for (const item of result.choices) option(item.name + " · " + item.status, item.selection);
			if (result.allow_new) option(__("Neu starten"), "new");
			dialog.$wrapper.one("hidden.bs.modal", () => resolve(null));
			dialog.show();
		});
	}

	async function runAction(frm, request, name, trigger) {
		if (busy.has(frm)) return;
		busy.add(frm);
		try {
			const valid = () => current(frm, request, name, trigger);
			const start = trigger.desk_action === "Neu starten";
			if (!valid()) return frappe.msgprint(__("Bitte speichern und das Formular neu laden."));
			const key = JSON.stringify(["desk-start", frappe.session.user, trigger.trigger_id, frm.doctype, name]);
			const pendingStart = JSON.parse(window.sessionStorage.getItem(key) || "null");
			const picker = trigger.desk_action === "Auswählen";
			const changed = pendingStart && pendingStart.revision !== trigger.revision;
			if (changed && trigger.desk_action !== "Vorhandenen öffnen") {
				const discard = await confirmAction(__(
					"Regel oder Quelle geändert. Der letzte Start könnte erfolgreich gewesen sein. " +
					"Haben Sie die vorhandenen Vorgänge geprüft und möchten die gespeicherte Anfrage verwerfen? " +
					"Dies startet keinen Vorgang."
				));
				if (!valid()) return;
				if (discard) {
					window.sessionStorage.removeItem(key);
					frappe.show_alert(__("Anfrage verworfen. Für eine neue Aktion erneut klicken."));
					return;
				}
				if (!picker) return;
			}
			let create = start || trigger.desk_action === "Starten oder öffnen";
			if (pendingStart && !changed) {
				create = await confirmAction(__("Ergebnis des letzten Starts unbekannt. Dieselbe Startanfrage wiederholen?"));
				if (!create && !picker) return;
			} else if (start && !await confirmAction(__("Einen neuen Vorgang starten?"))) return;
			let selection;
			while (valid()) {
				const args = { trigger_id: trigger.trigger_id, source_name: name, revision: trigger.revision };
				if (create) {
					args.intent = pendingStart?.intent || Array.from(crypto.getRandomValues(new Uint8Array(16)),
						(byte) => byte.toString(16).padStart(2, "0")).join("");
					window.sessionStorage.setItem(key, JSON.stringify({
						intent: args.intent, revision: trigger.revision,
					}));
				}
				if (selection) args.selection = selection;
				const { message } = await frappe.call({
					method: "process_engine.process_engine.processes.desk.execute", args,
				});
				if (args.intent && (message?.open || message?.choices || message?.unavailable)) {
					window.sessionStorage.removeItem(key);
				}
				if (!valid()) return;
				if (message.open) return frappe.set_route("Form", "Prozess Instanz", message.open);
				if (pendingStart) message.allow_new = false;
				if (!message.choices?.length && !message.allow_new) {
					return frappe.msgprint(__("Kein passender Vorgang zum Öffnen verfügbar."));
				}
				const choice = await choose(message);
				if (!choice || !valid()) return;
				create = choice === "new";
				if (create && !await confirmAction(__("Einen neuen Vorgang starten?"))) return;
				selection = create ? null : choice;
			}
		} finally {
			busy.delete(frm);
		}
	}

	async function attach_to_form(frm) {
		if (!frm) return;
		const request = {};
		pending.set(frm, request);
		if (frm.is_new()) return;
		const name = frm.doc.name;
		let triggers;
		try {
			triggers = await _fetch_triggers(frm.doctype, name);
		} catch (err) {
			console.error("process_engine.process_triggers: fetch failed", err);
			return;
		}
		if (pending.get(frm) !== request || frm.doc.name !== name) return;
		for (const t of triggers) {
			if (t.desk_action && !current(frm, request, name, t)) continue;
			frm.add_custom_button(
				__(t.button_label),
				async () => {
					try {
						if (t.desk_action) return await runAction(frm, request, name, t);
						const { message: payload } = await frappe.call({
							method: "process_engine.process_engine.processes.triggers.build_trigger_payload",
							args: { trigger_id: t.trigger_id, source_name: frm.doc.name },
						});
						frappe.new_doc(t.target_doctype, payload || {});
					} catch (err) {
						console.error("process_engine.process_triggers: build_payload failed", err);
						frappe.show_alert(
							{ message: __("Prozess konnte nicht gestartet werden."), indicator: "red" },
							5
						);
					}
				},
				__(t.button_group || "Workflow")
			);
		}
	}

	const api = { attach_to_form };
	window.process_engine.process_triggers = api;
	// Legacy alias — wird genutzt von Code aus der hausverwaltung-App-Zeit
	window.hausverwaltung.process_triggers = api;

	// Self-Registration: haengt fuer jeden Source-Doctype aus frappe.boot ein
	// refresh-Hook ein, der attach_to_form aufruft. Damit muss kein Source-
	// Doctype-JS mehr explizit attach_to_form() rufen.
	//
	// Race-Safety: zweifacher Aufruf — sofort UND nach after_ajax — mit Set-Dedup.
	const _registered_doctypes = new Set();

	function _register_process_trigger_forms() {
		const source_doctypes = (frappe.boot || {}).process_engine_source_doctypes || [];
		for (const dt of source_doctypes) {
			if (!dt || _registered_doctypes.has(dt)) continue;
			_registered_doctypes.add(dt);
			frappe.ui.form.on(dt, "refresh", (frm) => {
				return window.process_engine?.process_triggers?.attach_to_form(frm);
			});
		}
	}

	_register_process_trigger_forms();
	if (typeof frappe.after_ajax === "function") {
		frappe.after_ajax(_register_process_trigger_forms);
	}
})();
