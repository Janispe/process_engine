import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

test("terminal wait opt-in patches the selected step and respects version locks", async (t) => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  await page.addScriptTag({
    path: fileURLToPath(new URL("../process_engine/public/js/process_editor_react.bundle.js", import.meta.url)),
  });
  await page.evaluate(() => {
    window.patches = [];
    const el = document.body.appendChild(document.createElement("div"));
    window.render = (locked) => ProcessEditorReact.mount(el, {
      schritte: [{ step_key: "ship", titel: "Shipping", task_type: "wait_until", reopen_on_false: +locked }],
      read_only: locked,
      fetchSchema: async () => null,
      onPatchStep: (...args) => window.patches.push(args),
    });
    window.render(false);
  });
  await page.locator(".step-in-anchor").first().evaluate((el) =>
    el.parentElement.dispatchEvent(new MouseEvent("mousedown", { bubbles: true })));
  const toggle = page.getByRole("checkbox", { name: /Bedingungsrückfall/ });
  await toggle.check();
  await toggle.uncheck();
  assert.deepEqual(await page.evaluate(() => window.patches), [
    ["ship", { reopen_on_false: 1 }], ["ship", { reopen_on_false: 0 }],
  ]);
  await page.evaluate(() => { window.render(true); });
  await page.locator(".inspector input[type=checkbox]:disabled").first().waitFor();
  assert.ok(await toggle.isDisabled());
});
