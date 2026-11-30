"""Plan, write and verify an expert precision pack (hot bank, cold bank, per-layer expert map)."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "helpers"))

import pack_plan  # noqa: E402
import pack_verify  # noqa: E402
from gguf_header import read_header  # noqa: E402

STAGE = "native CC execution"
HOT_TYPES = ("iq4_xs", "q4_k", "q5_k", "q6_k", "q8_0", "mxfp4", "nvfp4")


def paths_of(value):
    if isinstance(value, list):
        return [Path(v) for v in value]
    return pack_verify.shard_paths(value)


def headers_of(first):
    return [read_header(p) for p in pack_verify.shard_paths(first)]


def zero_slots(inputs, meta, arch):
    """All-zero slabs at the end of each bank: one more than the experts a token selects, unless given."""
    if inputs.get("zero_slots") is not None:
        return int(inputs["zero_slots"])
    return int(meta.get(f"{arch}.expert_used_count", 0)) + 1


def make_plan(inputs):
    hot_type = inputs.get("hot_type", "iq4_xs")
    if hot_type not in HOT_TYPES:
        raise ValueError(f"hot_type must be one of {HOT_TYPES}")
    headers = headers_of(inputs["source"])
    meta = headers[0]["metadata"]
    arch = meta.get("general.architecture")
    n_layer = meta.get(f"{arch}.block_count")
    n_expert = meta.get(f"{arch}.expert_count")
    profile = pack_plan.load_profile(inputs["profile"], n_layer, n_expert)
    weights = {int(k): float(v) for k, v in (inputs.get("layer_weights") or {}).items()}
    plan, info = pack_plan.plan_from_headers(
        headers, profile, hot_type, int(inputs["budget_extra_bytes"]),
        max_hot_per_layer=inputs.get("max_hot_per_layer"), layer_weights=weights,
        min_hot_per_layer=int(inputs.get("min_hot_per_layer", 1)), zero_slots=zero_slots(inputs, meta, arch))
    return plan, info, hot_type


def do_plan(inputs):
    plan, info, hot_type = make_plan(inputs)
    skipped = sorted(layer for layer, row in info.items() if not row[3])
    checks = [{"name": "plan_within_budget", "status": "pass" if plan["extra_bytes"] <= plan["budget_extra_bytes"] else "fail",
               "detail": f"{plan['extra_bytes']} of {plan['budget_extra_bytes']} extra bytes", "stage": STAGE},
              {"name": "layers_eligible", "status": "info" if skipped else "pass",
               "detail": f"layers whose rows do not fit {hot_type}: {skipped}" if skipped else "all layers fit", "stage": STAGE}]
    plan = dict(plan, hot_type=hot_type)
    return {"done": all(c["status"] != "fail" for c in checks), "checks": checks, "plan": plan, "artifact": None}


def do_pack(inputs):
    import pack_writer  # needs numpy and gguf-py

    out_dir = Path(inputs["out_dir"])
    source = pack_writer.Source(inputs["source"])
    enabled = inputs.get("enabled", True)
    plan, _, hot_type = make_plan(inputs) if enabled else ({"hot": {}}, None, inputs.get("hot_type", "iq4_xs"))
    if not enabled or not plan["hot"]:
        files = pack_writer.stock_copy(source, out_dir)
        receipt = pack_verify.verify_pack(inputs["source"], files[0], expect_disabled=True)
        reason = "disabled" if not enabled else "the budget funds no hot expert"
        return {"done": receipt["done"], "checks": receipt["checks"], "plan": {"hot": {}, "reason": reason},
                "artifact": {"files": files, "format": "stock"}}
    donor = pack_writer.Source(inputs["hot_donor"]) if inputs.get("hot_donor") else None
    quantized, command = None, None
    if donor is None:
        if not inputs.get("hot_source") or not inputs.get("llama_quantize"):
            raise ValueError("give hot_donor, or hot_source with llama_quantize")
        quantized, command = pack_writer.quantize_hot(source, plan, hot_type, inputs["hot_source"],
                                                      inputs["llama_quantize"], out_dir / "work")
    files = pack_writer.write_pack(source, out_dir, plan, hot_type, hot_donor=donor, hot_quantized=quantized,
                                   max_shard_bytes=int(inputs.get("max_shard_bytes", 0)),
                                   zero_slots=plan["zero_slots"])
    receipt = pack_verify.verify_pack(inputs["source"], files[0], int(inputs["budget_extra_bytes"]),
                                      donor_first=inputs.get("hot_donor"))
    for check in receipt["checks"]:
        check["stage"] = STAGE
    return {"done": receipt["done"], "checks": receipt["checks"], "plan": dict(plan, hot_type=hot_type, quantizer_command=command),
            "artifact": {"files": files, "format": "expert_precision/1", "stats": receipt["stats"]}}


def do_verify(inputs):
    receipt = pack_verify.verify_pack(inputs["source"], inputs["pack"], inputs.get("budget_extra_bytes"),
                                      bool(inputs.get("expect_disabled", False)), inputs.get("hot_donor"))
    for check in receipt["checks"]:
        check["stage"] = STAGE
    return {"done": receipt["done"], "checks": receipt["checks"], "plan": None, "artifact": receipt["stats"]}


CAPABILITIES = {"plan": do_plan, "pack": do_pack, "verify": do_verify}


def main():
    packet = json.load(sys.stdin)
    handler = CAPABILITIES.get(packet.get("capability"))
    if handler is None:
        print(json.dumps({"outcome": "error", "error": {"code": "INVALID_INPUT", "message": "Expected plan, pack or verify"}}))
        return
    try:
        print(json.dumps({"outcome": "ok", "outputs": handler(packet["inputs"])}))
    except (KeyError, OSError, ValueError, TypeError) as exc:
        print(json.dumps({"outcome": "ok", "outputs": {"done": False, "plan": None, "artifact": None, "checks": [
            {"name": "input", "status": "fail", "detail": str(exc), "stage": STAGE}]}}))


if __name__ == "__main__":
    main()
