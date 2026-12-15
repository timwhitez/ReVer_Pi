from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import socket
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from reverpi.config import Budget, CompressionConfig, OnlineProjectionConfig, Provider, StudyConfig
from reverpi.gateway import create_app
from reverpi.launcher import command, launch, settings
from reverpi.util import bytes_digest, canonical, digest, source_manifest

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

    enabled = settings("low", 1024, 8192, default_tools=BUILTIN_POSIX_TOOLS)
    assert enabled["defaultTools"] == list(EXPECTED_POSIX_BUILTINS)

    argv = command("node", "cli.js", "ext.ts", "session.jsonl", "mock-reasoner", "low", mode="rpc")
    assert "--tools" not in argv


@pytest.mark.asyncio
async def test_harbor_setup_enables_all_7_builtin_tools(tmp_path, provider, monkeypatch):
    names = [
        "harbor",
        "harbor.agents",
        "harbor.agents.base",
        "harbor.environments",
        "harbor.environments.base",
        "harbor.models",
        "harbor.models.agent",
        "harbor.models.agent.context",
    ]
    for name in names:
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))

    class Base:
        def __init__(self, *args, logs_dir=None, **kwargs):
            self.logs_dir = Path(logs_dir)

    sys.modules["harbor.agents.base"].BaseAgent = Base
    sys.modules["harbor.environments.base"].BaseEnvironment = object
    sys.modules["harbor.models.agent.context"].AgentContext = SimpleNamespace
    old = sys.modules.pop("reverpi.harbor_agent", None)
    try:
        mod = importlib.import_module("reverpi.harbor_agent")
        app = create_app(provider, StudyConfig(methods=["pi_original", "mask"]), tmp_path / "gateway")
        worker = tmp_path / "worker.tgz"
        worker.write_bytes(b"contract-double-only")
        root = Path(__file__).resolve().parents[1]
        Path(str(worker) + ".json").write_text(
            canonical(
                {
                    "archive_sha256": bytes_digest(worker.read_bytes()),
                    "source_sha": digest(source_manifest(root)),
                }
            )
        )

        class Env:
            def __init__(self):
                self.contents = {}
                self.commands = []

            async def upload_file(self, src, dst):
                self.contents[dst] = Path(src).read_bytes()

            async def download_dir(self, src, dst):
                return None

            async def exec(self, cmd, env=None, timeout_sec=None):
                self.commands.append(cmd)
                return SimpleNamespace(return_code=0, stdout="v22.23.5", stderr="")

        try:
            for method in ("pi_original", "mask"):
                env = Env()
                logs_dir = tmp_path / f"logs_{method}"
                agent = mod.ReVerPiAgent(
                    logs_dir=logs_dir,
                    gateway_run=str(tmp_path / "gateway"),
                    gateway_url="http://gateway:8765",
                    worker_archive=str(worker),
                    method=method,
                    cell_id=f"cell-{method}",
                )
                await agent.setup(env)
                uploaded = json.loads(env.contents[agent.runtime + "/agent-config/settings.json"])
                setup_doc = json.loads((logs_dir / "reverpi_setup.json").read_text())
                assert uploaded["defaultTools"] == list(EXPECTED_POSIX_BUILTINS)
                assert setup_doc["pi_settings"]["defaultTools"] == list(EXPECTED_POSIX_BUILTINS)
        finally:
            await app.state.client.close()
    finally:
        sys.modules.pop("reverpi.harbor_agent", None)
        if old is not None:
            sys.modules["reverpi.harbor_agent"] = old


@pytest.mark.asyncio
async def test_acceptance_writes_default_tools_for_all_7_posix(tmp_path, monkeypatch):
    import reverpi.acceptance as acc

    captured_settings = []
    real_settings = acc.settings

    def spy_settings(*args, **kwargs):
        result = real_settings(*args, **kwargs)
        captured_settings.append(result)
        return result

    monkeypatch.setattr(acc, "settings", spy_settings)

    root = Path(__file__).resolve().parents[1]
    provider = Provider(
        name="scripted-accept",
        mock=True,
        base_url="http://127.0.0.1:1/v1",
        model="mock-reasoner",
        requests_per_minute=100000,
        tokens_per_minute=100000000,
        retry={"total_seconds": 30, "base_seconds": 0, "cap_seconds": 0},
    )
    gw_dir = tmp_path / "gateway"
    app = create_app(provider, StudyConfig(methods=["pi_original"]), gw_dir)
    # Fail right after settings.json is written so we verify exact acceptance.py wiring cheaply.
    async def fail_spawn(*args, **kwargs):
        raise RuntimeError("stop-after-settings")

    monkeypatch.setattr(acc.asyncio, "create_subprocess_exec", fail_spawn)
    try:
        with pytest.raises(RuntimeError, match="stop-after-settings"):
            await acc.native_acceptance(
                root,
                gw_dir,
                "http://127.0.0.1:8765",
                tmp_path / "accept_out",
                ["pi_original"],
                acknowledge_unsandboxed=True,
            )
        assert len(captured_settings) == 1
        assert captured_settings[0]["defaultTools"] == list(EXPECTED_POSIX_BUILTINS)
    finally:
        await app.state.client.close()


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
    root = Path(__file__).resolve().parents[1]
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
                root,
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


@pytest.mark.asyncio
async def test_real_pi_0842_executes_grep_find_ls_without_advancing_workspace_epoch(tmp_path):
    root = Path(__file__).resolve().parents[1]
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
            msg = {"role": "assistant", "content": "ALL_THREE_SEARCH_TOOLS_RAN"}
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
    prompt.write_text("Inspect files using ls, find, and grep.")
    token_file = tmp_path / "token.txt"
    token_file.write_text(app.state.sessions.create("cell-search", "mask"))
    token_file.chmod(0o600)

    try:
        with _loopback_gateway(app) as url:
            status = await launch(
                root,
                workspace,
                prompt,
                tmp_path / "run",
                url,
                token_file,
                wall_seconds=45,
                max_tools=6,
                max_turns=6,
                acknowledge_unsandboxed=True,
            )
        assert status["status"] == "completed"
        by_name = dict(tool_outputs)
        assert "alpha.txt" in by_name["ls"]
        assert "beta.txt" in by_name["find"]
        assert "needle_token_924" in by_name["grep"]

        # Verify workspaceEpoch remained 0 across all read-only grep/find/ls tool executions.
        events = [
            json.loads(line)
            for line in (tmp_path / "run" / "events.jsonl").read_text().splitlines()
            if line.strip()
        ]
        tool_end_events = [
            e for e in events if e.get("type") == "tool_execution_end" and e.get("toolName") in {"ls", "find", "grep"}
        ]
        assert {e["toolName"] for e in tool_end_events} == {"ls", "find", "grep"}
        for ev in tool_end_events:
            assert ev.get("isError") is False
            obs = ev["result"]["details"]["rever_observation"]
            assert obs["dependencies"]["workspace_epoch"] == "0"
            assert obs["updates"]["workspace_epoch"] == "0"
    finally:
        await app.state.client.close()
