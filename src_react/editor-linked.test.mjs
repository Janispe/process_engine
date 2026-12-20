import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

test("linked creation exposes only explicitly selected manual fields", async (t) => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  await page.addScriptTag({
    path: fileURLToPath(new URL("../process_engine/public/js/process_editor_react.bundle.js", import.meta.url)),
  });
  await page.evaluate(() => {
    const fields = ["title", "category"].map(fieldname => ({ fieldname, fieldtype: "Data", label: fieldname }));
    const config = { target_doctype: "Note", allow_ai_proposals: 1, dialog_fields: fields };
    ProcessEditorReact.mount(document.body.appendChild(document.createElement("div")), {
      schritte: [{ step_key: "draft", titel: "Draft", task_type: "create_linked_doc", konfig_json: JSON.stringify(config) }],
      fetchSchema: async () => ({ fields: [{ key: "mapping", widget: "doc_field_mapping" }] }),
      fetchMeta: async () => ({ fields }),
      onPatchStep: (key, patch) => { window.saved = [key, JSON.parse(patch.konfig_json)]; },
    });
  });
  await page.locator(".step-in-anchor").first().evaluate(el =>
    el.parentElement.dispatchEvent(new MouseEvent("mousedown", { bubbles: true })));
  await page.locator(".mapping-edit").click();
  const inputs = page.locator(".mapping-table input[type=checkbox]");
  await inputs.first().check();
  assert.equal(await inputs.count(), 2);
  assert.equal(await inputs.last().isChecked(), false);
  await page.getByRole("button", { name: "Übernehmen" }).click();
  const [key, config] = await page.evaluate(() => window.saved);
  assert.equal(key, "draft");
  assert.deepEqual(config.proposal_fields, ["title"]);
});
