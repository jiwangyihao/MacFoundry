// SPDX-License-Identifier: MPL-2.0

function validId(id) {
  return Number.isSafeInteger(id) && id >= 0;
}

export async function popupWindow(api) {
  const { id, incognito } = await api.windows.getCurrent();
  if (!validId(id) || typeof incognito !== "boolean") {
    throw new Error("Cannot determine the popup's window or privacy mode");
  }
  return { id, incognito };
}

async function scopedIds(api, origin, allRegular) {
  let targets = [origin];
  if (allRegular) {
    if (origin.incognito) throw new Error("Private windows are local only");
    const windows = await api.windows.getAll({ windowTypes: ["normal"] });
    targets = windows.filter(win =>
      win.type === "normal" && win.incognito === false && validId(win.id)
    );
  }

  const ids = new Set();
  await Promise.all(targets.map(async win => {
    const tabs = await api.tabs.query({ windowId: win.id });
    for (const tab of tabs) {
      if (tab.windowId === win.id && tab.incognito === origin.incognito && validId(tab.id)) {
        ids.add(tab.id);
      }
    }
  }));
  return ids;
}

export async function preview(api, origin, allRegular) {
  const ids = await scopedIds(api, origin, allRegular);
  return { origin, allRegular, ids };
}

export async function reloadConfirmed(api, plan, hasPopupFocus) {
  if (!hasPopupFocus()) return null;
  const { origin, allRegular, ids } = plan;
  const live = await scopedIds(api, origin, allRegular);
  // The toolbar popup can own focus while its host window reports focused: false.
  const windows = await Promise.all([
    api.windows.getCurrent(),
    api.windows.getLastFocused({ windowTypes: ["normal"] })
  ]);
  if (!hasPopupFocus() || windows.some(win =>
    win.id !== origin.id || win.incognito !== origin.incognito
  )) {
    return null;
  }

  // Only dispatch IDs in both snapshots. A missing tab counts as a failed request.
  const requests = Array.from(ids, async id => {
    if (!live.has(id)) return false;
    await api.tabs.reload(id);
    return true;
  });
  const results = await Promise.allSettled(requests);
  let succeeded = 0;
  for (const result of results) {
    if (result.status === "fulfilled" && result.value) succeeded++;
  }
  return { succeeded, failed: ids.size - succeeded };
}
