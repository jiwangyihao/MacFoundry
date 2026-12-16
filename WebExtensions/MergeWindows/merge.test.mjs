// SPDX-License-Identifier: MPL-2.0

import { test } from "node:test";
import assert from "node:assert/strict";
import { preview, regular } from "./merge.js";

const normal = { type: "normal", incognito: false };
const tab = { windowId: 2, index: 0, pinned: false, incognito: false };

test("only identified non-private normal windows qualify as a destination", () => {
  assert.equal(regular({ ...normal, id: 1, focused: false }), true);
  for (const win of [
    { ...normal, id: 1, incognito: true }, { ...normal, id: 1, type: "popup" },
    { ...normal, id: -1 }, { id: 1, type: "normal" }
  ]) assert.equal(regular(win), false);
});

test("target, private, popup and ambiguous tabs never add to the preview", () => {
  const plan = preview(1, [
    { ...normal, id: 1, tabs: [{ ...tab, id: 10, windowId: 1 }] },
    { ...normal, id: 2, tabs: [
      { ...tab, id: 20, incognito: true }, { ...tab, id: 21, windowId: 3 },
      { ...tab, id: -1 }, { ...tab, id: 22, incognito: undefined }
    ] },
    { ...normal, id: 3, type: "popup", tabs: [{ ...tab, id: 30, windowId: 3 }] },
    { ...normal, id: 4, incognito: true, tabs: [{ ...tab, id: 40, windowId: 4 }] }
  ]);
  assert.equal(plan.windowCount, 0);
  assert.equal(plan.tabCount, 0);
});

test("the queue is ordered per source and losing a tab cannot shrink the approved total", () => {
  const plan = preview(1, [
    { ...normal, id: 2, tabs: [{ ...tab, id: 21, index: 1 }, { ...tab, id: 22, pinned: true }] },
    { ...normal, id: 3, tabs: [{ ...tab, id: 30, windowId: 3 }] }
  ]);
  assert.equal(plan.windowCount, 2);
  assert.deepEqual([...plan.sources], [[22, 2], [21, 2], [30, 3]]);
  plan.sources.delete(21);
  assert.equal(plan.tabCount, 3);
});
