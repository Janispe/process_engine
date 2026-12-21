// Run after npm ci, npx playwright install chromium and npm run build.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const rpc = "process_engine.process_engine.doctype.prozess_instanz.prozess_instanz.";

async function render(t, { unlocked, withInput = false, linked = false, extensionResponse = { message: [] } }) {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
  await page.addStyleTag({
    path: fileURLToPath(new URL("../process_engine/public/css/process_instance_react.css", import.meta.url)),
  });
  page.setDefaultTimeout(5000);
  page.on("pageerror", (error) => assert.fail(error.message));
  await page.evaluate(({ unlocked, withInput, rpc, extensionResponse, linked }) => {
    window.task = linked ? { task_type: "create_linked_doc", konfig_json: '{"allow_ai_proposals":1}' }
      : { task_type: "manual_check" };
    window.calls = [];
    window.dispatches = 0;
    window.alerts = [];
    window.__ = (text) => text;
    window.frappe = {
      ui: { form: { on() {} } },
      require: (_, ready) => ready?.(),
      db: { get_doc: async () => ({
        schritte: [{ step_key: "check", titel: "Review", ...window.task }],
        schritt_io: withInput ? [{ step_key: "check", kind: "payload_input", target: "edition" }] : [],
        payload_field_specs: [{ fieldname: "edition", fieldtype: "Data" }],
      }) },
      show_alert: ({ message }) => window.alerts.push(message),
      call: async ({ method, args }) => {
        window.calls.push({ method, args });
        if (method === rpc + "get_task_detail_extensions") return extensionResponse;
        if (method === rpc + "get_task_runtime_actions") {
          return { message: {
            unlocked: { row: unlocked },
            actions: { row: linked ? [
              { key: "set_done", primary: true, has_action: true },
              { key: "create_linked", primary: true, has_action: true },
            ] : [{ key: "confirm", has_action: true, disabled: !unlocked }] },
          } };
        }
        if (method === rpc + "get_task_action_dialog") return { message: {
          dialog_revision: "ab".repeat(32), fields: [{ fieldname: "description", label: "Description", reqd: 1 }],
        } };
        if (method !== rpc + "run_task_action") throw new Error(method);
        window.dispatches++;
        if (!linked && window.dispatches === 1) {
          await new Promise((_, reject) => { window.failRequest = () => reject(new Error("retry")); });
        }
      },
    };
  }, { unlocked, withInput, rpc, extensionResponse, linked });
  for (const file of [
    "public/js/process_instance_react.bundle.js",
    "process_engine/doctype/prozess_instanz/prozess_instanz.js",
  ]) {
    await page.addScriptTag({ path: fileURLToPath(new URL("../process_engine/" + file, import.meta.url)) });
  }
  await page.evaluate(async () => {
    window.process_engine ??= {};
    window.process_engine.task_detail_extensions = {
      example(el, { docname, rowName }) { el.textContent = docname + "/" + rowName; },
    };
    window._pe_load_css_once = async () => {};
    await window._pe_render_instance_view({
      get_field: () => ({ $wrapper: { empty() {}, append: (el) => document.body.append(el) } }),
      doc: {
        name: "sample", prozess_version: "v1", payload_json: '{"edition":"print"}',
        aufgaben: [{ name: "row", step_key: "check", ...window.task }],
      },
      reload_doc: async () => {},
    });
  });
  await page.getByText("Alle Schritte", { exact: false }).first().click();
  await page.locator(".tp-step-row").click();
  await page.locator(".td-action").waitFor();
  if (linked) return page;
  const reads = await page.evaluate(() => window.calls);
  assert.deepEqual(reads.sort((a, b) => a.method.localeCompare(b.method)), [
    { method: rpc + "get_task_detail_extensions", args: { docname: "sample" } },
    { method: rpc + "get_task_runtime_actions", args: { docname: "sample", include_state: 1 } },
  ]);
  return page;
}

for (const { scenario, withInput, extensionResponse } of [
  { scenario: "without inputs and with an empty extension list", withInput: false, extensionResponse: { message: [] } },
  { scenario: "with complete inputs and no extension message", withInput: true, extensionResponse: {} },
]) {
  test("locked manual check has no controls " + scenario, async (t) => {
    const page = await render(t, { unlocked: false, withInput, extensionResponse });
    const detail = page.locator(".td-action");
    assert.match(await detail.textContent(), /Wartet auf Freigabe/);
    assert.equal(await detail.locator(".act-checkbox, button, input").count(), 0);
  });
}

test("released check dispatches once while pending and can retry after failure", async (t) => {
  const page = await render(t, { unlocked: true });
  await page.locator(".td-action .act-checkbox").click();
  const submit = page.locator(".td-action .btn.success");
  assert.ok(await submit.isEnabled());
  await submit.evaluate((button) => { button.click(); button.click(); });
  assert.equal(await page.evaluate(() => window.dispatches), 1);
  await page.evaluate(() => window.failRequest());
  await page.waitForFunction(() => window.alerts.includes("retry"));
  await submit.click();
  assert.equal(await page.evaluate(() => window.dispatches), 2);
  const action = {
    method: rpc + "run_task_action",
    args: { docname: "sample", row_name: "row", action_key: "confirm", payload_json: '{"user_values":{}}' },
  };
  assert.deepEqual(await page.evaluate(() => window.calls.slice(2)), [action, action]);
});

test("local task detail extension receives the selected instance and row", async (t) => {
  const page = await render(t, {
    unlocked: true, extensionResponse: { message: [{ bundle: "/assets/example.js", component: "example" }] },
  });
  await page.getByText("sample/row", { exact: true }).waitFor();
});

test("linked dialog submits the selected creation action with its displayed revision", async (t) => {
  const page = await render(t, { unlocked: true, linked: true });
  await page.getByLabel("Description").fill("Review");
  await page.getByRole("button", { name: "Anlegen" }).click();
  await page.waitForFunction(() => window.dispatches === 1);
  assert.deepEqual(await page.evaluate(() => window.calls.at(-1)), {
    method: rpc + "run_task_action",
    args: { docname: "sample", row_name: "row", action_key: "create_linked",
      payload_json: JSON.stringify({ user_values: { description: "Review" }, dialog_revision: "ab".repeat(32) }) },
  });
});
