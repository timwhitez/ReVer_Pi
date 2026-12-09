"""Issue #27 contract tests: ingress_freeze window projection and offline prefix-cache audit."""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import httpx
from pydantic import ValidationError
import pytest

from reverpi.config import (
    Budget,
    CompressionConfig,
    OnlineProjectionConfig,
    Prices,
    Provider,
    StudyConfig,
    online_admission,
)
from reverpi.errors import LabError
from reverpi.gateway import create_app
from reverpi.memory import Archive, observation_stats
from reverpi.online_projection import MARKER, PROTECTED_TOOLS, ObservationMeta, ProjectionStore
from reverpi.paired_metrics import counts, simulated_weighted_tau
from reverpi.prefix_cache_audit import (
    COMPARISON_SCHEMA,
    DEFAULT_ALPHA_C,
    DEFAULT_ALPHA_O,
    DEFAULT_ALPHA_U,
    SCHEMA,
    audit_gateway_run,
    audit_request_sequence,
    canonical_request_prefix_bytes,
    compare_projection_policies,
    first_differing_byte_offset,
    synthetic_multi_turn_trajectory,
)
from reverpi.protocols import Message
from reverpi.util import canonical, digest, strict_json_loads

ROOT = Path(__file__).resolve().parents[1]


def _make_meta(messages: list[Message], *, errors: set[str] | None = None) -> list[ObservationMeta]:
    names = {c["id"]: c["name"] for m in messages for c in m.calls}
    err_ids = errors or set()
    return [
        ObservationMeta(
            call_id=m.call_id,
            tool_name=names[m.call_id],
            content_sha=digest(m.content),
            is_error=m.call_id in err_ids,
        )
        for m in messages
        if m.role == "tool" and m.call_id is not None
    ]


def _parse_receipt_header(content: str) -> dict:
    assert content.startswith(MARKER)
    first_line = content.split("\n", 1)[0]
    assert first_line.endswith("]")
    return strict_json_loads(first_line[len(MARKER):-1])


def test_default_off_and_frozen_config_digest_compatibility():
    default_cfg = OnlineProjectionConfig()
    assert default_cfg.mode == "off"
    assert default_cfg.ingress_threshold_chars == 10240
    for legacy_mode in ("off", "observe", "apply"):
        cfg = StudyConfig(methods=["mask"], online_projection={"mode": legacy_mode})
        dumped = cfg.model_dump()
        assert "ingress_threshold_chars" not in dumped["online_projection"]
        assert StudyConfig.model_validate(dumped) == cfg
    freeze_cfg = StudyConfig(
        methods=["mask"],
        online_projection={"mode": "ingress_freeze", "ingress_threshold_chars": 4096, "excerpt_bytes": 512},
    )
    dumped_freeze = freeze_cfg.model_dump()
    assert dumped_freeze["online_projection"]["mode"] == "ingress_freeze"
    assert dumped_freeze["online_projection"]["ingress_threshold_chars"] == 4096
    assert StudyConfig.model_validate(dumped_freeze) == freeze_cfg


@pytest.mark.parametrize("bad", [
    {"mode": "ingress_freeze", "ingress_threshold_chars": 512, "excerpt_bytes": 512},
    {"mode": "ingress_freeze", "ingress_threshold_chars": 512, "excerpt_bytes": 1024},
    {"mode": "ingress_freeze", "ingress_threshold_chars": 100, "excerpt_bytes": 128},
    {"mode": "ingress_freeze", "ingress_threshold_chars": True},
])
def test_ingress_freeze_invalid_config_rejected(bad):
    with pytest.raises(ValidationError):
        OnlineProjectionConfig(**bad)


def test_ingress_freeze_live_admission_follows_same_safety_envelope():
    live_uncertified = Provider(
        name="live",
        model="custom-model",
        effort="low",
        concurrency=1,
        mock=False,
        base_url="https://api.example.invalid/v1",
    )
    study = StudyConfig(methods=["mask"], online_projection={"mode": "ingress_freeze"})
    refused = online_admission(live_uncertified, study)
    assert refused["allowed"] is False
    declared_provider = live_uncertified.model_copy(update={"expected_response_model": "custom-model"})
    declared_study = StudyConfig(
        methods=["mask"],
        online_projection={"mode": "ingress_freeze", "admission": "operator_declared"},
    )
    allowed = online_admission(declared_provider, declared_study)
    assert allowed["allowed"] is True and allowed["certified"] is False


def test_ingress_bounding_before_first_send_and_char_line_metadata(tmp_path):
    cfg = OnlineProjectionConfig(
        mode="ingress_freeze",
        recovery_interface="split_v1",
        ingress_threshold_chars=600,
        excerpt_bytes=128,
    )
    store = ProjectionStore(tmp_path / "projection.sqlite", cfg)
    archive = Archive(tmp_path / "archive.sqlite", CompressionConfig(recovery_calls=10, recovery_search_mode="match"))

    big_text = ("START_LINE\n"
                + ("row=" + "alpha_中_😀_" * 4 + "\n") * 15
                + "NEEDLE_SPAN_42\n"
                + ("row=" + "alpha_中_😀_" * 4 + "\n") * 15
                + "END_LINE")
    exact_threshold_text = "x" * 600
    assert len(big_text) > 600
    assert len(exact_threshold_text) == 600

    messages = [
        Message("system", "Follow instructions."),
        Message("user", "Inspect files."),
        Message("assistant", "", [
            {"id": "c_big", "name": "read", "arguments": {"path": "big.txt"}},
            {"id": "c_exact", "name": "read", "arguments": {"path": "exact.txt"}},
        ], reasoning="read both"),
        Message("tool", big_text, call_id="c_big"),
        Message("tool", exact_threshold_text, call_id="c_exact"),
    ]
    meta = _make_meta(messages)
    rec = store.prepare("cell1", "op1", digest("op1"), messages, meta, archive)
    store.complete("cell1", "op1")

    # Oversized observation is bounded BEFORE its very first upstream send.
    assert rec["applied_count"] == 1
    assert rec["window_epoch"] == 0
    sent_big = rec["sent_messages"][3]["content"]
    sent_exact = rec["sent_messages"][4]["content"]
    assert sent_exact == exact_threshold_text
    info = _parse_receipt_header(sent_big)
    expected_stats = observation_stats(big_text)
    assert info == {
        "handle": digest(big_text),
        "tool": "read",
        "original_bytes": expected_stats["original_bytes"],
        "total_chars": len(big_text),
        "total_lines": len(big_text.splitlines()),
        "offset_unit": "unicode_codepoints",
    }
    assert "[head]\nSTART_LINE" in sent_big and "END_LINE\n[tail]" in sent_big
    assert "NEEDLE_SPAN_42" not in sent_big

    # Archived exactly once in archive.sqlite; exact search and interval recall succeed.
    assert archive.has_blob("cell1", digest(big_text))
    with sqlite3.connect(archive.path) as db:
        blob_count = db.execute("SELECT COUNT(*) FROM blobs WHERE namespace=? AND handle=?", ("cell1", digest(big_text))).fetchone()[0]
    assert blob_count == 1

    search_res = archive.recover("cell1", "s1", query="NEEDLE_SPAN_42", chars=120)
    hit = search_res["matches"][0]
    assert hit["handle"] == digest(big_text)
    exact_res = archive.recover("cell1", "r1", handle=hit["handle"], start=hit["match_start"], chars=len("NEEDLE_SPAN_42"))
    assert exact_res["text"] == "NEEDLE_SPAN_42"


@pytest.mark.parametrize("protected_tool", sorted(PROTECTED_TOOLS))
def test_protected_tools_strictly_exempt_under_ingress_freeze(tmp_path, protected_tool):
    cfg = OnlineProjectionConfig(
        mode="ingress_freeze",
        recovery_interface="split_v1",
        ingress_threshold_chars=512,
        excerpt_bytes=128,
    )
    store = ProjectionStore(tmp_path / "projection.sqlite", cfg)
    archive = Archive(tmp_path / "archive.sqlite", CompressionConfig(recovery_calls=10))
    huge_protected_output = "RECOVERED_EVIDENCE:" + ("0123456789abcdef" * 120)
    assert len(huge_protected_output) > 512

    messages = [
        Message("user", "Check archive."),
        Message("assistant", "", [{"id": "p1", "name": protected_tool, "arguments": {"query": "x"}}]),
        Message("tool", huge_protected_output, call_id="p1"),
    ]
    meta = _make_meta(messages)
    for turn in range(4):
        rec = store.prepare("cell", f"op_{turn}", digest(f"op_{turn}"), messages, meta, archive)
        store.complete("cell", f"op_{turn}")
        assert rec["applied_count"] == 0 and rec["eligible_count"] == 0
        assert rec["sent_messages"][2]["content"] == huge_protected_output
        assert rec["observations"][0]["reason"] == "recovery_or_current_verification"


def test_consecutive_turns_preserve_100_percent_byte_identical_prefix_and_freeze_committed_rows(tmp_path):
    cfg = OnlineProjectionConfig(
        mode="ingress_freeze",
        recovery_interface="split_v1",
        ingress_threshold_chars=600,
        min_observation_bytes=1024,  # Even if smaller than byte size, committed verbatim rows must never mutate.
        excerpt_bytes=128,
        full_exposures=1,
        keep_recent_results=1,
    )
    store = ProjectionStore(tmp_path / "projection.sqlite", cfg)
    archive = Archive(tmp_path / "archive.sqlite", CompressionConfig(recovery_calls=10))

    big_1 = "BIG_ONE_HEAD\n" + ("a" * 50 + "\n") * 30 + "BIG_ONE_TAIL"
    below_thresh_multibyte = "中" * 500  # 500 chars <= 600 chars threshold, 1500 UTF-8 bytes >= min_observation_bytes!
    err_big = "ERROR_OUTPUT\n" + ("e" * 60 + "\n") * 25
    recovered_big = "EXACT_RECOVERED\n" + ("r" * 60 + "\n") * 25
    big_2 = "BIG_TWO_HEAD\n" + ("b" * 50 + "\n") * 30 + "BIG_TWO_TAIL"

    history: list[Message] = [Message("system", "System prompt."), Message("user", "Start audit.")]
    turn_specs = [
        ("t1", "read", big_1, False),
        ("t2", "read", below_thresh_multibyte, False),
        ("t3", "bash", err_big, True),
        ("t4", "recover_evidence", recovered_big, False),
        ("t5", "read", big_2, False),
    ]
    errors: set[str] = set()
    sent_snapshots: list[list[dict]] = []
    prefix_bytes_snapshots: list[bytes] = []

    for idx, (cid, tool_name, output, is_err) in enumerate(turn_specs):
        if is_err:
            errors.add(cid)
        history = [
            *history,
            Message("assistant", "", [{"id": cid, "name": tool_name, "arguments": {"step": idx}}], reasoning=f"step-{idx}"),
            Message("tool", output, call_id=cid),
        ]
        # Re-open store mid-window on turn 3 to verify SQLite durability of window_frozen.
        active_store = ProjectionStore(store.path, cfg) if idx == 3 else store
        meta = _make_meta(history, errors=errors)
        op = f"turn_{idx}"
        payload_sha = digest({"op": op, "messages": [asdict(m) for m in history]})
        rec = active_store.prepare("cell", op, payload_sha, history, meta, archive)
        active_store.complete("cell", op)

        sent = rec["sent_messages"]
        curr_bytes, _, _ = canonical_request_prefix_bytes({"messages": sent})
        if sent_snapshots:
            prev_sent = sent_snapshots[-1]
            prev_bytes = prefix_bytes_snapshots[-1]
            # Message-level prefix equality
            assert sent[:len(prev_sent)] == prev_sent
            # Byte-level 100% prefix identity: first differing byte is strictly after turn t prefix
            assert curr_bytes.startswith(prev_bytes)
            diff_offset = first_differing_byte_offset(prev_bytes, curr_bytes)
            assert diff_offset == len(prev_bytes)
            assert diff_offset > len(prev_bytes) - 1
        sent_snapshots.append(sent)
        prefix_bytes_snapshots.append(curr_bytes)

    # Verify below_thresh_multibyte stayed verbatim across turns 2..5 despite 1500 bytes and 4 exposures!
    assert sent_snapshots[-1][5]["content"] == below_thresh_multibyte
    # Verify big_1 and big_2 were bounded on ingress and stayed identical.
    assert sent_snapshots[-1][3]["content"].startswith(MARKER)
    assert sent_snapshots[-1][11]["content"].startswith(MARKER)
    # Verify error and recover_evidence outputs stayed verbatim.
    assert sent_snapshots[-1][7]["content"] == err_big
    assert sent_snapshots[-1][9]["content"] == recovered_big

    # Explicit compaction window advancement resets epoch cleanly and is idempotent on compact_op.
    assert store.window_epoch("cell") == 0
    assert store.advance_window("cell", compact_op="compact_1") == 1
    assert store.advance_window("cell", compact_op="compact_1") == 1
    assert store.window_epoch("cell") == 1

    # Post-compaction window starts cleanly at epoch 1 and preserves prefix across subsequent turns.
    compacted_base = [
        Message("system", "System prompt."),
        Message("user", "[Compacted checkpoint summary]\nContinue from module C."),
        Message("assistant", "", [{"id": "post_1", "name": "read", "arguments": {"path": "c.txt"}}]),
        Message("tool", "POST_COMPACT_HEAD\n" + ("c" * 60 + "\n") * 20 + "POST_COMPACT_TAIL", call_id="post_1"),
    ]
    r_post1 = store.prepare("cell", "post_op1", digest("post_op1"), compacted_base, _make_meta(compacted_base), archive)
    store.complete("cell", "post_op1")
    assert r_post1["window_epoch"] == 1 and r_post1["applied_count"] == 1

    compacted_next = [
        *compacted_base,
        Message("assistant", "", [{"id": "post_2", "name": "read", "arguments": {"path": "small.txt"}}]),
        Message("tool", "short post-compact note", call_id="post_2"),
    ]
    r_post2 = store.prepare("cell", "post_op2", digest("post_op2"), compacted_next, _make_meta(compacted_next), archive)
    store.complete("cell", "post_op2")
    b1, _, _ = canonical_request_prefix_bytes(r_post1)
    b2, _, _ = canonical_request_prefix_bytes(r_post2)
    assert first_differing_byte_offset(b1, b2) == len(b1)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
async def test_gateway_ingress_freeze_wire_prefix_recover_and_compact_epoch(tmp_path, provider, protocol):
    seen_bodies: list[dict] = []

    def supplier(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content))
        if protocol == "chat_completions":
            payload = {
                "id": f"resp_{len(seen_bodies)}",
                "model": "mock-reasoner",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ack"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 8, "prompt_tokens_details": {"cached_tokens": 80}},
            }
        else:
            payload = {
                "id": f"resp_{len(seen_bodies)}",
                "model": "mock-reasoner",
                "status": "completed",
                "output": [{"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                            "content": [{"type": "output_text", "text": "ack"}]}],
                "usage": {"input_tokens": 120, "output_tokens": 8, "input_tokens_details": {"cached_tokens": 80}},
            }
        return httpx.Response(200, json=payload)

    prov = provider.model_copy(update={"protocol": protocol})
    study = StudyConfig(
        methods=["mask", "pi_original"],
        compression=CompressionConfig(recovery_calls=6, recovery_chars=4000, recovery_search_mode="match"),
        online_projection={
            "mode": "ingress_freeze",
            "recovery_interface": "split_v1",
            "ingress_threshold_chars": 800,
            "excerpt_bytes": 160,
        },
        budget=Budget(max_total_tokens=1_000_000, per_cell_tokens=500_000),
    )
    run_dir = tmp_path / f"gw_{protocol}"
    app = create_app(prov, study, run_dir, transport=httpx.MockTransport(supplier))
    token = app.state.sessions.create("sess1", "mask")
    orig_token = app.state.sessions.create("orig1", "pi_original")

    big_obs = ("TOP_HEADER\n"
               + ("padding_line_" + "x" * 40 + "\n") * 15
               + "EXACT_SECRET_MARKER=998877\n"
               + ("padding_line_" + "x" * 40 + "\n") * 15
               + "BOTTOM_FOOTER")
    small_obs = "small_observation_kept_verbatim"

    def _assistant_call(cid: str, name: str, arg: dict) -> Message:
        items = ([
            {"type": "function_call", "id": f"fc_{cid}", "call_id": cid, "name": name, "arguments": canonical(arg)}
        ] if protocol == "responses" else None)
        reasoning = None if protocol == "responses" else "plan"
        return Message("assistant", "", [{"id": cid, "name": name, "arguments": arg}], reasoning=reasoning, response_items=items)

    t1_msgs = [
        Message("system", "Be precise."),
        Message("user", "Read file 1."),
        _assistant_call("c1", "read", {"path": "file1.txt"}),
        Message("tool", big_obs, call_id="c1"),
    ]
    t2_msgs = [
        *t1_msgs,
        _assistant_call("c2", "read", {"path": "file2.txt"}),
        Message("tool", small_obs, call_id="c2"),
    ]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local",
        headers={"Authorization": "Bearer " + token},
    ) as client:
        try:
            info0 = (await client.get("/session")).json()
            assert info0["online_projection"]["mode"] == "ingress_freeze"
            assert info0["online_projection"]["window_epoch"] == 0

            # Turn 1: oversized observation bounded before first upstream send
            r1 = await client.post("/complete", json={
                "op": "op1",
                "messages": [asdict(m) for m in t1_msgs],
                "observation_meta": [m.model_dump() for m in _make_meta(t1_msgs)],
            })
            assert r1.status_code == 200 and "error" not in r1.json()

            # Turn 2: small observation stays verbatim; turn 1 prefix stays 100% byte-identical
            r2 = await client.post("/complete", json={
                "op": "op2",
                "messages": [asdict(m) for m in t2_msgs],
                "observation_meta": [m.model_dump() for m in _make_meta(t2_msgs)],
            })
            assert r2.status_code == 200 and "error" not in r2.json()

            # Search and recover exact interval via /recover, then send Turn 3 with protected tool output
            s_resp = await client.post("/recover", json={"op": "rec_search", "query": "EXACT_SECRET_MARKER=", "chars": 160})
            assert s_resp.status_code == 200
            match = s_resp.json()["matches"][0]
            assert match["handle"] == digest(big_obs)

            span_len = len("EXACT_SECRET_MARKER=998877")
            e_resp = await client.post("/recover", json={
                "op": "rec_exact",
                "handle": match["handle"],
                "start": match["match_start"],
                "chars": span_len,
            })
            assert e_resp.status_code == 200 and e_resp.json()["text"] == "EXACT_SECRET_MARKER=998877"

            # Protected tool output exceeding threshold must remain unmasked on Turn 3
            huge_recovered_payload = json.dumps({**e_resp.json(), "padding": "P" * 1200})
            t3_msgs = [
                *t2_msgs,
                _assistant_call("c3", "recover_evidence", {"handle": match["handle"], "start": match["match_start"], "chars": span_len}),
                Message("tool", huge_recovered_payload, call_id="c3"),
            ]
            r3 = await client.post("/complete", json={
                "op": "op3",
                "messages": [asdict(m) for m in t3_msgs],
                "observation_meta": [m.model_dump() for m in _make_meta(t3_msgs)],
            })
            assert r3.status_code == 200 and "error" not in r3.json()

            assert len(seen_bodies) == 3
            wire_audit = audit_request_sequence(seen_bodies)
            assert wire_audit["totals"]["prefix_invalidation_events"] == 0
            for step in wire_audit["requests"][1:]:
                assert step["prefix_preserved"] is True
                assert step["first_differing_byte_offset"] == step["prior_request_utf8_bytes"]
            wire_key = "messages" if protocol == "chat_completions" else "input"
            out_field = "content" if protocol == "chat_completions" else "output"
            assert MARKER in canonical(seen_bodies[0][wire_key])
            assert "EXACT_SECRET_MARKER=998877" not in canonical(seen_bodies[0][wire_key])
            assert seen_bodies[2][wire_key][-1][out_field] == huge_recovered_payload

            # Explicit /compact boundary advances window_epoch cleanly and is idempotent on replay
            compact_body = {
                "op": "compact_boundary_1",
                "expected_revision": 0,
                "records": [{"id": "g1", "kind": "goal", "text": "Keep marker EXACT_SECRET_MARKER=998877"}],
            }
            c1 = await client.post("/compact", json=compact_body)
            assert c1.status_code == 200 and c1.json()["revision"] == 1
            c1_replay = await client.post("/compact", json=compact_body)
            assert c1_replay.status_code == 200 and c1_replay.json() == c1.json()

            info1 = (await client.get("/session")).json()
            assert info1["revision"] == 1
            assert info1["online_projection"]["window_epoch"] == 1

            # pi_original baseline remains unprojected on the same gateway
            orig_headers = {"Authorization": "Bearer " + orig_token}
            orig_info = (await client.get("/session", headers=orig_headers)).json()
            assert orig_info["online_projection"]["mode"] == "off"
            ro = await client.post("/complete", headers=orig_headers, json={"op": "orig_op1", "messages": [asdict(m) for m in t1_msgs]})
            assert ro.status_code == 200
            assert MARKER not in canonical(seen_bodies[-1][wire_key])
        finally:
            await app.state.client.close()

    # Audit the stopped gateway run read-only; observed ledger tokens are separated from simulated_weighted_tau
    run_audit = audit_gateway_run(run_dir, cell="sess1")
    assert run_audit["schema"] == SCHEMA
    assert run_audit["simulated_only"] is True and run_audit["billing_claim"] is False
    assert run_audit["totals"]["prefix_invalidation_events"] == 0
    assert run_audit["observed_ledger"]["present"] is True
    assert run_audit["observed_ledger"]["attempts"] == 3
    assert run_audit["observed_ledger"]["known_tokens"] == 3 * 128
    assert run_audit["observed_ledger"]["observed_input_tokens"] == 360
    assert run_audit["observed_ledger"]["observed_cached_input_tokens"] == 240
    assert run_audit["observed_ledger"]["observed_output_tokens"] == 24
    assert run_audit["observed_ledger"]["currency_is_fully_known"] is False
    assert run_audit["observed_ledger"]["currency_status"] == "unknown"
    assert run_audit["observed_ledger"]["observed_usd"] is None


def test_offline_prefix_cache_audit_compares_full_exposure_mask_and_ingress_freeze():
    turns = synthetic_multi_turn_trajectory(oversized_chars=20000, small_chars=300)
    report = compare_projection_policies(
        turns,
        ingress_threshold_chars=4096,
        min_observation_bytes=4096,
        excerpt_bytes=512,
        full_exposures=2,
        keep_recent_results=1,
    )
    assert report["schema"] == COMPARISON_SCHEMA
    assert report["simulated_only"] is True
    assert report["billing_claim"] is False
    assert report["network_called"] is False
    assert report["provider_tokenizer_used"] is False

    full_arm = report["arms"]["full"]
    exp_arm = report["arms"]["exposure_mask"]
    ing_arm = report["arms"]["ingress_freeze"]

    # Parameter grid matches (alpha_u=1.0, alpha_c in {0.05, 0.1, 0.2}, alpha_o in {2.0, 4.0})
    assert full_arm["parameter_grid"] == {
        "alpha_u": list(DEFAULT_ALPHA_U),
        "alpha_c": list(DEFAULT_ALPHA_C),
        "alpha_o": list(DEFAULT_ALPHA_O),
    }
    assert len(full_arm["simulated_weighted_tau"]) == 6

    # full and ingress_freeze preserve 100% of prior prefix across consecutive turns; exposure_mask invalidates mid-history
    assert full_arm["totals"]["prefix_invalidation_events"] == 0
    assert ing_arm["totals"]["prefix_invalidation_events"] == 0
    assert exp_arm["totals"]["prefix_invalidation_events"] >= 1

    for r in ing_arm["requests"][1:]:
        assert r["prefix_preserved"] is True
        assert r["first_differing_byte_offset"] == r["prior_request_utf8_bytes"]
        assert r["kappa_j"] == r["prior_request_utf8_bytes"]

    assert any(
        not r["prefix_preserved"] and r["first_differing_byte_offset"] < r["prior_request_utf8_bytes"]
        for r in exp_arm["requests"][1:]
    )

    # Across every grid point, ingress_freeze achieves lower simulated_weighted_tau than both full and exposure_mask,
    # while exposure_mask exhibits prefix-invalidation cost inversion.
    for row in report["summary"]["grid_comparison"]:
        assert row["tau_ingress_freeze"] < row["tau_full"]
        assert row["tau_ingress_freeze"] < row["tau_exposure_mask"]
        assert row["exposure_mask_inverts_vs_full"] is True


def test_audit_byte_proportional_tokens_and_paired_metrics_tau_helper():
    m1 = [Message("user", "hello" * 100)]
    m2 = [*m1, Message("assistant", "reply" * 40), Message("user", "next" * 50)]
    reqs = [
        {"messages": [asdict(x) for x in m1], "input_tokens": 100, "output_tokens": 20},
        {"messages": [asdict(x) for x in m2], "input_tokens": 180, "output_tokens": 30},
    ]
    res = audit_request_sequence(reqs, unit="byte_proportional_tokens")
    assert res["requests"][0]["L_j"] == 100 and res["requests"][0]["kappa_j"] == 0
    assert res["requests"][1]["L_j"] == 180 and res["requests"][1]["kappa_j"] == 100
    # At (alpha_u=1.0, alpha_c=0.1, alpha_o=2.0):
    # Turn 1: 1.0*100 + 0.1*0 + 2.0*20 = 140
    # Turn 2: 1.0*(180-100) + 0.1*100 + 2.0*30 = 80 + 10 + 60 = 150 -> total = 290.0
    match = next(g for g in res["simulated_weighted_tau"] if g["alpha_c"] == 0.1 and g["alpha_o"] == 2.0)
    assert match["simulated_weighted_tau"] == 290.0

    # Missing token counts in byte_proportional_tokens fails closed rather than inventing counts.
    with pytest.raises(ValueError, match="byte_proportional_tokens"):
        audit_request_sequence([{"messages": [asdict(x) for x in m1]}], unit="byte_proportional_tokens")

    # paired_metrics helper also keeps simulated_weighted_tau strictly separate from USD.
    pm = simulated_weighted_tau(
        [{"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 20},
         {"input_tokens": 180, "cached_input_tokens": 100, "output_tokens": 30}],
        alpha_u=1.0, alpha_c=0.1, alpha_o=2.0,
    )
    assert pm["simulated_weighted_tau"] == 290.0
    assert pm["simulated_only"] is True and pm["usd"] is None and pm["billing_claim"] is False
    assert pm["observed_tokens"] == counts([
        {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 20},
        {"input_tokens": 180, "cached_input_tokens": 100, "output_tokens": 30},
    ])


def test_cli_prefix_cache_audit_input_and_output_without_credentials(tmp_path):
    turns = synthetic_multi_turn_trajectory(oversized_chars=8000, small_chars=200)
    trace_file = tmp_path / "trace.json"
    out_file = tmp_path / "audit_out.json"
    trace_file.write_text(canonical(turns), encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if not k.startswith("REVER_") and "API_KEY" not in k}
    env["PYTHONPATH"] = str(ROOT / "src")
    proc = subprocess.run(
        [
            sys.executable, "-B", "-m", "reverpi", "prefix-cache-audit",
            "--input", str(trace_file),
            "--compare",
            "--ingress-threshold-chars", "2048",
            "--min-observation-bytes", "2048",
            "--excerpt-bytes", "256",
            "--out", str(out_file),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    stdout_report = strict_json_loads(proc.stdout)
    file_report = strict_json_loads(out_file.read_text(encoding="utf-8"))
    assert stdout_report == file_report
    assert file_report["schema"] == COMPARISON_SCHEMA
    assert file_report["summary"]["prefix_invalidation_events"]["ingress_freeze"] == 0
    assert file_report["summary"]["prefix_invalidation_events"]["exposure_mask"] >= 1


@pytest.mark.asyncio
async def test_historical_compact_replay_idempotency_and_crash_recovery(tmp_path, provider):
    """Regression for [P1]: c1 -> c2 -> turn in epoch 2 -> replay c1 -> replay c2 must not advance epoch or orphan window_frozen."""
    seen_bodies: list[dict] = []

    def supplier(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": f"resp_{len(seen_bodies)}",
            "model": "mock-reasoner",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 5},
        })

    study = StudyConfig(
        methods=["mask"],
        compression=CompressionConfig(recovery_calls=5),
        online_projection={
            "mode": "ingress_freeze",
            "recovery_interface": "split_v1",
            "ingress_threshold_chars": 600,
            "excerpt_bytes": 128,
        },
        budget=Budget(max_total_tokens=1_000_000, per_cell_tokens=500_000),
    )
    app = create_app(provider, study, tmp_path / "gw_compact_idem", transport=httpx.MockTransport(supplier))
    token = app.state.sessions.create("sess", "mask")
    proj: ProjectionStore = app.state.projection

    c1_body = {"op": "c1", "expected_revision": 0, "records": [{"id": "g1", "kind": "goal", "text": "Goal v1"}]}
    c2_body = {"op": "c2", "expected_revision": 1, "records": [{"id": "g2", "kind": "note", "text": "Step v2"}]}

    big_text = "EPOCH2_HEAD\n" + ("row_" + "x" * 40 + "\n") * 25 + "EPOCH2_MIDDLE_NEEDLE\n" + ("row_" + "y" * 40 + "\n") * 25 + "EPOCH2_TAIL"
    t1_msgs = [
        Message("system", "Sys"),
        Message("user", "Work in epoch 2"),
        Message("assistant", "", [{"id": "e2_c1", "name": "read", "arguments": {"path": "a.txt"}}], reasoning="r1"),
        Message("tool", big_text, call_id="e2_c1"),
    ]
    t2_msgs = [
        *t1_msgs,
        Message("assistant", "", [{"id": "e2_c2", "name": "read", "arguments": {"path": "b.txt"}}], reasoning="r2"),
        Message("tool", "short_followup", call_id="e2_c2"),
    ]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local",
        headers={"Authorization": "Bearer " + token},
    ) as client:
        try:
            r_c1 = await client.post("/compact", json=c1_body)
            assert r_c1.status_code == 200 and r_c1.json()["revision"] == 1
            assert proj.window_epoch("sess") == 1

            r_c2 = await client.post("/compact", json=c2_body)
            assert r_c2.status_code == 200 and r_c2.json()["revision"] == 2
            assert proj.window_epoch("sess") == 2

            # Complete a turn in epoch 2 so window_state and window_frozen(epoch=2) are populated
            comp1 = await client.post("/complete", json={
                "op": "turn_e2_1",
                "messages": [asdict(m) for m in t1_msgs],
                "observation_meta": [m.model_dump() for m in _make_meta(t1_msgs)],
            })
            assert comp1.status_code == 200

            with proj.db() as db:
                ws_before = dict(db.execute("SELECT * FROM window_state WHERE namespace='sess'").fetchone())
                frozen_before = [dict(r) for r in db.execute("SELECT * FROM window_frozen WHERE namespace='sess' AND window_epoch=2").fetchall()]
            assert ws_before["window_epoch"] == 2
            assert ws_before["last_op"] == "turn_e2_1" and ws_before["last_sent_sha"] is not None
            assert len(frozen_before) == 1

            # Replay historical c1 and then c2 (both at gateway layer and direct ProjectionStore layer)
            replay_c1 = await client.post("/compact", json=c1_body)
            assert replay_c1.status_code == 200 and replay_c1.json() == r_c1.json()
            replay_c2 = await client.post("/compact", json=c2_body)
            assert replay_c2.status_code == 200 and replay_c2.json() == r_c2.json()

            assert proj.advance_window("sess", compact_op="c1") == 1
            assert proj.advance_window("sess", compact_op="c2") == 2

            with proj.db() as db:
                ws_after = dict(db.execute("SELECT * FROM window_state WHERE namespace='sess'").fetchone())
                frozen_after = [dict(r) for r in db.execute("SELECT * FROM window_frozen WHERE namespace='sess' AND window_epoch=2").fetchall()]
            assert ws_after == ws_before
            assert frozen_after == frozen_before

            # Follow-up turn in epoch 2 still preserves 100% byte-identical prefix
            comp2 = await client.post("/complete", json={
                "op": "turn_e2_2",
                "messages": [asdict(m) for m in t2_msgs],
                "observation_meta": [m.model_dump() for m in _make_meta(t2_msgs)],
            })
            assert comp2.status_code == 200
            wire_audit = audit_request_sequence(seen_bodies)
            assert wire_audit["totals"]["prefix_invalidation_events"] == 0
            assert wire_audit["requests"][1]["first_differing_byte_offset"] == wire_audit["requests"][1]["prior_request_utf8_bytes"]

            # Simulate crash right after Sessions.commit for c3 (revision=3) BEFORE ProjectionStore.advance_window ran
            from reverpi.memory import Compressor, Memory, Record
            current_sess = app.state.sessions.get("sess")
            prev_mem = Memory.model_validate_json(current_sess["memory"])
            c3_records = [Record(id="g3", kind="note", text="Step v3")]
            c3_body = {"op": "c3", "expected_revision": 2, "records": [r.model_dump() for r in c3_records]}
            assert app.state.sessions.claim_compaction("sess", "c3", digest({"active_query": "", **c3_body}), 2) is None
            mem3 = await Compressor(study.compression, app.state.archive, app.state.client).compress(
                c3_records, "mask", cell="sess", previous=prev_mem,
            )
            committed_c3 = app.state.sessions.commit("sess", "c3", 2, mem3)
            assert committed_c3["revision"] == 3
            assert proj.window_epoch("sess") == 2 and not proj.has_compact_op("sess", "c3")

            # Replaying POST /compact op=c3 recovers window_epoch 2 -> 3 cleanly
            recovered = await client.post("/compact", json=c3_body)
            assert recovered.status_code == 200 and recovered.json() == committed_c3
            assert proj.window_epoch("sess") == 3 and proj.has_compact_op("sess", "c3")
        finally:
            await app.state.client.close()


@pytest.mark.asyncio
async def test_multicell_gateway_audit_and_compare_isolate_namespaces_and_scope_ledger(tmp_path, provider):
    """Regression for [P1] & [P2] & [P3]: multi-cell run sharing call_id='c1', interleaved turns, /compact epoch transition, plus pi_original session."""
    def supplier(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "id": "resp",
            "model": "mock-reasoner",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 60}},
        })

    study = StudyConfig(
        methods=["mask", "pi_original"],
        compression=CompressionConfig(recovery_calls=6),
        online_projection={
            "mode": "ingress_freeze",
            "recovery_interface": "split_v1",
            "ingress_threshold_chars": 600,
            "min_observation_bytes": 1024,
            "excerpt_bytes": 128,
        },
        budget=Budget(max_total_tokens=2_000_000, per_cell_tokens=500_000),
    )
    run_dir = tmp_path / "gw_multicell"
    app = create_app(provider, study, run_dir, transport=httpx.MockTransport(supplier))
    tok_a = app.state.sessions.create("cell_a", "mask")
    tok_b = app.state.sessions.create("cell_b", "mask")
    tok_orig = app.state.sessions.create("orig_1", "pi_original")

    # Both cell_a and cell_b use identical call_id="c1" and "c2" with completely different content!
    big_a = "CELL_A_HEAD\n" + ("alpha_" + "a" * 40 + "\n") * 25 + "CELL_A_TAIL"
    big_b = "CELL_B_HEAD\n" + ("bravo_" + "b" * 45 + "\n") * 25 + "CELL_B_TAIL"

    a_t1 = [
        Message("user", "Task A"),
        Message("assistant", "", [{"id": "c1", "name": "read", "arguments": {"path": "a1.txt"}}], reasoning="a1"),
        Message("tool", big_a, call_id="c1"),
    ]
    a_t2 = [
        *a_t1,
        Message("assistant", "", [{"id": "c2", "name": "read", "arguments": {"path": "a2.txt"}}], reasoning="a2"),
        Message("tool", "small_a2", call_id="c2"),
    ]
    a_post_compact = [
        Message("user", "[Compacted Task A]\nContinue."),
        Message("assistant", "", [{"id": "c3", "name": "read", "arguments": {"path": "a3.txt"}}], reasoning="a3"),
        Message("tool", "POST_COMPACT_A\n" + ("p" * 50 + "\n") * 25, call_id="c3"),
    ]
    b_t1 = [
        Message("user", "Task B completely different prefix"),
        Message("assistant", "", [{"id": "c1", "name": "read", "arguments": {"path": "b1.txt"}}], reasoning="b1"),
        Message("tool", big_b, call_id="c1"),
    ]
    b_t2 = [
        *b_t1,
        Message("assistant", "", [{"id": "c2", "name": "read", "arguments": {"path": "b2.txt"}}], reasoning="b2"),
        Message("tool", "small_b2", call_id="c2"),
    ]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        try:
            # Interleave cell_a, cell_b, and unprojected orig_1
            for tok, op, msgs, send_meta in [
                (tok_a, "op_a1", a_t1, True),
                (tok_b, "op_b1", b_t1, True),
                (tok_orig, "op_o1", a_t1, False),
                (tok_a, "op_a2", a_t2, True),
                (tok_b, "op_b2", b_t2, True),
                (tok_orig, "op_o2", a_t2, False),
            ]:
                payload = {"op": op, "messages": [asdict(m) for m in msgs]}
                if send_meta:
                    payload["observation_meta"] = [m.model_dump() for m in _make_meta(msgs)]
                r = await client.post("/complete", headers={"Authorization": "Bearer " + tok}, json=payload)
                assert r.status_code == 200 and "error" not in r.json(), r.text

            # Explicit /compact on cell_a advances cell_a to window_epoch=1, then cell_a reuses call_id="c1" in epoch 1!
            rc = await client.post(
                "/compact",
                headers={"Authorization": "Bearer " + tok_a},
                json={"op": "compact_a1", "expected_revision": 0, "records": [{"id": "ga", "kind": "goal", "text": "Task A"}]},
            )
            assert rc.status_code == 200 and rc.json()["revision"] == 1
            r_post = await client.post(
                "/complete",
                headers={"Authorization": "Bearer " + tok_a},
                json={
                    "op": "op_a3",
                    "messages": [asdict(m) for m in a_post_compact],
                    "observation_meta": [m.model_dump() for m in _make_meta(a_post_compact)],
                },
            )
            assert r_post.status_code == 200
        finally:
            await app.state.client.close()

    # 1. Direct multi-cell audit (cell=None): 5 projected requests (3 in cell_a, 2 in cell_b); orig_1 excluded from observed_ledger
    direct = audit_gateway_run(run_dir)
    assert direct["totals"]["request_count"] == 5
    assert direct["totals"]["namespaces"] == ["cell_a", "cell_b"]
    # cell_b turn 1 (index 1) must start fresh (kappa_j == 0, prefix_preserved == True), NOT diffed against cell_a!
    cell_b_first = next(r for r in direct["requests"] if r["namespace"] == "cell_b" and r["namespace_turn"] == 1)
    assert cell_b_first["kappa_j"] == 0 and cell_b_first["prior_request_utf8_bytes"] == 0 and cell_b_first["prefix_preserved"] is True
    # cell_b turn 2 preserves 100% of cell_b turn 1
    cell_b_second = next(r for r in direct["requests"] if r["namespace"] == "cell_b" and r["namespace_turn"] == 2)
    assert cell_b_second["prefix_preserved"] is True and cell_b_second["kappa_j"] == cell_b_first["L_j"]
    # Only cell_a's post-compaction turn (namespace_turn == 3) resets cell_a's prefix (1 invalidation total, 0 cross-cell false positives)
    assert direct["totals"]["prefix_invalidation_events"] == 1
    assert direct["observed_ledger"]["scoped_cells"] == ["cell_a", "cell_b"]
    assert direct["observed_ledger"]["attempts"] == 5
    assert direct["all_sessions_observed_ledger"]["attempts"] == 7

    # 2. Multi-cell compare=True replay: tracks window_epoch 0 -> 1 transition and isolates call_id="c1" across cells
    advance_calls: list[tuple[str, str | None]] = []
    orig_advance = ProjectionStore.advance_window

    def spy_advance(self, namespace: str, *, compact_op: str | None = None) -> int:
        advance_calls.append((namespace, compact_op))
        return orig_advance(self, namespace, compact_op=compact_op)

    from reverpi.prefix_cache_audit import _read_projection_records, replay_policy_sequence
    all_records = _read_projection_records(run_dir / "projection.sqlite")
    assert len(all_records) == 5

    # Run audit_gateway_run(..., compare=True) across the entire multi-cell, multi-epoch run!
    ProjectionStore.advance_window = spy_advance
    try:
        gw_cmp = audit_gateway_run(
            run_dir,
            compare=True,
            ingress_threshold_chars=600,
            min_observation_bytes=1024,
            excerpt_bytes=128,
        )
    finally:
        ProjectionStore.advance_window = orig_advance

    assert gw_cmp["summary"]["namespaces"] == ["cell_a", "cell_b"]
    assert gw_cmp["arms"]["ingress_freeze"]["totals"]["request_count"] == 5
    # Both apply and ingress_freeze replay branches detected cell_a's recorded window_epoch 0 -> 1 transition!
    assert [ns for ns, _ in advance_calls] == ["cell_a", "cell_a"]
    assert gw_cmp["observed_ledger"]["scoped_cells"] == ["cell_a", "cell_b"]
    assert gw_cmp["observed_ledger"]["attempts"] == 5
    assert gw_cmp["all_sessions_observed_ledger"]["attempts"] == 7

    # First 4 records (pre-compact interleaved cell_a + cell_b sharing call_id="c1", "c2") have 0 invalidations in ingress_freeze & full
    pre_compact_cmp = compare_projection_policies(
        all_records[:4],
        ingress_threshold_chars=600,
        min_observation_bytes=1024,
        excerpt_bytes=128,
    )
    assert pre_compact_cmp["summary"]["prefix_invalidation_events"]["ingress_freeze"] == 0
    assert pre_compact_cmp["summary"]["prefix_invalidation_events"]["full"] == 0

    # Decreasing recorded window_epoch within a namespace is rejected
    bad_epoch_turns = [
        {**all_records[0], "window_epoch": 2},
        {**all_records[2], "window_epoch": 1},
    ]
    with pytest.raises(ValueError, match="window_epoch"):
        replay_policy_sequence(bad_epoch_turns, policy="ingress_freeze")

    # 3. CLI --input ... --compare --ledger ... --cell cell_b filters input to cell_b and attaches cell_b's observed_ledger
    trace_path = tmp_path / "multicell_trace.json"
    trace_path.write_text(canonical(all_records), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("REVER_") and "API_KEY" not in k}
    env["PYTHONPATH"] = str(ROOT / "src")
    proc = subprocess.run(
        [
            sys.executable, "-B", "-m", "reverpi", "prefix-cache-audit",
            "--input", str(trace_path),
            "--compare",
            "--ledger", str(run_dir / "ledger.sqlite"),
            "--cell", "cell_b",
            "--ingress-threshold-chars", "600",
            "--min-observation-bytes", "1024",
            "--excerpt-bytes", "128",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    cli_cmp = strict_json_loads(proc.stdout)
    assert cli_cmp["arms"]["ingress_freeze"]["totals"]["request_count"] == 2
    assert cli_cmp["arms"]["ingress_freeze"]["totals"]["namespaces"] == ["cell_b"]
    assert cli_cmp["observed_ledger"]["present"] is True
    assert cli_cmp["observed_ledger"]["scoped_cells"] == ["cell_b"]
    assert cli_cmp["observed_ledger"]["attempts"] == 2
    assert cli_cmp["observed_ledger"]["known_tokens"] == 220
    assert cli_cmp["observed_ledger"]["observed_usd"] is None

    bad_cell = subprocess.run(
        [sys.executable, "-B", "-m", "reverpi", "prefix-cache-audit", "--input", str(trace_path), "--compare", "--cell", "missing_cell"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert bad_cell.returncode != 0 and "missing_cell" in bad_cell.stderr


def test_campaign_scale_650_requests_compare_projection_policies_without_quota_crash():
    """Regression for [P1]: 650-request campaign replay succeeds while production OnlineProjectionConfig default stays 400."""
    assert OnlineProjectionConfig().max_trace_events == 400
    assert "400" in canonical(OnlineProjectionConfig().model_dump())

    # Build 650 turns: include a single cell with 420 requests (> 400 default limit!) plus 23 other 10-turn cells
    turns: list[dict] = []
    big_payload = "HEAD_650\n" + ("segment_" + "x" * 48 + "\n") * 25 + "TAIL_650"

    # Cell 0: 420 consecutive requests in ONE namespace to prove >400 per-namespace trace quota scaling!
    cell0_msgs = [
        Message("user", "Long cell 0"),
        Message("assistant", "", [{"id": "c0_init", "name": "read", "arguments": {"path": "big.txt"}}], reasoning="init"),
        Message("tool", big_payload, call_id="c0_init"),
    ]
    turns.append({"namespace": "cell_000", "messages": [asdict(m) for m in cell0_msgs], "output_utf8_bytes": 32})
    for step in range(1, 420):
        # Keep conversation compact while exercising 420 sequential requests in cell_000
        step_msgs = [
            *cell0_msgs,
            Message("assistant", "", [{"id": f"c0_{step}", "name": "read", "arguments": {"i": step}}], reasoning="s"),
            Message("tool", f"small_{step}", call_id=f"c0_{step}"),
        ]
        turns.append({"namespace": "cell_000", "messages": [asdict(m) for m in step_msgs], "output_utf8_bytes": 32})

    # Remaining 230 requests across 23 cells (10 turns each, all reusing call_id="c1".."c10") -> 650 total requests
    for c_idx in range(1, 24):
        ns = f"cell_{c_idx:03d}"
        msgs = [Message("user", f"Task for {ns}")]
        for t_idx in range(1, 11):
            obs = big_payload if t_idx == 1 else f"obs_{ns}_{t_idx}"
            msgs = [
                *msgs,
                Message("assistant", "", [{"id": f"c{t_idx}", "name": "read", "arguments": {"t": t_idx}}], reasoning="r"),
                Message("tool", obs, call_id=f"c{t_idx}"),
            ]
            turns.append({"namespace": ns, "messages": [asdict(m) for m in msgs], "output_utf8_bytes": 32})

    assert len(turns) == 650
    report = compare_projection_policies(
        turns,
        ingress_threshold_chars=600,
        min_observation_bytes=1024,
        excerpt_bytes=128,
        full_exposures=2,
        keep_recent_results=1,
    )
    assert report["arms"]["full"]["totals"]["request_count"] == 650
    assert report["arms"]["exposure_mask"]["totals"]["request_count"] == 650
    assert report["arms"]["ingress_freeze"]["totals"]["request_count"] == 650
    assert report["summary"]["namespace_count"] == 24
    # Across all 23 multi-turn progressive cells (cell_001..cell_023), ingress_freeze has 0 invalidations while exposure_mask invalidates on each cell!
    cell_001_ing = [r for r in report["arms"]["ingress_freeze"]["requests"] if r["namespace"] == "cell_001"]
    cell_001_exp = [r for r in report["arms"]["exposure_mask"]["requests"] if r["namespace"] == "cell_001"]
    assert all(r["prefix_preserved"] for r in cell_001_ing)
    assert any(not r["prefix_preserved"] for r in cell_001_exp)
