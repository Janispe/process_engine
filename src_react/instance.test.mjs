// Run after npm ci, npx playwright install chromium and npm run build.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

async function render(t, { unlocked, withInput = false }) {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
  await page.addStyleTag({
    path: fileURLToPath(new URL("../process_engine/public/css/process_instance_react.css", import.meta.url)),
  });
  page.setDefaultTimeout(5000);
  page.on("pageerror", (error) => assert.fail(error.message));
  await page.evaluate(({ unlocked, withInput }) => {
    window.dispatches = 0;
    window.alerts = [];
    window.__ = (text) => text;
    window.frappe = {
      ui: { form: { on() {} } },
      require: (_, ready) => ready(),
      db: { get_doc: async () => ({
        schritte: [{ step_key: "check", titel: "Review", task_type: "manual_check" }],
        schritt_io: withInput ? [{ step_key: "check", kind: "payload_input", target: "edition" }] : [],
        payload_field_specs: [{ fieldname: "edition", fieldtype: "Data" }],
      }) },
      show_alert: ({ message }) => window.alerts.push(message),
      call: async ({ method }) => {
        if (method.endsWith(".get_task_runtime_actions")) {
          return { message: {
            unlocked: { row: unlocked },
            actions: { row: [{ key: "confirm", has_action: true, disabled: !unlocked }] },
          } };
        }
        if (!method.endsWith(".run_task_action")) throw new Error(method);
        window.dispatches++;
        if (window.dispatches === 1) {
          await new Promise((_, reject) => { window.failRequest = () => reject(new Error("retry")); });
        }
      },
    };
  }, { unlocked, withInput });
  for (const file of [
    "public/js/process_instance_react.bundle.js",
    "process_engine/doctype/prozess_instanz/prozess_instanz.js",
  ]) {
    await page.addScriptTag({ path: fileURLToPath(new URL("../process_engine/" + file, import.meta.url)) });
  }
  await page.evaluate(async () => {
    window._pe_load_css_once = async () => {};
    await window._pe_render_instance_view({
      get_field: () => ({ $wrapper: { empty() {}, append: (el) => document.body.append(el) } }),
      doc: {
        name: "sample", prozess_version: "v1", payload_json: '{"edition":"print"}',
        aufgaben: [{ name: "row", step_key: "check", task_type: "manual_check" }],
      },
      reload_doc: async () => {},
    });
  });
  await page.getByText("Alle Schritte", { exact: false }).first().click();
  await page.locator(".tp-step-row").click();
  await page.locator(".td-action").waitFor();
  return page;
}

for (const withInput of [false, true]) {
  test("locked manual check has no controls " + (withInput ? "with complete inputs" : "without inputs"), async (t) => {
    const page = await render(t, { unlocked: false, withInput });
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
});
