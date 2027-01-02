from __future__ import annotations

import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from matrixsh.assistant import Refused, Review, review_suggestion
from matrixsh.history import model_history
from matrixsh.llm import Suggestion, ToolAwareSuggestion, ToolCallRequest
from matrixsh.mcp.registry import LLMTools


class TestPreview(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cwd = str(self.root)
        env = patch.dict(os.environ, {
            "MATRIXSH_ASSISTANT_EXECUTION": "1",
            "MATRIXSH_SHARE_HISTORY": "0",
            "MATRIXSH_HELLO_ROOT": self.cwd,
            "MATRIXSH_MATRIX_BIN": sys.executable,
            "HOME": self.cwd,
        })
        env.start()
        self.addCleanup(env.stop)
        self.seconds = 20
        self.run_action = Mock(return_value="local result")
        self.gate = Review(clock=lambda: self.seconds, execute=self.run_action)
        self.s = Suggestion("look", "pwd", "low")
        self.tool = ToolAwareSuggestion(
            "list", use_tools=True,
            tool_calls=[ToolCallRequest("shell_list_files", "core", {})],
        )

    def approve(self, view, suggestion=None, cwd=None):
        return self.gate.confirm(view, "run " + view.challenge, suggestion or self.s, cwd or self.cwd)

    def test_exact_once_even_in_race(self):
        view = self.gate.issue(self.s, self.cwd)
        with self.assertRaises(FrozenInstanceError):
            view.action.target = "changed"
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(self.approve, view) for _ in range(8)]
        self.assertEqual(sum(isinstance(job.exception(), Refused) for job in jobs), 7)
        self.run_action.assert_called_once_with(view.action)

    def test_changed_directory_edit_expiry_and_replacement(self):
        view = self.gate.issue(self.s, self.cwd)
        with self.assertRaises(Refused):
            self.approve(view, cwd=str(self.root.parent))
        view = self.gate.issue(self.s, self.cwd)
        self.s.command = "ls"
        with self.assertRaises(Refused):
            self.approve(view)
        view = self.gate.issue(self.s, self.cwd)
        self.seconds += 30
        with self.assertRaises(Refused):
            self.approve(view)
        view = self.gate.issue(self.s, self.cwd)
        self.gate.issue(self.s, self.cwd)
        with self.assertRaises(Refused):
            self.approve(view)
        self.run_action.assert_not_called()

    def test_reject_ambiguous_paste_and_no_generic_yes(self):
        for command in ["pwd\nls", "ls\r", "ls; pwd", "ls | cat", "matrix first-call --probe"]:
            with self.assertRaises(Refused):
                self.gate.issue(Suggestion("", command, "low"), self.cwd)
        for answer in ["yes", "run WRONG", "run WRONG\npwd", ""]:
            view = self.gate.issue(self.s, self.cwd)
            with self.assertRaises(Refused):
                self.gate.confirm(view, answer, self.s, self.cwd)
            with self.assertRaises(Refused):
                self.approve(view)
        self.run_action.assert_not_called()

    def test_tool_is_scoped_and_rechecked(self):
        view = self.gate.issue(self.tool, self.cwd)
        self.tool.tool_calls[0].arguments["cwd"] = "/"
        with self.assertRaises(Refused):
            self.approve(view, self.tool)
        self.tool.tool_calls[0].arguments.clear()
        view = self.gate.issue(self.tool, self.cwd)
        self.approve(view, self.tool)
        self.run_action.assert_called_once_with(view.action)
        self.assertEqual(view.action.argv, ("ls",))
        self.tool.tool_calls *= 2
        with self.assertRaises(Refused):
            self.gate.issue(self.tool, self.cwd)
        self.tool.tool_calls.pop()
        self.tool.tool_calls[0].namespace = "plugin"
        with self.assertRaises(Refused):
            self.gate.issue(self.tool, self.cwd)

    def test_disposable_install_cancel_and_changed_target(self):
        self.s.command = "matrix first-call"
        aliases = self.root / "aliases.json"
        aliases.write_bytes(b'{"keep": true}\n')
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        review_suggestion(Mock(), self.gate, self.s, lambda: self.cwd, ask=lambda _: "")
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})
        view = self.gate.issue(self.s, self.cwd)
        info = json.loads(view.render())
        self.assertEqual(info["target"], "temporary-home/lm-hello")
        self.assertEqual(info["argv"][1:], ["first-call", "--checkout", self.cwd, "--yes", "--json"])
        os.environ["MATRIXSH_HELLO_ROOT"] = str(self.root.parent)
        with self.assertRaises(Refused):
            self.approve(view)
        self.run_action.assert_not_called()

    def test_cli_invocation_never_uses_shell_or_inherited_token(self):
        self.s.command = "matrix first-call"
        gate = Review()
        view = gate.issue(self.s, self.cwd)
        report = {"alias": "lm-hello", "target": "temporary-home/lm-hello",
                  "install": "installed", "uninstall": "removed", "probe": "not_run"}
        with patch("matrixsh.assistant.subprocess.run") as launch:
            launch.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(report))
            gate.confirm(view, "run " + view.challenge, self.s, self.cwd)
            self.assertEqual(launch.call_args.args[0], view.action.argv)
            self.assertIs(launch.call_args.kwargs["shell"], False)
            self.assertEqual(launch.call_args.kwargs["cwd"], self.cwd)
            self.assertNotIn("HOME", launch.call_args.kwargs["env"])
            self.assertNotIn("MATRIX_TOKEN", launch.call_args.kwargs["env"])

    def test_disabled_or_interrupted(self):
        view = self.gate.issue(self.s, self.cwd)
        os.environ.pop("MATRIXSH_ASSISTANT_EXECUTION")
        with self.assertRaises(Refused):
            self.approve(view)
        ask = Mock()
        review_suggestion(Mock(), self.gate, self.s, lambda: self.cwd, ask=ask)
        ask.assert_not_called()
        os.environ["MATRIXSH_ASSISTANT_EXECUTION"] = "1"
        review_suggestion(Mock(), self.gate, self.s, lambda: self.cwd, ask=Mock(side_effect=EOFError))
        self.run_action.assert_not_called()

    def test_history_hidden_even_in_registry_request(self):
        history = Mock()
        history.load.return_value = [
            SimpleNamespace(kind="user", text="token=private-test-marker"),
            SimpleNamespace(kind="assistant", text="secret: private-test-marker"),
        ]
        self.assertEqual(model_history(history, self.cwd), "")
        history.load.assert_not_called()
        os.environ["MATRIXSH_SHARE_HISTORY"] = "1"
        api = LLMTools(SimpleNamespace(model="local"), Mock(), history)
        api._llm = Mock()
        api.suggest("what is here", self.cwd)
        captured = api._llm.suggest.call_args.kwargs["user_input"]
        self.assertIn("request / suggestion", captured)
        self.assertNotIn("private-test-marker", captured)

    def test_explicit_input_stays_separate(self):
        from matrixsh import cli
        registry = Mock()
        registry.shell.get_mode.return_value = "bash"
        registry.shell.handle_cd.return_value = (False, self.cwd, "")
        registry.shell.execute_direct.return_value = SimpleNamespace(stdout=self.cwd, stderr="", code=0)
        registry.safety.looks_like_natural_language.return_value = False
        registry.llm.is_configured.return_value = False
        terminal = Mock()
        terminal.prompt.side_effect = ("pwd\nls", "pwd", "/exit")
        with (patch.object(sys, "argv", ["matrixsh"]),
              patch.object(cli, "console"),
              patch.object(cli, "TerminalInput", return_value=terminal),
              patch.object(cli, "_guard_nested_shell", return_value=True),
              patch.object(cli.Settings, "load"),
              patch("matrixsh.mcp.registry.ToolRegistry", return_value=registry),
              patch("matrixsh.plugins.manager.PluginManager"),
              patch("matrixsh.plugins.broker.ToolBroker"),
              patch("matrixsh.catalog.commands.run_catalog_command", return_value=-1)):
            cli.main()
        registry.shell.execute_direct.assert_called_once_with("pwd", os.getcwd())
        registry.llm.suggest_raw.assert_not_called()
