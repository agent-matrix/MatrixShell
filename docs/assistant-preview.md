# Reviewing an assistant proposal

The interactive assistant starts in preview mode. Manual commands such as `pwd` continue through the existing shell. Multi-line input is rejected. Suggestions and tool calls never fall through to the direct shell or the plugin broker.

Set `MATRIXSH_ASSISTANT_EXECUTION=1` before starting an interactive session to enable the restricted local profile. Review the arguments, working directory, destination and effects. Type the displayed `run` challenge within 30 seconds. Enter cancels. An edit, a different working directory, a changed target, a replacement preview or an expired decision requires fresh review. Every attempt consumes the decision before execution. No confirmation is saved.

- `pwd` reads the resolved directory. `ls` and the built-in `core.shell_list_files` with empty arguments read at most 200 names. Neither invokes a shell.
- `matrix first-call` additionally requires absolute, operator-controlled `MATRIXSH_MATRIX_BIN` and `MATRIXSH_HELLO_ROOT` paths. Use [the paired CLI](https://github.com/agent-matrix/matrix-cli/pull/13) at `7ae8de6bb24d08b9be28788f258db683898d89d0` with its paired SDK and pinned Linux fixture. The command creates and removes a disposable alias without a tool probe. After an interrupted result inspect local state before requesting another preview.
- Arbitrary model commands, argument overrides, batches and third-party plugins stay preview-only. A third-party tool name is displayed without its untrusted argument values. This restriction applies to assistant dispatch. It leaves explicit shell commands, configured plugin connections and the optional MCP service separate.

## Model context

History sharing is off by default. `MATRIXSH_SHARE_HISTORY=1` permits only prior event labels such as request or suggestion. The current question, directory, file list and selected tool descriptions still form the normal request. Local history storage is unchanged.

## Offline checks and rollback

Run `PYTHONPATH=src python -m pytest -q tests/test_assistant_preview.py` with the project dependencies installed. The tests use a fake home, frozen clock, fake CLI and captured model request. No live model or external tool is required. Unset both opt-ins and restart to discard outstanding decisions and keep previews and ordinary shell use.
