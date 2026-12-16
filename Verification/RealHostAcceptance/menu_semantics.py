# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Pure public-menu evidence semantics; no device or process-control dependencies."""


def _native_menu_execution_verified(target, native, state):
    expected = {
        "com.apple.TextEdit": ("前置全部窗口", "窗口 › 前置全部窗口"),
        "com.apple.Preview": ("所有项目的实际大小", "显示 › 所有项目的实际大小"),
    }.get(target)
    if expected is None or not isinstance(native, dict) or not isinstance(state, dict):
        return False
    metrics = state.get("metrics")
    if not isinstance(metrics, dict):
        return False
    matches, executions = native.get("matchingCommands"), metrics.get("executions")
    return (native.get("query") == expected[0] and native.get("command") == expected[1]
            and type(matches) is int and matches == 1 and native.get("nativePressAccepted") is True
            and type(executions) is int and executions == 1 and metrics.get("panelVisible") is False)
