// SPDX-License-Identifier: MPL-2.0

import { popupWindow, preview, reloadConfirmed } from "./reload.js";

const api = globalThis.browser ?? globalThis.chrome;
const text = (key, substitutions) => api.i18n.getMessage(key, substitutions);
const scope = document.querySelector("#scope");
const all = document.querySelector("#all");
const reload = document.querySelector("#reload");
const dismiss = document.querySelector("#dismiss");

document.documentElement.lang = api.i18n.getUILanguage();
for (const element of document.querySelectorAll("[data-message]")) {
  element.textContent = text(element.dataset.message);
}
scope.setAttribute("aria-label", text("scope"));
document.querySelector("#here").checked = true;
dismiss.addEventListener("click", () => window.close());

let origin;
let plan;

function finish(message, success = false) {
  document.querySelector("#notice").classList.toggle("success", success);
  document.querySelector("#message").textContent = message;
  reload.hidden = true;
  dismiss.disabled = false;
  dismiss.textContent = text("done");
  dismiss.focus();
}

async function prepare() {
  scope.disabled = true;
  reload.disabled = true;
  reload.textContent = text("checking");
  plan = null;
  try {
    if (!origin) {
      origin = await popupWindow(api);
      if (origin.incognito) {
        document.querySelector("#localLabel").textContent = text("privateWindow");
      } else {
        document.querySelector("#regularOption").hidden = false;
      }
    }
    plan = await preview(api, origin, all.checked);
  } catch {
    finish(text("unavailable"));
    return;
  }
  const count = plan.ids.size;
  scope.disabled = origin.incognito;
  reload.disabled = count === 0;
  reload.textContent = count === 0 ? text("empty")
    : count === 1 ? text("reloadOne") : text("reloadMany", String(count));
}

scope.addEventListener("change", prepare);
reload.addEventListener("click", async () => {
  if (!plan || reload.disabled) return;
  const confirmed = plan;
  plan = null;
  scope.disabled = true;
  reload.disabled = true;
  dismiss.disabled = true;
  reload.textContent = text("reloading");
  let result;
  try {
    result = await reloadConfirmed(api, confirmed, () => document.hasFocus());
  } catch {
    finish(text("unavailable"));
    return;
  }
  if (!result) {
    finish(text("changed"));
    return;
  }
  const { succeeded, failed } = result;
  finish(text("result", [String(succeeded), String(failed)]), failed === 0);
});

prepare();
