"""Zero-API-key offline prefix-cache replay and simulated weighted-tau audit.

Prefix caches in inference gateways match only up to the first differing byte
of the causal prompt prefix. Mid-history observation masking rewrites previously
sent prefix bytes and invalidates downstream KV-cache reuse kappa_j.

All weighted-tau values produced here are offline simulations over an explicit
parameter grid (alpha_u, alpha_c, alpha_o). They are strictly separated from
provider-reported ledger tokens and never claim or fabricate currency/USD bills.
"""
from __future__ import annotations

from dataclasses import asdict
import math
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Literal, Sequence

from .config import CompressionConfig, OnlineProjectionConfig
from .errors import LabError
from .ledger import _read_only, read_totals
from .memory import Archive
from .online_projection import ObservationMeta, ProjectionStore
from .protocols import Message, usage_parts, validate_messages
from .util import canonical, digest, safe_id, strict_json_loads, unseal_cache

SCHEMA = "reverpi.prefix_cache_audit.v1"
COMPARISON_SCHEMA = "reverpi.prefix_cache_comparison.v1"
DEFAULT_ALPHA_U: tuple[float, ...] = (1.0,)
DEFAULT_ALPHA_C: tuple[float, ...] = (0.05, 0.1, 0.2)
DEFAULT_ALPHA_O: tuple[float, ...] = (2.0, 4.0)

HEADER_KEYS = ("model", "protocol", "effort", "reasoning_effort", "reasoning", "tools")
MAX_TRACE_BYTES_CEILING = 17_179_869_184


def _validate_weights(values: Sequence[float], name: str, *, positive: bool = False) -> list[float]:
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError(f"{name} must be a nonempty list or tuple of numbers")
    out: list[float] = []
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"{name} values must be finite numbers")
        fv = float(v)
        if positive and fv <= 0:
            raise ValueError(f"{name} values must be positive")
        if not positive and fv < 0:
            raise ValueError(f"{name} values must be nonnegative")
        out.append(fv)
    return out


def _extract_namespace(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    ns = entry.get("namespace")
    cell = entry.get("cell")
    if ns is not None and cell is not None and ns != cell:
        raise ValueError("Conflicting namespace and cell fields on request entry")
    chosen = ns if ns is not None else cell
    if chosen is None:
        return None
    if not isinstance(chosen, str) or not chosen.strip():
        raise ValueError("Request namespace/cell must be a nonempty string")
    return safe_id(chosen)


def filter_entries_by_cell(entries: Sequence[Any], cell: str | None) -> list[Any]:
    """Filter request/turn entries to `cell` when entries carry namespace/cell labels."""
    if not isinstance(entries, (list, tuple)) or not entries:
        raise ValueError("entries must be a nonempty sequence")
    if cell is None:
        return list(entries)
    target = safe_id(cell)
    labelled = [_extract_namespace(e) for e in entries]
    if all(ns is None for ns in labelled):
        return list(entries)
    matched = [entry for entry, ns in zip(entries, labelled) if ns == target]
    if not matched:
        raise ValueError(f"No requests found for cell {target!r}")
    return matched


def _normalize_item(item: Any) -> dict[str, Any]:
    if isinstance(item, Message):
        return asdict(item)
    if not isinstance(item, dict):
        raise ValueError("Request message/item must be a Message or dict")
    allowed_canonical = {"role", "content", "calls", "call_id", "reasoning", "response_items"}
    if "role" in item and set(item) <= allowed_canonical:
        return asdict(Message.from_dict(item))
    return item


def canonical_request_prefix_bytes(request: Any) -> tuple[bytes, int, list[bytes]]:
    """Serialize a request in causal KV-cache order: static header/tools then items."""
    header_bytes = b""
    if isinstance(request, list):
        raw_items = request
    elif isinstance(request, dict):
        header = {k: request[k] for k in HEADER_KEYS if k in request and request[k] is not None}
        if header:
            header_bytes = (canonical(header) + "\n").encode("utf-8")
        if "sent_messages" in request and isinstance(request["sent_messages"], list):
            raw_items = request["sent_messages"]
        elif "messages" in request and isinstance(request["messages"], list):
            raw_items = request["messages"]
        elif "input" in request and isinstance(request["input"], list):
            raw_items = request["input"]
        else:
            raise ValueError("Request dict must contain sent_messages, messages, or input list")
    else:
        raise ValueError("Request must be a message list or request dict")
    if not raw_items:
        raise ValueError("Request message/item sequence must be nonempty")
    item_lines = [(canonical(_normalize_item(x)) + "\n").encode("utf-8") for x in raw_items]
    return header_bytes + b"".join(item_lines), len(header_bytes), item_lines


def first_differing_byte_offset(prior: bytes, current: bytes) -> int:
    """Exact byte index where `prior` and `current` first diverge (len(prior) if preserved)."""
    limit = min(len(prior), len(current))
    if prior[:limit] == current[:limit]:
        return limit
    lo, hi = 0, limit
    while lo < hi:
        mid = (lo + hi) // 2
        if prior[:mid + 1] == current[:mid + 1]:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _first_differing_item_index(prior_items: list[bytes], current_items: list[bytes]) -> int:
    limit = min(len(prior_items), len(current_items))
    for idx in range(limit):
        if prior_items[idx] != current_items[idx]:
            return idx
    return limit


def _extract_output_utf8_bytes(request: Any) -> int:
    if not isinstance(request, dict):
        return 0
    for key in ("output_utf8_bytes", "output_bytes"):
        if key in request and request[key] is not None:
            val = request[key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"{key} must be a nonnegative integer")
            return val
    resp = request.get("response")
    if resp is None:
        return 0
    if isinstance(resp, str):
        return len(resp.encode("utf-8"))
    if isinstance(resp, dict):
        payload = {k: resp[k] for k in ("text", "calls", "reasoning", "response_items", "choices", "output")
                   if k in resp and resp[k] not in (None, "", [])}
        return len(canonical(payload).encode("utf-8")) if payload else 0
    raise ValueError("Unsupported response field in request entry")


def _extract_reported_tokens(request: Any) -> tuple[int, int, int] | None:
    if not isinstance(request, dict):
        return None
    if "input_tokens" in request and "output_tokens" in request:
        inp, out = request["input_tokens"], request["output_tokens"]
        cached = request.get("cached_input_tokens", 0)
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (inp, out, cached)) or cached > inp:
            raise ValueError("Invalid explicit token counts on request entry")
        return inp, out, cached
    usage = request.get("usage")
    if usage is None and isinstance(request.get("response"), dict):
        usage = request["response"].get("usage")
    return usage_parts(usage) if usage is not None else None


def observed_ledger_summary(
    ledger_path: Path | None,
    *,
    cell: str | None = None,
    cells: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Read-only observed ledger summary; never creates files or fabricates USD."""
    if cell is not None and cells is not None:
        raise ValueError("Specify at most one of cell or cells")
    if ledger_path is None:
        return {
            "present": False,
            "attempts": None,
            "known_tokens": None,
            "observed_input_tokens": None,
            "observed_cached_input_tokens": None,
            "observed_output_tokens": None,
            "unknown_attempts": None,
            "unknown_currency_attempts": None,
            "currency_is_fully_known": False,
            "currency_status": "unknown",
            "observed_usd": None,
        }
    path = Path(ledger_path)
    scoped_cells: list[str] | None = None
    if cell is not None:
        safe_id(cell)
        totals = read_totals(path, cell)
        scoped_cells = [cell]
        clause, args = " WHERE cell=?", (cell,)
    elif cells is not None:
        scoped_cells = sorted({safe_id(c) for c in cells})
        if not scoped_cells:
            return {
                "present": True,
                "scoped_cells": [],
                "attempts": 0,
                "known_tokens": 0,
                "observed_input_tokens": None,
                "observed_cached_input_tokens": None,
                "observed_output_tokens": None,
                "unknown_attempts": 0,
                "unknown_currency_attempts": 0,
                "currency_is_fully_known": False,
                "currency_status": "unknown",
                "observed_usd": None,
            }
        placeholders = ",".join("?" * len(scoped_cells))
        clause, args = f" WHERE cell IN ({placeholders})", tuple(scoped_cells)
        with _read_only(path) as db:
            agg = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(actual_tokens),0), COALESCE(SUM(actual_nano),0),"
                "COALESCE(SUM(actual_tokens IS NULL),0), COALESCE(SUM(actual_nano IS NULL),0) "
                "FROM attempts" + clause,
                args,
            ).fetchone()
        totals = {
            "attempts": int(agg[0]),
            "known_tokens": int(agg[1]),
            "known_usd": int(agg[2]) / 1_000_000_000,
            "unknown_attempts": int(agg[3]),
            "unknown_currency_attempts": int(agg[4]),
            "currency_is_fully_known": int(agg[4]) == 0,
        }
    else:
        totals = read_totals(path, None)
        clause, args = "", ()

    obs_in = 0
    obs_cached = 0
    obs_out = 0
    all_usage_parsed = totals["attempts"] > 0 and totals["unknown_attempts"] == 0
    with _read_only(path) as db:
        rows = db.execute("SELECT raw_usage, state FROM attempts" + clause + " ORDER BY id", args).fetchall()
    for row in rows:
        if row["raw_usage"] is None:
            all_usage_parsed = False
            continue
        parts = usage_parts(strict_json_loads(row["raw_usage"]))
        if parts is None:
            all_usage_parsed = False
            continue
        inp, out, cached = parts
        obs_in += inp
        obs_out += out
        obs_cached += cached
    currency_known = bool(totals["attempts"] > 0 and totals["currency_is_fully_known"])
    summary: dict[str, Any] = {
        "present": True,
        "attempts": totals["attempts"],
        "known_tokens": totals["known_tokens"],
        "observed_input_tokens": obs_in if all_usage_parsed else None,
        "observed_cached_input_tokens": obs_cached if all_usage_parsed else None,
        "observed_output_tokens": obs_out if all_usage_parsed else None,
        "unknown_attempts": totals["unknown_attempts"],
        "unknown_currency_attempts": totals["unknown_currency_attempts"],
        "currency_is_fully_known": currency_known,
        "currency_status": "known" if currency_known else "unknown",
        "observed_usd": totals["known_usd"] if currency_known else None,
    }
    if scoped_cells is not None:
        summary["scoped_cells"] = scoped_cells
    return summary


def audit_request_sequence(
    requests: Sequence[Any],
    *,
    alpha_u: Sequence[float] = DEFAULT_ALPHA_U,
    alpha_c: Sequence[float] = DEFAULT_ALPHA_C,
    alpha_o: Sequence[float] = DEFAULT_ALPHA_O,
    unit: Literal["utf8_bytes", "byte_proportional_tokens"] = "utf8_bytes",
    ledger_path: Path | None = None,
    cell: str | None = None,
    ledger_cells: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compute per-request first differing byte offset, reusable prefix kappa_j, and simulated weighted tau.

    Prefix reuse is strictly partitioned per `namespace` (cell/session) so adjacent
    requests from different cells never diff against each other.
    """
    if not isinstance(requests, (list, tuple)) or not requests:
        raise ValueError("requests must be a nonempty sequence")
    if unit not in {"utf8_bytes", "byte_proportional_tokens"}:
        raise ValueError("Unsupported audit unit")
    au_list = _validate_weights(alpha_u, "alpha_u", positive=True)
    ac_list = _validate_weights(alpha_c, "alpha_c", positive=False)
    ao_list = _validate_weights(alpha_o, "alpha_o", positive=False)
    if any(ac > au for au in au_list for ac in ac_list):
        raise ValueError("Cached weight alpha_c cannot exceed uncached weight alpha_u")

    per_ns_state: dict[str | None, tuple[bytes, list[bytes], int, int, int]] = {}
    rows: list[dict[str, Any]] = []

    for idx, req in enumerate(requests):
        ns = _extract_namespace(req)
        prev_bytes, prev_items, prev_header_len, prev_L, ns_turn = per_ns_state.get(ns, (b"", [], 0, 0, 0))
        is_first_in_ns = ns_turn == 0

        curr_bytes, header_len, curr_items = canonical_request_prefix_bytes(req)
        diff_byte = first_differing_byte_offset(prev_bytes, curr_bytes)
        header_changed = (not is_first_in_ns) and diff_byte < max(prev_header_len, header_len)
        diff_msg = 0 if (is_first_in_ns or header_changed) else _first_differing_item_index(prev_items, curr_items)
        reusable_bytes = diff_byte
        prior_bytes_len = len(prev_bytes)
        prefix_preserved = is_first_in_ns or (reusable_bytes == prior_bytes_len)
        invalidated_bytes = 0 if is_first_in_ns else (prior_bytes_len - reusable_bytes)
        out_bytes = _extract_output_utf8_bytes(req)
        reported = _extract_reported_tokens(req)

        if unit == "utf8_bytes":
            L_j = len(curr_bytes)
            kappa_j = reusable_bytes
            o_j = out_bytes
        else:
            if reported is None:
                raise ValueError("byte_proportional_tokens requires integer input_tokens and output_tokens on every request")
            inp_tok, out_tok, _ = reported
            L_j = inp_tok
            o_j = out_tok
            if is_first_in_ns or prior_bytes_len == 0 or reusable_bytes == 0:
                kappa_j = 0
            elif reusable_bytes == prior_bytes_len:
                kappa_j = min(L_j, prev_L)
            else:
                kappa_j = min(L_j, (prev_L * reusable_bytes) // prior_bytes_len)

        row: dict[str, Any] = {
            "index": idx,
            "turn": idx + 1,
            **({"namespace": ns, "namespace_turn": ns_turn + 1} if ns is not None else {}),
            "request_utf8_bytes": len(curr_bytes),
            "prior_request_utf8_bytes": prior_bytes_len,
            "first_differing_byte_offset": diff_byte,
            "first_differing_message_index": diff_msg,
            "reusable_prefix_utf8_bytes": reusable_bytes,
            "invalidated_prior_utf8_bytes": invalidated_bytes,
            "prefix_preserved": prefix_preserved,
            "L_j": L_j,
            "kappa_j": kappa_j,
            "uncached_input": L_j - kappa_j,
            "o_j": o_j,
        }
        rows.append(row)
        per_ns_state[ns] = (curr_bytes, curr_items, header_len, L_j, ns_turn + 1)

    total_L = sum(r["L_j"] for r in rows)
    total_kappa = sum(r["kappa_j"] for r in rows)
    total_uncached = total_L - total_kappa
    total_o = sum(r["o_j"] for r in rows)
    invalidations = sum(1 for r in rows if not r["prefix_preserved"])
    explicit_namespaces = sorted(n for n in per_ns_state if n is not None)

    grid_results: list[dict[str, Any]] = []
    for au in au_list:
        for ac in ac_list:
            for ao in ao_list:
                step_taus = [round(au * r["uncached_input"] + ac * r["kappa_j"] + ao * r["o_j"], 6) for r in rows]
                uncached_comp = round(au * total_uncached, 6)
                cached_comp = round(ac * total_kappa, 6)
                output_comp = round(ao * total_o, 6)
                grid_results.append({
                    "alpha_u": au,
                    "alpha_c": ac,
                    "alpha_o": ao,
                    "simulated_weighted_tau": round(sum(step_taus), 6),
                    "uncached_component": uncached_comp,
                    "cached_component": cached_comp,
                    "output_component": output_comp,
                    "per_request_tau": step_taus,
                })

    effective_ledger_cells = (ledger_cells if (cell is None and ledger_cells is not None)
                              else (explicit_namespaces if (cell is None and explicit_namespaces) else None))
    totals_dict: dict[str, Any] = {
        "request_count": len(rows),
        "total_L": total_L,
        "total_kappa": total_kappa,
        "total_uncached_input": total_uncached,
        "total_o": total_o,
        "theoretical_cache_hit_ratio": round(total_kappa / total_L, 6) if total_L > 0 else 0.0,
        "prefix_invalidation_events": invalidations,
    }
    if explicit_namespaces:
        totals_dict["namespaces"] = explicit_namespaces
        totals_dict["namespace_count"] = len(explicit_namespaces)

    return {
        "schema": SCHEMA,
        "simulated_only": True,
        "billing_claim": False,
        "provider_tokenizer_used": False,
        "network_called": False,
        "unit": unit,
        "formula": "sum_{j=1..N} [alpha_u*(L_j - kappa_j) + alpha_c*kappa_j + alpha_o*o_j]",
        "parameter_grid": {
            "alpha_u": au_list,
            "alpha_c": ac_list,
            "alpha_o": ao_list,
        },
        "requests": rows,
        "totals": totals_dict,
        "simulated_weighted_tau": grid_results,
        "observed_ledger": observed_ledger_summary(
            ledger_path,
            cell=cell,
            cells=effective_ledger_cells if cell is None else None,
        ),
    }


def derive_observation_meta(
    messages: list[Message],
    explicit_meta: Sequence[ObservationMeta | dict[str, Any]] | None = None,
    *,
    error_call_ids: set[str] | None = None,
) -> list[ObservationMeta]:
    """Validate supplied ObservationMeta or derive exact tool metadata from canonical messages."""
    validate_messages(messages)
    if explicit_meta is not None:
        return [m if isinstance(m, ObservationMeta) else ObservationMeta.model_validate(m) for m in explicit_meta]
    call_names = {c["id"]: c["name"] for m in messages for c in m.calls}
    errors = error_call_ids or set()
    return [
        ObservationMeta(
            call_id=m.call_id,
            tool_name=call_names[m.call_id],
            content_sha=digest(m.content),
            is_error=m.call_id in errors,
        )
        for m in messages
        if m.role == "tool" and m.call_id is not None
    ]


def _validate_recorded_epoch(turn: dict[str, Any], ns: str, last_recorded_epoch: dict[str, int]) -> int | None:
    rec_epoch = turn.get("window_epoch")
    if rec_epoch is None:
        return None
    if isinstance(rec_epoch, bool) or not isinstance(rec_epoch, int) or rec_epoch < 0:
        raise ValueError("window_epoch on request entry must be a nonnegative integer")
    if ns in last_recorded_epoch and rec_epoch < last_recorded_epoch[ns]:
        raise ValueError(f"Recorded window_epoch decreased within namespace {ns!r}")
    return rec_epoch


def replay_policy_sequence(
    turns: Sequence[dict[str, Any]],
    *,
    policy: Literal["full", "apply", "ingress_freeze"],
    config: OnlineProjectionConfig | None = None,
    archive_bytes: int = 268_435_456,
) -> list[dict[str, Any]]:
    """Replay canonical source turns offline under `full`, `apply`, or `ingress_freeze`."""
    if policy not in {"full", "apply", "ingress_freeze"}:
        raise ValueError("Unsupported replay policy")
    if not isinstance(turns, (list, tuple)) or not turns:
        raise ValueError("turns must be a nonempty sequence")

    PASSTHROUGH_KEYS = (*HEADER_KEYS, "output_bytes", "output_utf8_bytes", "response", "usage",
                        "input_tokens", "output_tokens", "cached_input_tokens")

    if policy == "full":
        replayed: list[dict[str, Any]] = []
        last_recorded_epoch: dict[str, int] = {}
        for idx, turn in enumerate(turns):
            explicit_ns = _extract_namespace(turn)
            ns = explicit_ns or "audit_cell"
            rec_epoch = _validate_recorded_epoch(turn, ns, last_recorded_epoch)
            if rec_epoch is not None:
                last_recorded_epoch[ns] = rec_epoch
            raw_msgs = turn.get("source_messages", turn.get("messages"))
            if not isinstance(raw_msgs, list) or not raw_msgs:
                raise ValueError(f"Turn {idx} lacks messages")
            msgs = [m if isinstance(m, Message) else Message.from_dict(m) for m in raw_msgs]
            validate_messages(msgs)
            entry: dict[str, Any] = {"messages": [asdict(m) for m in msgs]}
            if explicit_ns is not None:
                entry["namespace"] = explicit_ns
            for k in PASSTHROUGH_KEYS:
                if k in turn and turn[k] is not None:
                    entry[k] = turn[k]
            replayed.append(entry)
        return replayed

    base = config if config is not None else OnlineProjectionConfig(mode=policy)
    needed_events = max(base.max_trace_events, len(turns) + 16)
    needed_trace_bytes = min(
        MAX_TRACE_BYTES_CEILING,
        max(base.max_trace_bytes, 1_073_741_824, len(turns) * 2_097_152),
    )
    effective_cfg = base.model_copy(update={
        "mode": policy,
        "max_trace_events": needed_events,
        "max_trace_bytes": needed_trace_bytes,
    })
    needed_archive_bytes = max(archive_bytes, len(turns) * 1_048_576)

    with tempfile.TemporaryDirectory(prefix="reverpi-cache-audit-") as tmp:
        tmp_root = Path(tmp).resolve()
        store = ProjectionStore(tmp_root / "projection.sqlite", effective_cfg)
        archive = Archive(
            tmp_root / "archive.sqlite",
            CompressionConfig(archive_bytes=needed_archive_bytes, recovery_calls=20),
        )
        replayed = []
        last_recorded_epoch = {}
        per_ns_turn_seq: dict[str, int] = {}
        for idx, turn in enumerate(turns):
            explicit_ns = _extract_namespace(turn)
            ns = explicit_ns or "audit_cell"
            rec_epoch = _validate_recorded_epoch(turn, ns, last_recorded_epoch)
            if turn.get("compact_before"):
                store.advance_window(ns, compact_op=f"compact_{idx:06d}")
            if rec_epoch is not None:
                while store.window_epoch(ns) < rec_epoch:
                    next_ep = store.window_epoch(ns) + 1
                    store.advance_window(ns, compact_op=f"rec_epoch_{idx:06d}_{next_ep}")
                last_recorded_epoch[ns] = store.window_epoch(ns)
            raw_msgs = turn.get("source_messages", turn.get("messages"))
            if not isinstance(raw_msgs, list) or not raw_msgs:
                raise ValueError(f"Turn {idx} lacks messages")
            msgs = [m if isinstance(m, Message) else Message.from_dict(m) for m in raw_msgs]
            raw_meta = turn.get("observation_meta")
            if raw_meta is None and isinstance(turn.get("observations"), list):
                raw_meta = [{k: d[k] for k in ("call_id", "tool_name", "content_sha", "is_error")} for d in turn["observations"]]
            meta = derive_observation_meta(msgs, raw_meta)
            ns_seq = per_ns_turn_seq.get(ns, 0)
            per_ns_turn_seq[ns] = ns_seq + 1
            op = f"turn_{idx:06d}_{ns_seq:06d}"
            payload_sha = digest({"op": op, "ns": ns, "messages": [asdict(m) for m in msgs], "meta": [m.model_dump() for m in meta]})
            prepared = store.prepare(ns, op, payload_sha, msgs, meta, archive)
            store.complete(ns, op)
            entry = {"messages": prepared["sent_messages"]}
            if explicit_ns is not None:
                entry["namespace"] = explicit_ns
            for k in PASSTHROUGH_KEYS:
                if k in turn and turn[k] is not None:
                    entry[k] = turn[k]
            replayed.append(entry)
        return replayed


def compare_projection_policies(
    turns: Sequence[dict[str, Any]],
    *,
    ingress_threshold_chars: int = 10240,
    min_observation_bytes: int = 10240,
    excerpt_bytes: int = 1024,
    full_exposures: int = 2,
    keep_recent_results: int = 1,
    recovery_interface: Literal["legacy", "split_v1"] = "split_v1",
    alpha_u: Sequence[float] = DEFAULT_ALPHA_U,
    alpha_c: Sequence[float] = DEFAULT_ALPHA_C,
    alpha_o: Sequence[float] = DEFAULT_ALPHA_O,
    unit: Literal["utf8_bytes", "byte_proportional_tokens"] = "utf8_bytes",
    extra_turns_by_policy: dict[str, Sequence[dict[str, Any]]] | None = None,
    ledger_path: Path | None = None,
    cell: str | None = None,
    ledger_cells: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compare `full`, exposure-based `apply`, and `ingress_freeze` offline without API credentials."""
    max_extra = max((len(v) for v in (extra_turns_by_policy or {}).values()), default=0)
    needed_events = max(400, len(turns) + max_extra + 16)
    needed_trace_bytes = min(
        MAX_TRACE_BYTES_CEILING,
        max(67_108_864, 1_073_741_824, (len(turns) + max_extra) * 2_097_152),
    )
    base_cfg = OnlineProjectionConfig(
        mode="observe",
        recovery_interface=recovery_interface,
        min_observation_bytes=min_observation_bytes,
        ingress_threshold_chars=ingress_threshold_chars,
        excerpt_bytes=excerpt_bytes,
        full_exposures=full_exposures,
        keep_recent_results=keep_recent_results,
        max_trace_events=needed_events,
        max_trace_bytes=needed_trace_bytes,
    )
    policy_map: tuple[tuple[str, Literal["full", "apply", "ingress_freeze"]], ...] = (
        ("full", "full"),
        ("exposure_mask", "apply"),
        ("ingress_freeze", "ingress_freeze"),
    )
    arms: dict[str, dict[str, Any]] = {}
    for arm_name, mode_name in policy_map:
        arm_turns = list(turns)
        if extra_turns_by_policy and arm_name in extra_turns_by_policy:
            arm_turns.extend(extra_turns_by_policy[arm_name])
        replayed = replay_policy_sequence(arm_turns, policy=mode_name, config=base_cfg)
        arms[arm_name] = audit_request_sequence(
            replayed,
            alpha_u=alpha_u,
            alpha_c=alpha_c,
            alpha_o=alpha_o,
            unit=unit,
        )

    grid_comparison: list[dict[str, Any]] = []
    for idx, row_full in enumerate(arms["full"]["simulated_weighted_tau"]):
        row_exp = arms["exposure_mask"]["simulated_weighted_tau"][idx]
        row_ing = arms["ingress_freeze"]["simulated_weighted_tau"][idx]
        tau_full = row_full["simulated_weighted_tau"]
        tau_exp = row_exp["simulated_weighted_tau"]
        tau_ing = row_ing["simulated_weighted_tau"]
        grid_comparison.append({
            "alpha_u": row_full["alpha_u"],
            "alpha_c": row_full["alpha_c"],
            "alpha_o": row_full["alpha_o"],
            "tau_full": tau_full,
            "tau_exposure_mask": tau_exp,
            "tau_ingress_freeze": tau_ing,
            "delta_exposure_mask_vs_full": round(tau_exp - tau_full, 6),
            "delta_ingress_freeze_vs_full": round(tau_ing - tau_full, 6),
            "delta_ingress_freeze_vs_exposure_mask": round(tau_ing - tau_exp, 6),
            "exposure_mask_inverts_vs_full": tau_exp > tau_full,
        })

    explicit_namespaces = sorted({ns for ns in (_extract_namespace(t) for t in turns) if ns is not None})
    effective_ledger_cells = (ledger_cells if (cell is None and ledger_cells is not None)
                              else (explicit_namespaces if (cell is None and explicit_namespaces) else None))
    report: dict[str, Any] = {
        "schema": COMPARISON_SCHEMA,
        "simulated_only": True,
        "billing_claim": False,
        "provider_tokenizer_used": False,
        "network_called": False,
        "unit": unit,
        "policy_parameters": {
            "ingress_threshold_chars": ingress_threshold_chars,
            "min_observation_bytes": min_observation_bytes,
            "excerpt_bytes": excerpt_bytes,
            "full_exposures": full_exposures,
            "keep_recent_results": keep_recent_results,
            "recovery_interface": recovery_interface,
        },
        "arms": arms,
        "summary": {
            "prefix_invalidation_events": {k: v["totals"]["prefix_invalidation_events"] for k, v in arms.items()},
            "total_L": {k: v["totals"]["total_L"] for k, v in arms.items()},
            "total_kappa": {k: v["totals"]["total_kappa"] for k, v in arms.items()},
            "total_uncached_input": {k: v["totals"]["total_uncached_input"] for k, v in arms.items()},
            "grid_comparison": grid_comparison,
            **({"namespaces": explicit_namespaces, "namespace_count": len(explicit_namespaces)} if explicit_namespaces else {}),
        },
    }
    if ledger_path is not None:
        report["observed_ledger"] = observed_ledger_summary(
            ledger_path,
            cell=cell,
            cells=effective_ledger_cells if cell is None else None,
        )
    return report


def synthetic_multi_turn_trajectory(*, oversized_chars: int = 24000, small_chars: int = 400) -> list[dict[str, Any]]:
    """Deterministic zero-credential multi-turn tool trajectory for offline screening."""
    if oversized_chars <= 2048 or small_chars < 16:
        raise ValueError("Invalid synthetic trajectory sizes")
    big_1 = "HEADER_A\n" + ("line_a=" + "x" * 72 + "\n") * (oversized_chars // 80 + 2) + "FOOTER_A\n"
    big_2 = "HEADER_B\n" + ("line_b=" + "y" * 72 + "\n") * (oversized_chars // 80 + 2) + "FOOTER_B\n"
    small_3 = "small_check=" + "z" * small_chars + "\n"
    rec_4 = '{"handle":"' + digest(big_1) + '","start":0,"end":64,"total_chars":' + str(len(big_1)) + ',"text":"HEADER_A"}'
    tools = [
        {"name": "read", "description": "Read file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}},
        {"name": "recover_evidence", "description": "Recover span", "parameters": {"type": "object", "properties": {"handle": {"type": "string"}}}},
        {"name": "search_evidence", "description": "Search archive", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}},
    ]

    m0 = [Message("system", "Inspect workspace notes accurately."), Message("user", "Audit module A and module B.")]
    m1 = [*m0,
          Message("assistant", "", [{"id": "c1", "name": "read", "arguments": {"path": "module_a.py"}}], reasoning="read A"),
          Message("tool", big_1, call_id="c1")]
    m2 = [*m1,
          Message("assistant", "", [{"id": "c2", "name": "read", "arguments": {"path": "module_b.py"}}], reasoning="read B"),
          Message("tool", big_2, call_id="c2")]
    m3 = [*m2,
          Message("assistant", "", [{"id": "c3", "name": "read", "arguments": {"path": "status.txt"}}], reasoning="read status"),
          Message("tool", small_3, call_id="c3")]
    m4 = [*m3,
          Message("assistant", "", [{"id": "c4", "name": "recover_evidence", "arguments": {"handle": digest(big_1), "start": 0, "chars": 64}}], reasoning="verify A header"),
          Message("tool", rec_4, call_id="c4")]

    return [
        {"messages": [asdict(x) for x in seq], "tools": tools, "output_utf8_bytes": 160}
        for seq in (m0, m1, m2, m3, m4)
    ]


def load_requests_file(path: Path) -> list[Any]:
    raw = Path(path).read_text(encoding="utf-8").strip()
    if not raw:
        raise ValueError("Input trace file is empty")
    if raw.startswith("[") or raw.startswith("{"):
        try:
            parsed = strict_json_loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict) and isinstance(parsed.get("requests"), list):
            return parsed["requests"]
        if isinstance(parsed, dict) and isinstance(parsed.get("turns"), list):
            return parsed["turns"]
    return [strict_json_loads(line) for line in raw.splitlines() if line.strip()]


def _read_projection_records(db_path: Path, *, cell: str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path)
    if not path.is_file():
        raise LabError("projection_missing", "No projection.sqlite exists at this path; nothing was created")
    if cell is not None:
        safe_id(cell)
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        clause = "WHERE state='complete'" + (" AND namespace=?" if cell is not None else "")
        args = (cell,) if cell is not None else ()
        rows = db.execute(f"SELECT record FROM projection_events {clause} ORDER BY seq", args).fetchall()
        return [unseal_cache(r["record"]) for r in rows]
    finally:
        db.close()


def audit_gateway_run(
    run_dir: Path,
    *,
    cell: str | None = None,
    compare: bool = False,
    ingress_threshold_chars: int = 10240,
    min_observation_bytes: int = 10240,
    excerpt_bytes: int = 1024,
    full_exposures: int = 2,
    keep_recent_results: int = 1,
    alpha_u: Sequence[float] = DEFAULT_ALPHA_U,
    alpha_c: Sequence[float] = DEFAULT_ALPHA_C,
    alpha_o: Sequence[float] = DEFAULT_ALPHA_O,
    unit: Literal["utf8_bytes", "byte_proportional_tokens"] = "utf8_bytes",
) -> dict[str, Any]:
    """Read-only offline prefix-cache audit of an existing gateway run directory."""
    run_dir = Path(run_dir)
    proj_path = run_dir / "projection.sqlite"
    ledger_path = (run_dir / "ledger.sqlite") if (run_dir / "ledger.sqlite").is_file() else None
    records = _read_projection_records(proj_path, cell=cell)
    if not records:
        raise ValueError("No completed projection events found in projection.sqlite")
    audited_cells = sorted({r["namespace"] for r in records if isinstance(r.get("namespace"), str)})
    if compare:
        report = compare_projection_policies(
            records,
            ingress_threshold_chars=ingress_threshold_chars,
            min_observation_bytes=min_observation_bytes,
            excerpt_bytes=excerpt_bytes,
            full_exposures=full_exposures,
            keep_recent_results=keep_recent_results,
            alpha_u=alpha_u,
            alpha_c=alpha_c,
            alpha_o=alpha_o,
            unit=unit,
            ledger_path=ledger_path,
            cell=cell,
            ledger_cells=None if cell is not None else audited_cells,
        )
        if ledger_path is None:
            report["observed_ledger"] = observed_ledger_summary(None)
        elif cell is None:
            report["all_sessions_observed_ledger"] = observed_ledger_summary(ledger_path)
        return report
    report = audit_request_sequence(
        records,
        alpha_u=alpha_u,
        alpha_c=alpha_c,
        alpha_o=alpha_o,
        unit=unit,
        ledger_path=ledger_path,
        cell=cell,
        ledger_cells=None if cell is not None else audited_cells,
    )
    if ledger_path is not None and cell is None:
        report["all_sessions_observed_ledger"] = observed_ledger_summary(ledger_path)
    return report
