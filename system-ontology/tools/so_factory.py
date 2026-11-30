#!/usr/bin/env python3
"""闭环演示：目标规格 + 给定 + 知识 → 检查 → 匹配 → 求解 → 模拟 → 证据 → 报告。

用法：
  python so_factory.py run <target spec id> --environment <env id> --out runs/<名字> [--previous runs/<上一次>]

求解和检查全部是确定性的。"执行"这一步是模拟：按规格里的缓存预算回放一段合成的路由记录，
算出命中率和由读盘、内存带宽决定的解码速度上限。模拟结果的可信度是 simulated，不是实测。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import heapq
import itertools
import json
import pathlib
import random
import sys

import yaml

import so_check as sc

RANK = sc.STATUS_RANK
TITLE = sc.STATUS_TITLE


# ---------------------------------------------------------------- 取值

def lookup(hw_doc: dict, env_doc: dict | None, subject: str, prop: str):
    """在硬件描述和环境描述里找某对象某属性，返回可信度最高的一条 (value, unit, status, source)。"""
    found = []
    for item in hw_doc["memory_pools"] + hw_doc["access_paths"] + hw_doc["compute_units"]:
        cell = (item.get("properties") or {}).get(prop) if item["id"] == subject else None
        if isinstance(cell, dict):
            found.append((cell["value"], cell.get("unit"), cell.get("status", "assumed"), cell.get("source", "")))
    for doc in (hw_doc, env_doc or {}):
        for st in doc.get("statements", []):
            if st["subject"] == subject and st["property"] == prop:
                found.append((st["value"], st.get("unit"), st["status"], st.get("source", "")))
    if not found:
        return None
    return max(found, key=lambda f: RANK.index(f[2]) if f[2] in RANK else -1)


def model_statement(model: dict, prop: str):
    for st in model.get("statements", []):
        if st["property"] == prop and "conditions" not in st:
            v = st["value"]
            if isinstance(v, str):          # YAML 把 42e9 这类写法读成字符串
                try:
                    return float(v)
                except ValueError:
                    return v
            return v
    return None


def rate_bytes(value, unit) -> float:
    return float(value) * {"GB/s": 1e9, "MB/s": 1e6, "GiB/s": 2**30, "MiB/s": 2**20}[unit]


# ---------------------------------------------------------------- 把未定的要求展开成情形

def expand_scenarios(ws: sc.Workspace, target: dict, env_id: str | None, hw_id: str | None = None):
    """目标规格里尚未选定的要求，每种可行取值各成一个情形。返回 (情形列表, 被排除的取值及原因, 做出的假定)。"""
    base = copy.deepcopy(target)
    assumptions, excluded = [], []
    if hw_id and hw_id != base["given"]["hardware"]:
        assumptions.append(f"硬件：目标规格写的是 {base['given']['hardware']}，本次改用 {hw_id}")
        base["given"]["hardware"] = hw_id
    if env_id:
        if sc.is_unset(base["given"]["environment"]):
            assumptions.append(f"环境：目标规格没有给出，本次使用 {env_id}")
        base["given"]["environment"] = env_id
    hw_doc = ws.objects[base["given"]["hardware"]]
    env_doc = ws.objects.get(base["given"]["environment"]) if not sc.is_unset(base["given"]["environment"]) else None
    hw = sc.Hardware(hw_doc, {a["pool"]: sc.to_bytes(a) for a in (env_doc or {}).get("allocatable", [])})

    axes = []          # 每个轴是 [(标签, 修改函数)]
    for req in base["contract"]["requirements"]:
        cands = req.get("candidates") or []
        if len(cands) < 2:
            continue
        options = []
        for c in cands:
            label = f"{c['value']} {c.get('unit', '')}".strip()
            pool = c.get("pool")
            size = sc.to_bytes({"value": c["value"], "unit": c.get("unit")})
            if pool not in hw.pools:
                excluded.append(f"{req['id']} = {label}：引用的“{pool}”在 {hw_doc['id']} 上不存在")
            elif size is not None and size > (hw.capacity(pool) or float("inf")):
                excluded.append(f"{req['id']} = {label}：超过 {pool} 的可用容量 {sc.fmt_bytes(hw.capacity(pool))}")
            else:
                def apply(spec, rid=req["id"], cand=c):
                    r = next(x for x in spec["contract"]["requirements"] if x["id"] == rid)
                    r.pop("candidates")
                    r.update({"value": cand["value"], "unit": cand.get("unit"), "pool": cand["pool"],
                              "unit_basis": "decimal", "status": "assumed"})
                title = {"memory_budget": "内存预算"}.get(req.get("quantity"), req["id"])
                options.append((f"{title} {label}", apply))
        if options:
            axes.append(options)
        else:
            req.pop("candidates")
            req["value"] = "UNSET"
            assumptions.append(f"{req['id']}：候选值在这台硬件上都不可行，本次按没有这条预算、以可分配容量为上限来求解")
    if sc.contract_floor(base) is None:
        def floor(level):
            def apply(spec):
                spec["contract"]["equivalence_floor"] = {"value": level, "status": "assumed"}
            return apply
        axes.append([("只用不改变输出的做法", floor("bit_exact")), ("允许近似", floor("approximate"))])
        assumptions.append("允许的等价级别：目标规格没有给出，分“只用不改变输出的做法”和“允许近似”两种情形")
    scenarios = []
    for combo in itertools.product(*axes) if axes else [()]:
        spec = copy.deepcopy(base)
        for _, fn in combo:
            fn(spec)
        scenarios.append((" / ".join(lbl for lbl, _ in combo) or "按目标规格", spec))
    for req in target["contract"]["requirements"]:
        if len(req.get("candidates") or []) >= 2 and "candidates" in next(
                x for x in base["contract"]["requirements"] if x["id"] == req["id"]):
            assumptions.append(f"{req['id']}：目标规格有多个候选值，每个可行的候选值各算一个情形；单位按十进制")
    return scenarios, excluded, assumptions


# ---------------------------------------------------------------- 求解

def substitute(node, names: dict):
    if isinstance(node, str):
        for k, v in names.items():
            if v is not None:
                node = node.replace(f"${k}", v)
        return node
    if isinstance(node, list):
        return [substitute(x, names) for x in node]
    if isinstance(node, dict):
        return {k: substitute(v, names) for k, v in node.items()}
    return node


def unresolved(node) -> set:
    out = set()
    for _, n in sc.walk(node):
        if isinstance(n, str) and "$" in n:
            out |= {w for w in n.replace("/", " ").split() if w.startswith("$")}
    return out


def baseline(spec: dict, model: dict, hw: sc.Hardware) -> list[str]:
    """不采用任何优化假设时的规格：所有操作交给首选计算单元，所有权重固定驻留在它直接使用的内存池。"""
    notes = []
    unit = next((u for u, d in hw.units.items() if d["kind"] == "gpu"), next(iter(hw.units)))
    pool = sorted(hw.direct_pools(unit))[0]
    wanted = set()
    iface = spec.get("interface") if isinstance(spec.get("interface"), dict) else {}
    for part in iface.values():
        if isinstance(part, dict) and "modality" in part:
            wanted.add(part["modality"])
    ops = []
    for op in model["operations"]:
        serves = op.get("serves_modality")
        if serves and wanted and not (set(serves) & wanted):
            notes.append(f"操作 {op['id']} 只服务于 {'、'.join(serves)}，本任务的模态是 {'、'.join(sorted(wanted))}，不加载")
            continue
        if op["kind"] == "draft":
            continue
        ops.append(op)
    data = {d["id"]: d for d in model["data"]}
    weights = [d for op in ops for d in op.get("reads", []) if data.get(d, {}).get("kind") == "weight"]
    states = [d for op in ops for d in op.get("writes", []) if data.get(d, {}).get("kind") == "model_state"]
    spec["execution"] = {"stages": [{"id": "load"}, {"id": "prefill"}, {"id": "decode"}], "overlaps": []}
    spec["state"] = {"states": [{"id": s, "of": s} for s in dict.fromkeys(states)], "invariants": []}
    spec["composition"] = {"components": [{"id": "loader", "implements": ["load"]},
                                        {"id": "executor", "implements": ["prefill", "decode"], "observation_points": []}]}
    spec["policy"] = {"policies": []}
    spec["binding"] = {
        "implementations": [{"id": f"{op['id']}.{unit}", "of": op["id"], "runs_on": unit,
                             "reads_from": sorted(hw.readable_pools(unit))} for op in ops],
        "residency": [{"data": w, "pool": pool, "portion": "all", "allocation": "pinned"} for w in dict.fromkeys(weights)],
        "assignment": [{"operation": op["id"], "otherwise": True, "use": f"{op['id']}.{unit}"} for op in ops],
        "precision": [],
    }
    if not isinstance(spec.get("delivery"), dict):
        spec["delivery"] = {}
    spec["delivery"].setdefault("image_digest", "UNSET")
    return notes


def pick_variant(ws, hyp, model, hw, budgets):
    for v in hyp.get("variants", []):
        ok = True
        for cond in v.get("applies_when", []):
            outcome, _ = sc.PREDICATES[cond["predicate"]](model, hw, budgets, cond.get("args", {}),
                                                         {"_profiles": ws.of_kind("workload_profile")})
            ok = ok and outcome == cond["expect"]
        if ok:
            return v
    return None


def apply_variant(spec: dict, hyp: dict, variant: dict, ctx: dict, hw: sc.Hardware) -> str | None:
    """把一种做法的模板代入具体名字后并进规格。返回 None 表示成功，否则返回不能套用的原因。"""
    b = spec["binding"]
    target = (ctx.get("target") or {}).get("id")
    fast = ctx.get("fast_pool")
    slow = (ctx.get("slow_pool") or [None])[0]
    names = {
        "data": (ctx.get("data") or [{}])[0].get("id"),
        "operation": target, "fast_pool": fast, "slow_pool": slow,
        "path_slow_to_fast": next((p["id"] for p in hw.paths.values()
                                   if p.get("origin") == slow and p.get("destination") == fast), None),
        "impl_fast": next((i["id"] for i in b["implementations"]
                           if i["of"] == target and fast in hw.direct_pools(i["runs_on"])), None),
        "impl_slow": None,
    }
    if slow is not None and target is not None:
        unit = next((u for u in hw.units if slow in hw.direct_pools(u) and fast not in hw.direct_pools(u)), None)
        if unit is not None:
            impl_id = f"{target}.{unit}"
            if not any(i["id"] == impl_id for i in b["implementations"]):
                b["implementations"].append({"id": impl_id, "of": target, "runs_on": unit,
                                             "reads_from": sorted(hw.readable_pools(unit))})
            names["impl_slow"] = impl_id
    t = substitute(copy.deepcopy(variant["template"]), names)
    missing = unresolved(t)
    if missing:
        return f"模板里的 {'、'.join(sorted(missing))} 在这组给定下没有对应的对象"
    tb = t.get("binding", {})
    if "residency" in tb:
        b["residency"] = [r for r in b["residency"] if r["data"] != names["data"]] + tb["residency"]
    if "assignment" in tb:
        b["assignment"] = [a for a in b["assignment"] if a["operation"] != target] + tb["assignment"]
    b["precision"] += tb.get("precision", [])
    spec["policy"]["policies"] += t.get("policy", {}).get("policies", [])
    spec["state"]["states"] += t.get("state", {}).get("states", [])
    spec["execution"]["overlaps"] += t.get("execution", {}).get("overlaps", [])
    for key, items in t.get("delivery", {}).items():
        spec["delivery"].setdefault(key, [])
        spec["delivery"][key] += items
    have = {i["id"] for i in spec["state"]["invariants"]}
    spec["state"]["invariants"] += [i for i in hyp["needs"].get("invariants", []) if i["id"] not in have]
    executor = spec["composition"]["components"][1]
    executor["observation_points"] = sorted(set(executor["observation_points"]) | set(hyp["needs"].get("observation_points", [])))
    spec["mechanisms"].append(hyp["id"])
    return None


def solve(ws: sc.Workspace, scenario: dict, label: str, index: int, run_name: str):
    """对一个情形求解。返回 (已解析规格, 每条假设的处理记录, 备注, 实验请求)。"""
    probe = copy.deepcopy(scenario)
    _, hw, model, budgets = sc.check_spec(ws, probe)
    spec = copy.deepcopy(scenario)
    spec.update({"id": f"{scenario['id'].rsplit('/', 1)[0]}/auto-{run_name}-{index}", "spec_level": "resolved",
                 "target_spec": scenario["id"], "mechanisms": [],
                 "title": f"自动求解：{label}"})
    notes = baseline(spec, model, hw)
    floor = sc.contract_floor(scenario)
    decisions, requests, applied = [], [], []
    for hyp in sorted(ws.of_kind("mechanism"), key=lambda h: h["id"]):
        verdict, rows, _, ctx = sc.match_hypothesis(ws, hyp, model, hw, budgets)
        level = sc.equivalence_level(hyp)
        rec = {"id": hyp["id"], "family": hyp.get("family", ""), "verdict": sc.VERDICT[verdict],
               "level": sc.EQ_TITLE[level], "action": "", "variant": "", "seen_in": ""}
        if verdict in ("not_applicable", "undetermined"):
            failing = next((c["text"] for c, o, _ in rows if o == "fails" and c.get("essential", True)), "")
            rec["action"] = "不采用" + (f"：前提不成立（{failing}）" if failing else "：给定信息不足")
        elif floor is not None and sc.EQ_ORDER.index(level) > sc.EQ_ORDER.index(floor):
            rec["action"] = f"不采用：会改变输出（{sc.EQ_TITLE[level]}），本情形不允许"
        elif any(c in applied for c in hyp.get("conflicts_with", [])):
            rec["action"] = "不采用：与已采用的机制族互斥"
        else:
            variant = pick_variant(ws, hyp, model, hw, budgets)
            if variant is None:
                rec["action"] = "适用，但知识库里没有可自动套用的做法，需人工设计"
            else:
                why_not = apply_variant(spec, hyp, variant, ctx, hw)
                if why_not:
                    rec["action"] = f"不采用：{why_not}"
                else:
                    applied.append(hyp["id"])
                    rec["variant"] = variant["summary"]
                    rec["seen_in"] = "、".join(s["engine"] for s in variant["seen_in"])
                    rec["action"] = "采用" + ("（前提里有未经实测的项，属暂定）" if verdict != "candidate" or ctx.get("_weak") else "")
            for cond, outcome, _ in rows:
                if outcome == "unknown" and cond.get("measure"):
                    requests.append((hyp["id"], cond["text"], cond["measure"]))
        decisions.append(rec)
    return spec, decisions, notes, requests


# ---------------------------------------------------------------- 模拟

def routing_misses(layers: int, experts: int, pick: int, skew: float, cached_per_layer: int,
                   tokens: int = 60, seed: int = 20261110) -> tuple[float, float]:
    """合成一段路由记录：每层按 Zipf(skew) 的受欢迎程度不放回地选 pick 个对象。
    缓存内容取每层最受欢迎的 cached_per_layer 个，这是任何缓存策略在稳定分布下的最好情况。
    返回 (命中率, 每个 token 的平均未命中数)。"""
    rng = random.Random(seed)
    weights = [1.0 / (r + 1) ** skew for r in range(experts)]
    miss = total = 0
    for _ in range(tokens * layers):
        keys = [(rng.expovariate(1.0) / w, r) for r, w in enumerate(weights)]
        for _, r in heapq.nsmallest(pick, keys):
            total += 1
            miss += r >= cached_per_layer
    return 1 - miss / total, miss / tokens


def simulate(ws, spec: dict, derived: dict, model: dict, hw_doc: dict, env_doc: dict | None):
    """按已解析规格估算解码速度上限。返回 (输入表, 结果行, 说明)。"""
    data = {d["id"]: d for d in model["data"]}
    sel = next((o for o in model["operations"] if o["kind"] == "selection" and "operation" in o["selects"]), None)
    layers = model_statement(model, "layers")
    by_policy = next((r for r in spec["binding"]["residency"] if "by_policy" in r), None)
    if sel is None or layers is None:
        return {}, [], "模型描述里没有选择操作或层数，无法模拟"
    experts, pick = int(sel["selects"]["out_of"]), int(sel["selects"]["pick"])
    target_data = by_policy["data"] if by_policy else next(
        (d for o in model["operations"] if o["id"] == sel["selects"]["operation"] for d in o.get("reads", [])), None)
    d = data[target_data]
    base_bits = d.get("encoded_bits")
    size = sc.to_bytes(d.get("size"))
    if size is None or base_bits is None:
        return {}, [], f"{target_data} 的大小或编码位数未知，无法模拟"
    bits = next((p["bits"] for p in spec["binding"]["precision"] if p["data"] == target_data), base_bits)
    obj_bytes = size * bits / base_bits / (layers * experts)
    inputs = {
        f"{target_data} 总大小（{base_bits} 位）": (sc.fmt_bytes(size), d["size"].get("status", model.get("default_status", "assumed"))),
        "本规格下每参数位数": (str(bits), "resolved"),
        "每个对象的大小": (f"{obj_bytes / 1e6:.1f} MB", "derived"),
        "层数 × 每层对象数 × 每 token 每层选中数": (f"{layers} × {experts} × {pick}", model.get("default_status", "assumed")),
    }
    # 每个 token 要读的总字节：被选对象 + 公共部分
    selected_per_token = layers * pick * obj_bytes
    active = model_statement(model, "params_active_per_token")
    shared_per_token = max(0.0, active * base_bits / 8 - layers * pick * size / (layers * experts)) if active else 0.0
    active_bytes = selected_per_token + shared_per_token
    inputs["每个 token 读取的权重"] = (sc.fmt_bytes(active_bytes), "derived")

    pool = by_policy["pool"] if by_policy else None
    mem = lookup(hw_doc, env_doc, pool or hw_doc["memory_pools"][0]["id"], "bandwidth")
    mem_bps = rate_bytes(mem[0], mem[1]) if mem else None
    if mem:
        inputs["内存带宽"] = (f"{mem[0]} {mem[1]}", mem[2])
    mem_ceiling = mem_bps / active_bytes if mem_bps else None

    if by_policy is None:
        row = {"skew": "—", "ssd": "—", "resident": 1.0, "hit": 1.0, "miss": 0.0, "read_gb": 0.0,
               "io": None, "mem": mem_ceiling, "ceiling": mem_ceiling}
        return inputs, [row], "全部对象驻留，没有未命中"
    cache_bytes = derived.get(by_policy["by_policy"])
    if cache_bytes is None:
        pol = next(p for p in spec["policy"]["policies"] if p["id"] == by_policy["by_policy"])
        cache_bytes = sc.to_bytes(pol.get("budget"))
    if cache_bytes is None:
        return inputs, [], "缓存预算无法确定（环境没有给出可分配容量），无法模拟"
    cached = min(layers * experts, int(cache_bytes // obj_bytes))
    per_layer = cached // layers
    inputs["缓存预算（启动时推导）"] = (sc.fmt_bytes(cache_bytes), "derived")
    inputs["能驻留的对象数"] = (f"{cached:,} / {layers * experts:,}（{cached / (layers * experts):.0%}）", "derived")

    fetch = next((a["when"]["transient_fetch"] for a in spec["binding"]["assignment"]
                  if "transient_fetch" in a.get("when", {})), None)
    ssd = lookup(hw_doc, env_doc, fetch["via"], "read_bandwidth") if fetch else None
    if ssd:
        ssd_options = [(rate_bytes(ssd[0], ssd[1]), ssd[2])]
        inputs[f"{fetch['via']} 的读取带宽"] = (f"{ssd[0]} {ssd[1]}", ssd[2])
    elif fetch:
        ssd_options = [(1.5e9, "assumed"), (3e9, "assumed"), (6e9, "assumed")]
        inputs[f"{fetch['via']} 的读取带宽"] = ("未知，按 1.5 / 3 / 6 GB/s 三档", "assumed")
    else:
        ssd_options = [(None, "")]
    prof = next((p for p in ws.of_kind("workload_profile") if p["of"] == model["id"]
                 and p["property"] == "selection_frequency_skew" and isinstance(p["value"], (int, float))), None)
    if prof:
        skews = [(float(prof["value"]), prof["status"])]
        inputs["使用频率的集中程度（Zipf 指数）"] = (str(prof["value"]), prof["status"])
    else:
        skews = [(0.0, "assumed"), (0.8, "assumed"), (1.2, "assumed")]
        inputs["使用频率的集中程度（Zipf 指数）"] = ("未知，按 0（均匀）/ 0.8 / 1.2 三档", "assumed")
    rows = []
    for skew, _ in skews:
        hit, miss = routing_misses(layers, experts, pick, skew, per_layer)
        for bps, _ in ssd_options:
            read = miss * obj_bytes
            io = (bps / read) if (bps and read > 0) else None
            ceil = min(x for x in (io, mem_ceiling) if x is not None) if (io or mem_ceiling) else None
            rows.append({"skew": skew, "ssd": bps, "resident": cached / (layers * experts), "hit": hit,
                         "miss": miss, "read_gb": read / 1e9, "io": io, "mem": mem_ceiling, "ceiling": ceil})
    note = "" if fetch else "未命中的对象由另一个计算单元就地计算，本模拟不估算那条路径的速度，只给出命中率"
    return inputs, rows, note


# ---------------------------------------------------------------- 报告

def hw_doc_kind(hw_doc: dict, pool: str) -> str:
    return next((p["kind"] for p in hw_doc["memory_pools"] if p["id"] == pool), "")


def clean(spec: dict) -> dict:
    return {k: v for k, v in spec.items() if not k.startswith("_")}


def fmt(x, digits=2):
    return "—" if x is None else f"{x:.{digits}f}"


def write_yaml(path: pathlib.Path, doc: dict, header: str):
    path.write_text(f"# {header}\n" + yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=120), encoding="utf-8")


def cmd_run(args) -> int:
    root = args.root.resolve()
    ws = sc.Workspace(root)
    target = ws.objects.get(args.spec)
    if target is None or target.get("spec_level") != "target":
        print(f"找不到目标规格：{args.spec}")
        return 2
    out = (root / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.yaml"):          # 上一次同名运行的产物不参与本次
        old.unlink()
    ws = sc.Workspace(root)
    target = ws.objects[args.spec]

    R: list[str] = []
    add = R.append
    scenarios, excluded, assumptions = expand_scenarios(ws, target, args.environment, args.hardware)
    hw_doc = ws.objects[args.hardware or target["given"]["hardware"]]
    model = ws.objects[target["given"]["model"]]
    env_doc = ws.objects.get(args.environment) if args.environment else None

    t_issues, _, _, _ = sc.check_spec(ws, copy.deepcopy(target))
    blocking = [i for i in t_issues if i.blocking]

    results, all_requests, summary = [], [], {"inputs": {}, "headline": {}}
    for n, (label, scen) in enumerate(scenarios, 1):
        spec, decisions, notes, requests = solve(ws, scen, label, n, out.name)
        ws.objects[spec["id"]] = spec
        ws.objects[scen["id"]] = target          # 做法只能填目标规格里待定的项，对照原始目标规格
        issues, _, _, _ = sc.check_spec(ws, spec)
        derived = spec.pop("_derived_budgets", {})
        own = [i for i in issues if i.about.split(".")[0] in ("binding", "policy", "mechanisms", "execution", "state", "composition")]
        inputs, rows, note = simulate(ws, spec, derived, model, hw_doc, env_doc)
        spec_file = out / f"resolved-{n}.yaml"
        write_yaml(spec_file, clean(spec), f"由 so_factory.py 自动求解。情形：{label}")
        ev = None
        if rows:
            digest = hashlib.sha256(json.dumps([clean(spec), inputs], ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]
            ceilings = [r["ceiling"] for r in rows if r["ceiling"] is not None]
            ev = {"kind": "evidence", "id": f"evidence/{out.name}/sim-{n}",
                  "verifies": [f"{spec['id']}#{r['id']}" for r in spec["contract"]["requirements"] if r.get("quantity") == "decode_rate"],
                  "engine_build_digest": f"simulation:{digest}", "quality": "simulated",
                  "measured_under": {"model": model["id"], "hardware": hw_doc["id"],
                                     "environment": args.environment or "UNSET",
                                     "inputs": {k: f"{v[0]}（{TITLE.get(v[1], v[1])}）" for k, v in inputs.items()}},
                  "baseline": "无；这是速度上限的估算，不是与某个引擎的对比",
                  "results": {"decode_rate_ceiling_tok_per_s": {"min": round(min(ceilings), 3), "max": round(max(ceilings), 3)} if ceilings else {},
                              "rows": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in r.items()} for r in rows]}}
            write_yaml(out / f"evidence-sim-{n}.yaml", ev, "模拟证据，不是实测")
            summary["headline"][label] = ev["results"]["decode_rate_ceiling_tok_per_s"]
        for k, v in inputs.items():
            summary["inputs"][k] = list(v)
        results.append((label, spec, decisions, notes, own, derived, inputs, rows, note, spec_file, ev))
        all_requests += requests

    # ---- 报告
    add(f"# 闭环运行报告：{target.get('title', target['id'])}\n")
    add(f"目标规格 `{target['id']}`；模型 `{model['id']}`；硬件 `{hw_doc['id']}`；环境 `{args.environment or 'UNSET'}`。\n")
    add("**怎样读这份报告。** 检查、匹配、求解是确定性的程序。“执行”是模拟：它只估算由读盘和内存带宽决定的"
        "解码速度**上限**，真实引擎会更慢。模拟结果的可信度是“模拟”，低于第三方报告和实测。\n")
    add("## 1. 结论\n")
    for label, *_rest in results:
        h = summary["headline"].get(label)
        add(f"- **{label}**：" + (f"解码速度上限在 {h['min']:.2f} 到 {h['max']:.2f} tok/s 之间，取决于尚未测量的量。" if h else "无法模拟，原因见该情形的“模拟”小节。"))
    add(f"- 目标规格本身仍有 **{len(blocking)} 个阻断问题**，不能定稿。下面的求解是在第 2 节列出的假定之下做的探索。\n")

    add("## 2. 输入与假定\n")
    add("| 输入 | 来源的可信度 |\n|---|---|")
    add(f"| 模型 {model['id']} | 默认为{TITLE.get(model.get('default_status', 'assumed'))} |")
    add(f"| 硬件 {hw_doc['id']} | 见该文件各项 |")
    if env_doc:
        for a in env_doc.get("allocatable", []):
            add(f"| 环境：{a['pool']} 可分配 {a['value']} {a['unit']} | {TITLE.get(a.get('status'), a.get('status'))}，{a.get('source', '')} |")
            summary["inputs"][f"{a['pool']} 可分配容量"] = [f"{a['value']} {a['unit']}", a.get("status", "assumed")]
    add("\n本次运行做出的假定：\n")
    for a in assumptions:
        add(f"- {a}")
    if excluded:
        add("\n被排除的候选值：\n")
        for e in excluded:
            add(f"- {e}")
    add("")

    add("## 3. 检查目标规格\n")
    kinds: dict[str, int] = {}
    for i in blocking:
        kinds[sc.KIND_TITLE.get(i.kind, i.kind)] = kinds.get(sc.KIND_TITLE.get(i.kind, i.kind), 0) + 1
    add("阻断问题按类型：" + "，".join(f"{k} {v} 个" for k, v in kinds.items()) + "。完整清单用 `so_check.py check` 查看。\n")

    for n, (label, spec, decisions, notes, own, derived, inputs, rows, note, spec_file, ev) in enumerate(results, 1):
        add(f"## 4.{n} 情形：{label}\n")
        add("### 机制族匹配与取舍\n")
        add("| 机制族名 | 机制族 | 前提核对 | 等价级别 | 处理 | 采用的做法（见于哪些引擎） |\n|---|---|---|---|---|---|")
        for d in decisions:
            how = f"{d['variant']}（{d['seen_in']}）" if d["variant"] else ""
            add(f"| {d['family']} | {d['id']} | {d['verdict']} | {d['level']} | {d['action']} | {how} |")
        add("\n### 求解出的规格\n")
        add(f"文件：`{spec_file.relative_to(root).as_posix()}`\n")
        for x in notes:
            add(f"- {x}")
        for r in spec["binding"]["residency"]:
            kind = {"pinned": "固定占用", "transient": "临时暂存区", "reclaimable_mapping": "可回收的文件映射",
                    "read_through": "不驻留，用时直接读", "elastic": "弹性"}[r.get("allocation", "pinned")]
            if hw_doc_kind(hw_doc, r["pool"]) == "nvme" and kind == "固定占用":
                kind = "全部存放在这里"
            what = f"由策略 {r['by_policy']} 决定驻留哪些" if "by_policy" in r else kind
            add(f"- 驻留：{r['data']} 在 {r['pool']}，{what}")
        for p in spec["binding"]["precision"]:
            add(f"- 精度：{p['data']} 用 {p['bits']} 位")
        for pid, amount in derived.items():
            add(f"- 启动时推导：策略 {pid} 的预算 = {sc.fmt_bytes(amount)}")
        for o in spec["execution"]["overlaps"]:
            add(f"- 重叠进行：{o['hidden']}，与{o['behind']}同时")
        add("")
        if own:
            add("这份规格自身的组合检查报出：\n")
            for i in own:
                add(f"- [{sc.KIND_TITLE.get(i.kind, i.kind)}{'，阻断' if i.blocking else ''}] {i.about}：{i.message}")
        else:
            add("这份规格自身的组合检查没有报出问题。")
        add("\n### 模拟\n")
        if inputs:
            add("| 模拟用到的量 | 取值 | 可信度 |\n|---|---|---|")
            for k, v in inputs.items():
                add(f"| {k} | {v[0]} | {TITLE.get(v[1], {'derived': '推导', 'resolved': '已定'}.get(v[1], v[1]))} |")
            add("")
        if rows:
            add("| 使用频率集中程度 | SSD 读取 | 命中率 | 每 token 未命中数 | 每 token 读盘 | 读盘决定的上限 | 内存带宽决定的上限 | 解码速度上限 |\n|---|---|---|---|---|---|---|---|")
            for r in rows:
                ssd = "—" if r["ssd"] in (None, "—") else f"{r['ssd'] / 1e9:g} GB/s"
                add(f"| {r['skew']} | {ssd} | {r['hit']:.0%} | {r['miss']:.0f} | {r['read_gb']:.2f} GB | "
                    f"{fmt(r['io'])} tok/s | {fmt(r['mem'])} tok/s | **{fmt(r['ceiling'])} tok/s** |")
            add("")
        if note:
            add(note + "\n")
        if ev:
            add(f"证据文件：`{(out / f'evidence-sim-{n}.yaml').relative_to(root).as_posix()}`，测量质量：模拟。\n")

    add("## 5. 模拟的假设与局限\n")
    add("- 路由记录是合成的：每层的对象受欢迎程度服从 Zipf 分布，各层独立。真实模型的分布未知。")
    add("- 缓存内容取每层最受欢迎的那些，这是任何缓存策略在稳定分布下的最好情况。真实策略要靠运行中的统计逼近它。")
    add("- 读盘上限假设每个未命中的对象都要整块从 SSD 读入，且读盘不能被完全掩盖。")
    add("- 内存带宽上限假设每个 token 把激活的权重各读一遍。它没有计入计算本身、内核启动和 KV 的开销。")
    add("- 参考：Strata 文档报告 Qwen3.8-Flash 在 DGX Spark 上约 45 tok/s，并说明那时受限于 GPU 的工作量而不是内存带宽；真实速度会明显低于这里的上限。\n")

    add("## 6. 契约逐条\n")
    add("| 要求 | 类型 | 现状 |\n|---|---|---|")
    for req in target["contract"]["requirements"]:
        q = req.get("quantity", "")
        if q == "decode_rate" and summary["headline"]:
            lo = min(h["min"] for h in summary["headline"].values() if h)
            hi = max(h["max"] for h in summary["headline"].values() if h)
            state = f"只有模拟的上限：{lo:.2f} 到 {hi:.2f} tok/s；没有实测"
        elif len(req.get("candidates") or []) > 1:
            state = "尚未选定，见第 2 节"
        else:
            state = "未测"
        add(f"| {req['id']}（{q}） | {req['kind']} | {state} |")
    add("")

    add("## 7. 接下来去测什么\n")
    add("按对结论的影响排序。每测到一项，把结果写成陈述或画像放进工作区，重新运行本命令，结论会随之收窄。\n")
    seen = set()
    todo = []
    for k, v in summary["inputs"].items():
        if v[1] in ("assumed", "reported") and ("带宽" in k or "可分配" in k):
            todo.append(f"**{k}**（现为{TITLE.get(v[1])}：{v[0]}）。在目标机器上运行 `tools/spark_kit/probe.py`，它会写出一份实测的环境描述。")
    for hid, text, how in all_requests:
        if (hid, text) not in seen:
            seen.add((hid, text))
            todo.append(f"**{text}**（机制族 {hid} 的前提）。{how}")
    for n, t in enumerate(todo, 1):
        add(f"{n}. {t}")
    add("")

    if args.previous:
        prev_file = (root / args.previous / "summary.json")
        add("## 8. 与上一次运行相比\n")
        if not prev_file.exists():
            add(f"找不到 `{args.previous}/summary.json`。\n")
        else:
            prev = json.loads(prev_file.read_text(encoding="utf-8"))
            changed = False
            add("| 项 | 上一次 | 这一次 |\n|---|---|---|")
            for k in sorted(set(prev["inputs"]) | set(summary["inputs"])):
                a, b = prev["inputs"].get(k), summary["inputs"].get(k)
                if a != b:
                    changed = True
                    show = lambda v: "—" if v is None else f"{v[0]}（{TITLE.get(v[1], v[1])}）"
                    add(f"| {k} | {show(a)} | {show(b)} |")
            for k in sorted(set(prev["headline"]) | set(summary["headline"])):
                a, b = prev["headline"].get(k), summary["headline"].get(k)
                if a != b:
                    changed = True
                    show = lambda h: "—" if not h else f"{h['min']:.2f} 到 {h['max']:.2f} tok/s"
                    add(f"| 解码速度上限 · {k} | {show(a)} | {show(b)} |")
            if not changed:
                add("| （没有变化） | | |")
            add("")

    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "report.md").write_text("\n".join(R) + "\n", encoding="utf-8")
    print(f"已写出 {(out / 'report.md').relative_to(root).as_posix()}")
    for label, *_ in results:
        h = summary["headline"].get(label)
        print(f"  {label}: " + (f"{h['min']:.2f} 到 {h['max']:.2f} tok/s（上限，模拟）" if h else "无法模拟"))
    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="System Ontology 闭环演示")
    ap.add_argument("--root", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parent.parent)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("spec")
    r.add_argument("--environment")
    r.add_argument("--hardware", help="替换目标规格里的硬件，用于在另一台机器上试算")
    r.add_argument("--out", required=True)
    r.add_argument("--previous")
    args = ap.parse_args()
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
