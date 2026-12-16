// SPDX-License-Identifier: MPL-2.0
// Independent implementation inspired by wwwjfy’s SafariWindowsMerger:
// https://github.com/wwwjfy/SafariWindowsMerger#readme
// Merge all reviewed regular windows here, not the two most recent via shortcut.
// No upstream code or assets used; upstream license unverified.

function validId(id) {
  return Number.isSafeInteger(id) && id >= 0;
}

export function regular(win) {
  return validId(win.id) && win.type === "normal" && win.incognito === false;
}

function eligible(tab, windowId) {
  return validId(tab.id) && tab.windowId === windowId && tab.incognito === false
    && typeof tab.pinned === "boolean";
}

export function preview(targetId, windows) {
  const sources = new Map();
  let windowCount = 0;
  for (const win of windows) {
    if (!regular(win) || win.id === targetId) continue;
    const before = sources.size;
    win.tabs.sort((a, b) => a.index - b.index);
    for (const tab of win.tabs) {
      if (eligible(tab, win.id)) sources.set(tab.id, win.id);
    }
    if (sources.size > before) windowCount++;
  }
  // Detaches can shrink the queue, never the count the user approved.
  return { targetId, sources, windowCount, tabCount: sources.size };
}

async function moveTab(api, tab, target) {
  // A pinned tab cannot cross the pin boundary. -1 appends if all are pinned.
  const index = tab.pinned ? target.tabs.findIndex(item => !item.pinned) : -1;
  const result = await api.tabs.move(tab.id, { windowId: target.id, index });
  let moved = Array.isArray(result) ? result[0] : result;
  if (moved?.id !== tab.id || moved.windowId !== target.id) return false;
  // Some browsers drop the pin on a cross-window move.
  if (moved.pinned !== tab.pinned) {
    moved = await api.tabs.update(tab.id, { pinned: tab.pinned });
  }
  return moved.id === tab.id && moved.windowId === target.id && moved.pinned === tab.pinned;
}

export async function mergeConfirmed(api, plan, hasPopupFocus) {
  const { targetId, sources, tabCount } = plan;
  let succeeded = 0;
  let stopped = false;
  const host = await api.windows.getCurrent();
  if (!regular(host) || host.id !== targetId || !hasPopupFocus()) return null;

  // Serialize moves so each insertion sees the preceding tabs in their final order.
  for (const [id, sourceId] of sources) {
    try {
      const tab = await api.tabs.get(id);
      if (!eligible(tab, sourceId)) continue;
      const [source, target] = await Promise.all([
        api.windows.get(sourceId),
        api.windows.getLastFocused({ populate: tab.pinned })
      ]);
      // The toolbar popup can own focus while its host reports focused: false.
      if (!hasPopupFocus() || !regular(target) || target.id !== targetId) {
        stopped = true;
        break;
      }
      if (!regular(source) || !sources.has(id)) continue;
      if (await moveTab(api, tab, target)) succeeded++;
    } catch {
      // A closed tab/window or rejected move counts against the original total.
    }
  }
  return { succeeded, failed: tabCount - succeeded, stopped };
}
