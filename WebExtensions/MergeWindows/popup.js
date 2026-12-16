// SPDX-License-Identifier: MPL-2.0

import { regular, preview, mergeConfirmed } from "./merge.js";

const api = globalThis.browser ?? globalThis.chrome;
const text = (key, substitutions) => api.i18n.getMessage(key, substitutions);
const details = document.querySelector("#details");
const count = document.querySelector("#count");
const notice = document.querySelector("#notice");
const message = document.querySelector("#message");
const merge = document.querySelector("#merge");
const dismiss = document.querySelector("#dismiss");

document.documentElement.lang = api.i18n.getUILanguage();
for (const element of document.querySelectorAll("[data-message]")) {
  element.textContent = text(element.dataset.message);
}
dismiss.addEventListener("click", () => window.close());

function finish(description, state = "warning") {
  notice.className = state;
  message.textContent = description;
  merge.hidden = true;
  dismiss.disabled = false;
  dismiss.textContent = text("done");
  if (document.hasFocus()) dismiss.focus();
}

async function prepare() {
  const target = await api.windows.getCurrent();
  if (!regular(target)) return finish(text("regularOnly"));
  const windows = await api.windows.getAll({ populate: true, windowTypes: ["normal"] });
  const plan = preview(target.id, windows);
  count.textContent = plan.windowCount;
  details.hidden = false;
  if (!plan.tabCount) return finish(text("empty"), "info");

  // Once a tab leaves its original window it stays out, even if it comes back.
  api.tabs.onDetached.addListener(id => plan.sources.delete(id));
  message.textContent = text("review");
  merge.textContent = plan.tabCount === 1 ? text("mergeOne") : text("mergeMany", String(plan.tabCount));
  merge.disabled = false;
  merge.addEventListener("click", async event => {
    if (!event.isTrusted || merge.disabled) return;
    merge.disabled = true;
    dismiss.disabled = true;
    merge.textContent = text("merging");
    let result;
    try {
      result = await mergeConfirmed(api, plan, () => document.hasFocus());
    } catch {
      return finish(text("unavailable"));
    }
    if (!result) return finish(text("changed"));
    document.querySelector("#scope").textContent = text("merged");
    count.textContent = `${result.succeeded} / ${plan.tabCount}`;
    if (result.stopped) return finish(text("changed"));
    if (result.failed) return finish(text("partial", String(result.failed)));
    finish(text("success"), "success");
  });
}

prepare().catch(() => finish(text("unavailable")));
