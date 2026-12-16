# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Linux checks of helper acceptance semantics, not native UI acceptance."""
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "mf_real_host_menu_test_subject", ROOT / "Verification/RealHostAcceptance/menu_semantics.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class NativeMenuAcceptanceTests(unittest.TestCase):
    @staticmethod
    def observations(query="所有项目的实际大小", command="显示 › 所有项目的实际大小"):
        return ({"query": query, "command": command, "matchingCommands": 1,
                 "nativePressAccepted": True},
                {"metrics": {"executions": 1, "panelVisible": False}})

    def test_accepts_exact_preview_command_executed_once(self):
        native, state = self.observations()
        self.assertTrue(runner._native_menu_execution_verified("com.apple.Preview", native, state))

    def test_rejects_old_broad_query_even_after_one_execution(self):
        native, state = self.observations(query="实际大小")
        self.assertFalse(runner._native_menu_execution_verified("com.apple.Preview", native, state))

    def test_rejects_same_suffix_in_another_menu(self):
        native, state = self.observations(command="工具 › 所有项目的实际大小")
        self.assertFalse(runner._native_menu_execution_verified("com.apple.Preview", native, state))

    def test_rejects_nonunique_native_match(self):
        native, state = self.observations()
        native["matchingCommands"] = 2
        self.assertFalse(runner._native_menu_execution_verified("com.apple.Preview", native, state))

    def test_counts_require_integer_evidence_and_metrics_must_be_present(self):
        for count in (True, 1.0, "1", None):
            with self.subTest(count=count):
                native, state = self.observations()
                invalid = dict(native, matchingCommands=count)
                self.assertFalse(runner._native_menu_execution_verified("com.apple.Preview", invalid, state))
                state["metrics"]["executions"] = count
                self.assertFalse(runner._native_menu_execution_verified("com.apple.Preview", native, state))
        for metrics in (None, [], {}):
            self.assertFalse(runner._native_menu_execution_verified("com.apple.Preview", native, {"metrics": metrics}))

    def test_requires_one_execution_and_panel_dismissal(self):
        for executions, visible in ((0, False), (2, False), (1, True), (1, None)):
            with self.subTest(executions=executions, panelVisible=visible):
                native, state = self.observations()
                state["metrics"].update(executions=executions, panelVisible=visible)
                self.assertFalse(runner._native_menu_execution_verified("com.apple.Preview", native, state))

    def test_requires_native_press_confirmation(self):
        native, state = self.observations()
        native["nativePressAccepted"] = False
        self.assertFalse(runner._native_menu_execution_verified("com.apple.Preview", native, state))

    def test_textedit_accepts_only_bring_all_to_front(self):
        native, state = self.observations("前置全部窗口", "窗口 › 前置全部窗口")
        self.assertTrue(runner._native_menu_execution_verified("com.apple.TextEdit", native, state))
        for command in ("文件 › 全部关闭", "窗口 › 全部最小化", "窗口 › 全部缩放"):
            with self.subTest(command=command):
                wrong, status = self.observations("前置全部窗口", command)
                self.assertFalse(runner._native_menu_execution_verified("com.apple.TextEdit", wrong, status))

    def test_missing_state_or_unsupported_target_cannot_pass(self):
        native, state = self.observations()
        self.assertFalse(runner._native_menu_execution_verified("com.apple.Preview", native, None))
        self.assertFalse(runner._native_menu_execution_verified("com.apple.finder", native, state))


if __name__ == "__main__":
    unittest.main()
