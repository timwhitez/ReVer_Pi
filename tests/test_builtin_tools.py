from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import socket
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from reverpi.config import Budget, CompressionConfig, OnlineProjectionConfig, Provider, StudyConfig
from reverpi.gateway import create_app
from reverpi.launcher import command, launch, settings
from reverpi.util import canonical

ROOT = Path(__file__).resolve().parents[1]
requires_pi = pytest.mark.skipif(
    not shutil.which("node") or not (ROOT / "pi/node_modules").is_dir(),
    reason="real Pi tests need Node >=22.19 and cd pi && npm ci",
)
EXPECTED_POSIX_BUILTINS = ("read", "write", "edit", "bash", "grep", "find", "ls")


@contextlib.contextmanager
def _loopback_gateway(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    srv = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    )
    worker = threading.Thread(target=lambda: srv.run(sockets=[sock]), daemon=True)
    worker.start()
    deadline = time.monotonic() + 8
    while not srv.started and worker.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        if not srv.started:
            raise RuntimeError("Loopback gateway did not start")
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        worker.join(8)
        sock.close()
        if worker.is_alive():
            raise RuntimeError("Loopback gateway thread did not terminate")


def test_settings_default_preserves_paired_contract_and_opt_in_enables_all_7_posix():
    from reverpi.launcher import BUILTIN_POSIX_TOOLS

    assert tuple(BUILTIN_POSIX_TOOLS) == EXPECTED_POSIX_BUILTINS
    base = settings("low", 1024, 8192)
    assert "defaultTools" not in base
    assert settings("low", 1024, 8192, default_tools=[]) == base

    enabled = settings("low", 1024, 8192, default_tools=BUILTIN_POSIX_TOOLS)
    assert enabled["defaultTools"] == list(EXPECTED_POSIX_BUILTINS)

    argv = command("node", "cli.js", "ext.ts", "session.jsonl", "mock-reasoner", "low", mode="rpc")
    assert "--tools" not in argv


@pytest.mark.asyncio
async def test_acceptance_writes_default_tools_for_all_7_posix(tmp_path, monkeypatch, provider):
    import reverpi.acceptance as acc

    monkeypatch.setattr(acc, "pi_paths", lambda _: ("node", "cli.js", "test", "test"))
    gw_dir = tmp_path / "gateway"
    app = create_app(provider, StudyConfig(methods=["pi_original"]), gw_dir)
    # Fail right after settings.json is written so we verify exact acceptance.py wiring cheaply.
    async def fail_spawn(*args, **kwargs):
        raise RuntimeError("stop-after-settings")

    monkeypatch.setattr(acc.asyncio, "create_subprocess_exec", fail_spawn)
    try:
        with pytest.raises(RuntimeError, match="stop-after-settings"):
            await acc.native_acceptance(
                ROOT,
                gw_dir,
                "http://127.0.0.1:8765",
                tmp_path / "accept_out",
                ["pi_original"],
                acknowledge_unsandboxed=True,
            )
        config = tmp_path / "accept_out/pi_original/agent-config/settings.json"
        assert json.loads(config.read_text())["defaultTools"] == list(EXPECTED_POSIX_BUILTINS)
    finally:
        await app.state.client.close()


@requires_pi
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "recovery_interface", "recovery_max_calls", "with_revalidation", "expected_ext"),
    [
        ("pi_original", "legacy", 5, False, set()),
        ("mask", "legacy", 0, False, set()),
        ("mask", "legacy", 5, False, {"recover_evidence"}),
        ("mask", "split_v1", 5, False, {"recover_evidence", "search_evidence"}),
        (
            "mask",
            "split_v1",
            5,
            True,
            {"recover_evidence", "search_evidence", "revalidate_evidence"},
        ),
    ],
)
async def test_real_pi_0842_launch_exposes_all_7_builtins_and_dynamic_extensions(
    tmp_path, method, recovery_interface, recovery_max_calls, with_revalidation, expected_ext
):
    observed_tool_names: list[list[str]] = []
    provider = Provider(
        name="scripted-tools",
        mock=True,
        base_url="http://127.0.0.1:1/v1",
        model="mock-reasoner",
        requests_per_minute=100000,
        tokens_per_minute=100000000,
        retry={"total_seconds": 30, "base_seconds": 0, "cap_seconds": 0},
    )

    def supplier(request):
        body = json.loads(request.content)
        observed_tool_names.append([t["function"]["name"] for t in body.get("tools", [])])
        return httpx.Response(
            200,
            json={
                "id": "scripted-tools-1",
                "model": provider.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "TOOLS_OBSERVED"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 4},
            },
        )

    cfg = StudyConfig(
        methods=[method],
        compression=CompressionConfig(recovery_calls=recovery_max_calls),
        online_projection=OnlineProjectionConfig(recovery_interface=recovery_interface),
        budget=Budget(max_total_tokens=1000000, per_cell_tokens=200000),
    )
    app = create_app(provider, cfg, tmp_path / "gateway", transport=httpx.MockTransport(supplier))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Acknowledge readiness.")
    token_file = tmp_path / "token.txt"
    token_file.write_text(app.state.sessions.create("cell-1", method))
    token_file.chmod(0o600)

    registry = None
    registry_sha = None
    if with_revalidation:
        (workspace / "check.py").write_text("assert 1 == 1\n")
        registry = tmp_path / "registry.json"
        registry.write_text(
            canonical(
                {
                    "schema": 1,
                    "verifiers": [
                        {
                            "id": "check",
                            "argv": [sys.executable, "-B", "check.py"],
                            "inputs": ["check.py"],
                            "timeout_seconds": 5,
                        }
                    ],
                }
            )
        )
        registry.chmod(0o400)
        registry_sha = hashlib.sha256(registry.read_bytes()).hexdigest()

    try:
        with _loopback_gateway(app) as url:
            status = await launch(
                ROOT,
                workspace,
                prompt,
                tmp_path / "run",
                url,
                token_file,
                wall_seconds=45,
                max_tools=4,
                max_turns=3,
                acknowledge_unsandboxed=True,
                verifier_registry=registry,
                verifier_registry_sha=registry_sha,
                max_revalidations=1,
            )
        assert status["status"] == "completed"
        assert len(observed_tool_names) == 1
        assert set(observed_tool_names[0]) == set(EXPECTED_POSIX_BUILTINS) | expected_ext
    finally:
        await app.state.client.close()


@requires_pi
@pytest.mark.asyncio
async def test_real_pi_0842_executes_all_builtins_and_tracks_workspace_epoch(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "alpha.txt").write_text("needle_token_924\nother_line\n")
    (workspace / "sub").mkdir()
    (workspace / "sub" / "beta.txt").write_text("hello world\n")

    provider = Provider(
        name="scripted-search",
        mock=True,
        base_url="http://127.0.0.1:1/v1",
        model="mock-reasoner",
        requests_per_minute=100000,
        tokens_per_minute=100000000,
        retry={"total_seconds": 30, "base_seconds": 0, "cap_seconds": 0},
    )
    tool_outputs: list[tuple[str, str]] = []
    calls = [
        ("call_ls", "ls", {"path": "."}),
        ("call_find", "find", {"pattern": "*.txt"}),
        ("call_grep", "grep", {"pattern": "needle_token_924"}),
        ("call_write", "write", {"path": "note.txt", "content": "before"}),
        ("call_edit", "edit", {"path": "note.txt", "edits": [{"oldText": "before", "newText": "after"}]}),
        ("call_read", "read", {"path": "note.txt"}),
        ("call_bash", "bash", {"command": "printf shell_ok"}),
    ]

    def supplier(request):
        body = json.loads(request.content)
        tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
        if len(tool_msgs) < len(calls):
            if tool_msgs:
                tool_outputs.append((calls[len(tool_msgs) - 1][1], tool_msgs[-1]["content"]))
            call_id, name, args = calls[len(tool_msgs)]
            msg = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                ],
            }
            finish = "tool_calls"
        else:
            tool_outputs.append((calls[-1][1], tool_msgs[-1]["content"]))
            msg = {"role": "assistant", "content": "DONE"}
            finish = "stop"
        return httpx.Response(
            200,
            json={
                "id": f"scripted-search-{len(tool_msgs)}",
                "model": provider.model,
                "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6},
            },
        )

    cfg = StudyConfig(
        methods=["mask"],
        online_projection=OnlineProjectionConfig(recovery_interface="split_v1"),
        budget=Budget(max_total_tokens=1000000, per_cell_tokens=200000),
    )
    app = create_app(provider, cfg, tmp_path / "gateway", transport=httpx.MockTransport(supplier))
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Exercise the built-ins in this disposable workspace.")
    token_file = tmp_path / "token.txt"
    token_file.write_text(app.state.sessions.create("cell-search", "mask"))
    token_file.chmod(0o600)

    try:
        with _loopback_gateway(app) as url:
            status = await launch(
                ROOT,
                workspace,
                prompt,
                tmp_path / "run",
                url,
                token_file,
                wall_seconds=45,
                max_tools=len(calls),
                max_turns=len(calls) + 2,
                acknowledge_unsandboxed=True,
            )
        assert status["status"] == "completed"
        by_name = dict(tool_outputs)
        assert "alpha.txt" in by_name["ls"]
        assert "beta.txt" in by_name["find"]
        assert "needle_token_924" in by_name["grep"]

        assert (workspace / "note.txt").read_text() == "after"
        assert "after" in by_name["read"]
        assert "shell_ok" in by_name["bash"]
        events = [
            json.loads(line)
            for line in (tmp_path / "run" / "events.jsonl").read_text().splitlines()
            if line.strip()
        ]
        ends = [e for e in events if e.get("type") == "tool_execution_end"]
        assert [e["toolName"] for e in ends] == [name for _, name, _ in calls]
        epoch = 0
        for ev in ends:
            if ev["toolName"] in {"write", "edit", "bash"}:
                epoch += 1
            assert ev["isError"] is False
            obs = ev["result"]["details"]["rever_observation"]
            assert obs["dependencies"]["workspace_epoch"] == str(epoch)
            assert obs["updates"]["workspace_epoch"] == str(epoch)
    finally:
        await app.state.client.close()
