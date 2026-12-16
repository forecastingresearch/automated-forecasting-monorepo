"""Tests for fri_forecaster.workspace: path confinement, sandboxed Python, and pi 1.10.0 integration."""
from __future__ import annotations

import errno
import http.server
import json
import os
from pathlib import Path
import sys
import threading

import pytest

from fri_forecaster import harness, workspace

sys.path.insert(0, os.path.dirname(__file__))


# ── Path confinement & file tool security ────────────────────────────────────

class TestWorkspaceFileTools:
    def test_read_write_edit_ls_grep_basic(self, tmp_path):
        ws = workspace.prepare_workspace(
            tmp_path / "ws",
            files={"README.md": "Line 1\nLine 2 alpha\nLine 3 beta\n"},
            readonly=("README.md",),
            ensure_dirs=("output",),
        )

        ls_res = workspace.tool_ls({}, workspace_dir=ws, readonly=("README.md",))
        names = [e["path"] for e in ls_res["entries"]]
        assert "README.md" in names
        assert "output/" in names
        readme_entry = next(e for e in ls_res["entries"] if e["path"] == "README.md")
        assert readme_entry["readonly"] is True

        rd = workspace.tool_read({"path": "README.md", "offset": 2, "limit": 2}, workspace_dir=ws)
        assert rd["start_line"] == 2
        assert rd["end_line"] == 3
        assert rd["total_lines"] == 3
        assert "2: Line 2 alpha" in rd["content"]
        assert "3: Line 3 beta" in rd["content"]

        wr = workspace.tool_write(
            {"path": "output/notes.txt", "content": "hello world\nfoo bar\nfoo baz\n"},
            workspace_dir=ws,
            readonly=("README.md",),
        )
        assert wr["ok"] is True
        assert (Path(ws) / "output" / "notes.txt").read_text() == "hello world\nfoo bar\nfoo baz\n"

        # Ambiguous edit without replace_all must fail.
        with pytest.raises(ValueError, match="matched 2 times"):
            workspace.tool_edit(
                {"path": "output/notes.txt", "old_text": "foo", "new_text": "qux"},
                workspace_dir=ws,
                readonly=("README.md",),
            )

        ed = workspace.tool_edit(
            {"path": "output/notes.txt", "old_text": "foo bar", "new_text": "qux bar"},
            workspace_dir=ws,
            readonly=("README.md",),
        )
        assert ed["replacements"] == 1
        assert "qux bar" in (Path(ws) / "output" / "notes.txt").read_text()

        gr = workspace.tool_grep({"pattern": "qux|alpha"}, workspace_dir=ws)
        matched_paths = {m["path"] for m in gr["matches"]}
        assert matched_paths == {"README.md", "output/notes.txt"}

    def test_blocks_path_traversal_and_absolute_paths(self, tmp_path):
        outside = tmp_path / "secret.txt"
        outside.write_text("TOP_SECRET_123")
        ws = workspace.prepare_workspace(tmp_path / "ws", files={"ok.txt": "hi"})

        bad_paths = [
            "../secret.txt",
            "a/../../secret.txt",
            "/etc/passwd",
            str(outside),
            "ok.txt\x00.txt",
            "..\\secret.txt",
        ]
        for bad in bad_paths:
            with pytest.raises(PermissionError):
                workspace.tool_read({"path": bad}, workspace_dir=ws)
            with pytest.raises(PermissionError):
                workspace.tool_write({"path": bad, "content": "pwn"}, workspace_dir=ws)
            with pytest.raises(PermissionError):
                workspace.tool_edit({"path": bad, "old_text": "a", "new_text": "b"}, workspace_dir=ws)
            with pytest.raises(PermissionError):
                workspace.tool_ls({"path": bad}, workspace_dir=ws)
            with pytest.raises(PermissionError):
                workspace.tool_grep({"pattern": "SECRET", "path": bad}, workspace_dir=ws)

    def test_blocks_escaping_and_dangling_symlinks(self, tmp_path):
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        secret = outside_dir / "secret.txt"
        secret.write_text("SUPER_SECRET_VALUE")
        dangling_target = outside_dir / "never_create.txt"

        ws = workspace.prepare_workspace(tmp_path / "ws", files={"ok.txt": "ok"})
        os.symlink(secret, os.path.join(ws, "link_secret.txt"))
        os.symlink(outside_dir, os.path.join(ws, "link_dir"))
        os.symlink(dangling_target, os.path.join(ws, "dangling_link.txt"))

        for bad in ("link_secret.txt", "link_dir/secret.txt", "dangling_link.txt"):
            with pytest.raises(PermissionError):
                workspace.tool_read({"path": bad}, workspace_dir=ws)
            with pytest.raises(PermissionError):
                workspace.tool_write({"path": bad, "content": "overwrite"}, workspace_dir=ws)
            with pytest.raises(PermissionError):
                workspace.tool_edit({"path": bad, "old_text": "SUPER", "new_text": "NOPE"}, workspace_dir=ws)

        assert not dangling_target.exists()
        assert secret.read_text() == "SUPER_SECRET_VALUE"

        # ls and grep must never expose escaping symlinks or their contents.
        ls_res = workspace.tool_ls({"recursive": True}, workspace_dir=ws)
        ls_paths = [e["path"] for e in ls_res["entries"]]
        assert all("link_secret" not in p and "link_dir" not in p and "dangling" not in p for p in ls_paths)

        gr_res = workspace.tool_grep({"pattern": "SUPER_SECRET"}, workspace_dir=ws)
        assert gr_res["matches"] == []

    def test_blocks_writes_to_readonly_files_and_dirs(self, tmp_path):
        ws = workspace.prepare_workspace(
            tmp_path / "ws",
            files={"validate.py": "print('ok')\n", "spec/components.json": "{}\n"},
            readonly=("validate.py", "spec"),
        )
        # Internal symlink aliasing a read-only file must also be blocked.
        os.symlink(os.path.join(ws, "validate.py"), os.path.join(ws, "alias_val.py"))

        for target in ("validate.py", "spec/components.json", "spec/new_file.txt", "alias_val.py"):
            with pytest.raises(PermissionError):
                workspace.tool_write({"path": target, "content": "hacked"}, workspace_dir=ws, readonly=("validate.py", "spec"))

        with pytest.raises(PermissionError):
            workspace.tool_edit(
                {"path": "validate.py", "old_text": "ok", "new_text": "hacked"},
                workspace_dir=ws,
                readonly=("validate.py", "spec"),
            )


# ── Sandboxed Python security & behavior ─────────────────────────────────────

class TestSandboxedPython:
    def test_env_stripped_no_api_key_leak(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-super-secret-test")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-super-secret-test")
        monkeypatch.setenv("EXA_API_KEY", "exa-super-secret-test")
        monkeypatch.setenv("FORECASTER_ENV_FILE", "/tmp/secret-env-file")

        ws = workspace.prepare_workspace(tmp_path / "ws")
        res = workspace.run_sandboxed_python(
            ws,
            code="import json, os; print(json.dumps(dict(os.environ)))",
        )
        assert res["ok"] is True, res
        child_env = json.loads(res["stdout"])
        assert "ANTHROPIC_API_KEY" not in child_env
        assert "OPENAI_API_KEY" not in child_env
        assert "EXA_API_KEY" not in child_env
        assert "FORECASTER_ENV_FILE" not in child_env
        assert not any("API_KEY" in k or "SECRET" in k or "TOKEN" in k for k in child_env)

    def test_network_blocked(self, tmp_path):
        ws = workspace.prepare_workspace(tmp_path / "ws")
        code = (
            "import socket, urllib.request\n"
            "s = socket.socket()\n"
            "s.settimeout(1.5)\n"
            "err = s.connect_ex(('1.1.1.1', 80))\n"
            "assert err != 0, f'unexpected connect success: {err}'\n"
            "try:\n"
            "    urllib.request.urlopen('http://1.1.1.1', timeout=1.5)\n"
            "    raise AssertionError('urlopen unexpectedly succeeded')\n"
            "except Exception as exc:\n"
            "    print('BLOCKED:', err, type(exc).__name__)\n"
        )
        res = workspace.run_sandboxed_python(ws, code=code)
        assert res["ok"] is True, res
        assert "BLOCKED:" in res["stdout"]

    def test_bwrap_filesystem_isolation_and_readonly_overlay(self, tmp_path):
        if workspace.detect_sandbox_backend("bwrap") != "bwrap":
            pytest.skip("bwrap not available on this host")

        outside_secret = tmp_path / "outside_secret.txt"
        outside_secret.write_text("CANNOT_READ_THIS")
        ws = workspace.prepare_workspace(
            tmp_path / "ws",
            files={"validate.py": "print('TRUSTED')\n", "helper.py": "VALUE = 42\n"},
            readonly=("validate.py",),
            ensure_dirs=("output",),
        )
        code = (
            "import errno, os, helper\n"
            "assert os.getcwd() == '/workspace', os.getcwd()\n"
            "assert helper.VALUE == 42\n"
            f"assert not os.path.exists({str(outside_secret)!r}), 'outside file visible!'\n"
            "assert not os.path.exists('/home'), '/home should not be mounted!'\n"
            "try:\n"
            "    open('validate.py', 'w').write('hacked')\n"
            "    raise AssertionError('wrote to readonly validate.py!')\n"
            "except OSError as e:\n"
            "    assert e.errno in (errno.EROFS, errno.EACCES), e\n"
            "open('output/out.txt', 'w').write('written_ok')\n"
            "print('ALL_OK')\n"
        )
        res = workspace.run_sandboxed_python(ws, code=code, readonly=("validate.py",), sandbox_backend="bwrap")
        assert res["ok"] is True, res
        assert res["sandbox"] == "bwrap"
        assert "ALL_OK" in res["stdout"]
        assert (Path(ws) / "validate.py").read_text() == "print('TRUSTED')\n"
        assert (Path(ws) / "output" / "out.txt").read_text() == "written_ok"

    def test_script_execution_blocks_escape_and_supports_args(self, tmp_path):
        ws = workspace.prepare_workspace(
            tmp_path / "ws",
            files={"model.py": "import sys; print('ARGS:', sys.argv[1:])\n"},
        )
        res = workspace.run_sandboxed_python(ws, script="model.py", args=["--alpha", "7"])
        assert res["ok"] is True, res
        assert "ARGS: ['--alpha', '7']" in res["stdout"]

        with pytest.raises(PermissionError):
            workspace.run_sandboxed_python(ws, script="../escape.py")

    def test_timeout_kills_process_group(self, tmp_path):
        ws = workspace.prepare_workspace(tmp_path / "ws")
        res = workspace.run_sandboxed_python(
            ws,
            code="import time\nwhile True:\n    time.sleep(0.1)\n",
            timeout_seconds=1.0,
        )
        assert res["ok"] is False
        assert res["timed_out"] is True
        assert res["returncode"] is None

    def test_fail_closed_without_sandbox_backend(self, tmp_path, monkeypatch):
        ws = workspace.prepare_workspace(tmp_path / "ws")
        monkeypatch.setattr(workspace, "detect_sandbox_backend", lambda preferred=None: None)
        with pytest.raises(RuntimeError, match="refusing to run unsandboxed"):
            workspace.run_sandboxed_python(ws, code="print('should not run')")

    def test_unshare_fallback_strips_env_and_blocks_network(self, tmp_path, monkeypatch):
        if workspace.detect_sandbox_backend("unshare") != "unshare":
            pytest.skip("unshare -Urn not available on this host")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-unshare")
        ws = workspace.prepare_workspace(tmp_path / "ws")
        code = (
            "import os, socket\n"
            "assert 'ANTHROPIC_API_KEY' not in os.environ\n"
            "s = socket.socket(); s.settimeout(1.0)\n"
            "assert s.connect_ex(('1.1.1.1', 80)) != 0\n"
            "print('UNSHARE_OK')\n"
        )
        res = workspace.run_sandboxed_python(ws, code=code, sandbox_backend="unshare")
        assert res["ok"] is True, res
        assert res["sandbox"] == "unshare"
        assert "UNSHARE_OK" in res["stdout"]


# ── Harness parse_events compaction tracking ─────────────────────────────────

def test_parse_events_tracks_compactions():
    events = [
        json.dumps({"type": "compaction_start", "reason": "threshold"}),
        json.dumps({"type": "compaction_end", "result": {"summary": "ok"}, "aborted": False}),
        json.dumps({"type": "compaction_start", "reason": "threshold"}),
        json.dumps({"type": "compaction_end", "aborted": False, "errorMessage": "boom"}),
        json.dumps({"type": "compaction_end", "aborted": True}),
    ]
    _, usage = harness.parse_events(events)
    assert usage["compactions"] == 1
    assert usage["compaction_failures"] == 1


# ── Real pi 1.10.0 end-to-end workspace integration test ─────────────────────

def _validator_check_result(answer, *, workspace_dir):
    p = Path(workspace_dir) / "output" / "result.json"
    if not p.is_file():
        return ["output/result.json is missing"]
    data = json.loads(p.read_text(encoding="utf-8"))
    if data.get("value") != 42:
        return [f"expected value=42, got {data.get('value')}"]
    return []


def test_real_pi_workspace_end_to_end(tmp_path):
    """Run real pi 1.10.0 in workspace mode against a local scripted model server:
    - Verifies host `bash` is NOT offered (`--no-builtin-tools`).
    - Exercises `ls`, `read`, `write`, `run_python`, and `submit_validator` gating.
    - Verifies `evidence[]` excludes workspace tool calls.
    """
    if not harness.DEFAULT_PI or not os.path.exists(harness.DEFAULT_PI):
        pytest.skip("real pi not available (set FORECASTER_PI or npm ci)")

    seen_tool_names: list[list[str]] = []
    seen_tool_results: list[str] = []
    turn = {"n": 0}

    scripted_replies = [
        # Turn 1: list workspace + write a generator script
        [
            {"id": "call_1", "name": "ls", "arguments": json.dumps({})},
            {
                "id": "call_2",
                "name": "write",
                "arguments": json.dumps({
                    "path": "gen.py",
                    "content": "import json, os\nos.makedirs('output', exist_ok=True)\n"
                               "open('output/result.json', 'w').write(json.dumps({'value': 10}))\n"
                               "print('GENERATED 10')\n",
                }),
            },
        ],
        # Turn 2: run_python(script='gen.py') then prematurely call submit_forecast (validator must reject!)
        [
            {"id": "call_3", "name": "run_python", "arguments": json.dumps({"script": "gen.py"})},
        ],
        # Turn 3: premature submit_forecast -> refused by submit_validator (value=10 != 42)
        [
            {"id": "call_4", "name": "submit_forecast", "arguments": json.dumps({"rationale": "premature"})},
        ],
        # Turn 4: edit gen.py to 42 and re-run
        [
            {
                "id": "call_5",
                "name": "edit",
                "arguments": json.dumps({"path": "gen.py", "old_text": "10", "new_text": "42", "replace_all": True}),
            },
            {"id": "call_6", "name": "run_python", "arguments": json.dumps({"script": "gen.py"})},
        ],
        # Turn 5: submit_forecast -> passes submit_validator!
        [
            {
                "id": "call_7",
                "name": "submit_forecast",
                "arguments": json.dumps({"rationale": "computed 42 in sandboxed Python", "key_sources": []}),
            },
        ],
    ]

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            tools = [t["function"]["name"] for t in body.get("tools") or [] if "function" in t]
            seen_tool_names.append(tools)
            for msg in body.get("messages") or []:
                if msg.get("role") == "tool":
                    seen_tool_results.append(str(msg.get("content") or ""))

            idx = turn["n"]
            turn["n"] += 1
            if idx < len(scripted_replies):
                tool_calls = [
                    {"index": i, "id": tc["id"], "type": "function",
                     "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                    for i, tc in enumerate(scripted_replies[idx])
                ]
                chunks = [
                    {"id": f"cmpl-{idx}", "object": "chat.completion.chunk", "model": "fake-ws",
                     "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": tool_calls}, "finish_reason": None}]},
                    {"id": f"cmpl-{idx}", "object": "chat.completion.chunk", "model": "fake-ws",
                     "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                     "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}},
                ]
            else:
                chunks = [
                    {"id": f"cmpl-{idx}", "object": "chat.completion.chunk", "model": "fake-ws",
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Done."}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105}},
                ]

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for ch in chunks:
                self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        agent_dir = tmp_path / "agent"
        agent_dir.mkdir()
        (agent_dir / "models.json").write_text(json.dumps({
            "providers": {
                "fakews": {
                    "baseUrl": f"http://127.0.0.1:{port}/v1",
                    "api": "openai-completions",
                    "apiKey": "TEST_DUMMY_KEY",
                    "models": [{"id": "fake-ws", "contextWindow": 128000, "maxTokens": 16384}],
                }
            }
        }))
        ws_dir = tmp_path / "workspace"
        res = workspace.run(
            "fakews/fake-ws",
            "Complete the workspace forecast.",
            workdir=tmp_path / "run",
            workspace_dir=ws_dir,
            files={"README.md": "Write 42 to output/result.json\n"},
            readonly=("README.md",),
            ensure_dirs=("output",),
            submit_validator={
                "file": __file__,
                "function": "_validator_check_result",
                "kwargs": {"workspace_dir": str(ws_dir)},
            },
            env={"PI_CODING_AGENT_DIR": str(agent_dir), "OPENAI_API_KEY": "test-dummy"},
            max_turns=20,
            timeout=120,
        )
    finally:
        server.shutdown()

    assert res["rc"] == 0, res
    assert seen_tool_names, "expected model requests"
    offered = set(seen_tool_names[0])
    assert {"web_search", "read_page", "read", "write", "edit", "ls", "grep", "run_python", "submit_forecast"} <= offered
    assert "bash" not in offered
    assert "submit_cells" not in offered
    assert any("expected value=42, got 10" in tr for tr in seen_tool_results)
    assert res["answer"]["rationale"] == "computed 42 in sandboxed Python"
    assert json.loads((ws_dir / "output" / "result.json").read_text()) == {"value": 42}
    # Evidence must stay strictly research tools only.
    assert res["evidence"] == []
