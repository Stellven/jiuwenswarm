"""Capsule checks for a written pack: shards, source census, carried `.scale` bytes and size.

Fails closed: an unreadable shard or header, a missing source pack, target or byte range is a failing check,
never a skip. The requested target and byte range come from the caller (the contract) and every tensor type is
judged against the source pack headers; the recipe is used only for its target (which must agree), the shard
layout, the size estimate and the imatrix. Also builds the pack manifest (`factory.pack-manifest/1`); per-file
sha256 only with hash=True.
"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gguf_pack import canonical_target, census, expert_type, load_pack, pack_digest, read_tensor, role_of, type_name  # noqa: E402

STAGE = "native CC execution"
MANIFEST = "factory.pack-manifest/1"


def manifest_of(pack):
    files = [{k: f[k] for k in ("name", "bytes", "mtime", "header_sha256", "sha256") if k in f} for f in pack["files"]]
    return {"format": MANIFEST, "files": files, "digest": pack_digest(pack["files"]),
            "hashed": all("sha256" in f for f in files), "tensors": len(pack["tensors"]),
            "total_bytes": sum(f["bytes"] for f in files), "census": census(pack["tensors"]),
            "architecture": pack["metadata"].get("general.architecture"),
            "file_type": pack["metadata"].get("general.file_type"),
            "imatrix_file": pack["metadata"].get("quantize.imatrix.file")}


def carried(name):
    """Tensors the requantization must carry byte for byte: per-expert scales and every input scale."""
    return role_of(name) == "expert_scale" or name.endswith(".input_scale")


def verify_pack(pack_path, recipe, source_pack, expect_bytes_range, target, hash_files=False):
    checks = []

    def add(name, ok, detail, status=None):
        checks.append({"name": name, "status": status or ("pass" if ok else "fail"), "stage": STAGE,
                       "detail": detail})

    try:
        pack = load_pack(pack_path, hash_files=hash_files)
    except (OSError, ValueError) as exc:
        add("pack_readable", False, f"{pack_path}: {exc}")
        return checks, None
    out = pack["tensors"]
    add("pack_readable", True, f"{len(pack['files'])} shard(s), {len(out)} tensors, headers read")

    source = None
    if source_pack:
        try:
            source = load_pack(source_pack)
        except (OSError, ValueError) as exc:
            add("source_readable", False, f"{source_pack}: {exc}")
    else:
        add("source_readable", False, "no source_pack: tensor types cannot be judged (fails closed)")
    try:
        target = canonical_target(target) if target else None
        if not target:
            add("target_given", False, "no target: the requested routed-expert type must come from the caller, "
                "not from the recipe (fails closed)")
    except ValueError as exc:
        add("target_given", False, str(exc))
        target = None
    if recipe is not None and target:
        try:
            planned = canonical_target(recipe.get("target", ""))
        except ValueError:
            planned = str(recipe.get("target", "")).lower()
        add("target_matches", planned == target, f"recipe target {planned!r}, requested {target}")
    reference = None
    if source is not None and target:
        reference = {n: (expert_type(target, n) if role_of(n) == "routed_expert" else r["type"], r["shape"])
                     for n, r in source["tensors"].items()}
    basis = "source headers"

    routed = [r for r in out.values() if role_of(r["name"]) == "routed_expert"]
    wrong = [f"{r['name']}={r['type']}" for r in routed if not target or r["type"] != expert_type(target, r["name"])]
    same = [f"{r['name']} is still {r['type']}" for r in routed if source is not None and r["name"] in source["tensors"]
            and source["tensors"][r["name"]]["type"] == r["type"]]
    add("expert_types", bool(routed) and bool(target) and not wrong and not same,
        f"{len(routed)} routed expert weights are {target}, changed from the source type" if routed and target and not (wrong or same)
        else ("no routed expert weights found" if not routed else "no target" if not target else
              "; ".join(([f"not {target}: {wrong[:10]}"] if wrong else []) +
                        ([f"not converted from the source type: {same[:5]}"] if same else []))))

    if reference is None:
        add("non_expert_types", False, "no readable source_pack and target to compare against (fails closed)")
        add("tensor_set", False, "no readable source_pack and target to compare against (fails closed)")
    else:
        moved = [f"{n}: {r['type']} (expected {reference[n][0]})" for n, r in out.items()
                 if n in reference and role_of(n) != "routed_expert" and r["type"] != reference[n][0]]
        add("non_expert_types", not moved, "; ".join(moved[:10]) or f"every non-expert tensor matches the {basis}")
        lost, extra = sorted(set(reference) - set(out)), sorted(set(out) - set(reference))
        reshaped = [n for n, r in out.items() if n in reference and list(r["shape"]) != list(reference[n][1])]
        add("tensor_set", not lost and not extra and not reshaped,
            "; ".join(x for x in (f"missing {lost[:10]}" if lost else "", f"extra {extra[:10]}" if extra else "",
                                  f"reshaped {reshaped[:10]}" if reshaped else "") if x)
            or f"same {len(out)} tensor names and shapes as the {basis}")

    if source is not None:
        architecture = source["metadata"].get("general.architecture")
        actual = pack["metadata"].get("general.architecture")
        add("architecture_preserved", isinstance(architecture, str) and bool(architecture) and actual == architecture,
            f"source architecture {architecture!r}, pack architecture {actual!r}")
        scales = [n for n in source["tensors"] if carried(n)]
        absent = [n for n in scales if n not in out]
        add("scale_tensors_present", not absent, f"dropped: {absent[:10]}" if absent
            else f"all {len(scales)} expert .scale / .input_scale tensors present")
        changed = []
        for n in scales:
            if n in out:
                try:
                    a, b = read_tensor(source["tensors"][n]), read_tensor(out[n])
                    if a != b or source["tensors"][n]["type"] != out[n]["type"]:
                        changed.append(n)
                except (OSError, ValueError) as exc:
                    changed.append(f"{n} ({exc})")
        add("scale_tensors_identical", not changed and not absent, f"bytes differ: {changed[:10]}" if changed
            else (f"{len(scales) - len(absent)} present scale tensors byte-identical" if not absent
                  else "cannot pass while scale tensors are missing"))
        if recipe is not None:
            names = {f["name"]: f.get("header_sha256") for f in recipe.get("source", {}).get("files", [])}
            same = all(names.get(f["name"]) == f["header_sha256"] for f in source["files"]) and len(names) == len(source["files"])
            add("source_is_recipe_source", same, "source_pack headers match the recipe's source"
                if same else "source_pack is not the pack the recipe was planned from")
    else:
        add("scale_tensors_present", False, "source_pack not given: carried scales cannot be compared (fails closed)")
        add("scale_tensors_identical", False, "source_pack not given (fails closed)")

    total = sum(f["bytes"] for f in pack["files"])
    if expect_bytes_range:
        lo, hi = (int(x) for x in expect_bytes_range)
        add("total_bytes", lo <= total <= hi, f"{total} bytes, expected [{lo}, {hi}]")
    else:
        add("total_bytes", False, f"{total} bytes, but no expect_bytes_range given (required; fails closed)")
    if recipe is not None:
        est = recipe.get("estimate", {})
        want, tol = int(est.get("output_bytes", 0)), int(est.get("output_bytes_tolerance", 0)) + 4096 * len(pack["files"])
        add("recipe_size", abs(total - want) <= tol, f"{total} bytes vs recipe estimate {want} (tolerance {tol})")
        planned = recipe.get("output", {})
        if planned.get("keep_split"):
            n = len(planned.get("files", []))
            add("shard_layout", len(pack["files"]) == n, f"{len(pack['files'])} shards, recipe {n}")
        if recipe.get("imatrix"):
            got = pack["metadata"].get("quantize.imatrix.file")
            add("imatrix_recorded", got == Path(recipe["imatrix"]["path"]).name,
                f"quantize.imatrix.file={got!r}, recipe {Path(recipe['imatrix']['path']).name!r}")
    return checks, manifest_of(pack)


def load_recipe(path):
    return json.loads(Path(path).read_text(encoding="utf-8")) if path else None


def admitted_pack_proof(proof_pin):
    """Read the historical comparison vouched for by this task's operator."""
    from jiuwenswarm.factory.store import Store

    home = Path(os.environ['FACTORY_HOME'])
    task_id = os.environ['FACTORY_TASK_ID']
    digest = proof_pin['sha256']
    proof = Path(proof_pin['path']).read_bytes()
    if hashlib.sha256(proof).hexdigest() != digest:
        raise ValueError('retained proof digest mismatch')
    if not (home / 'factory.sqlite').is_file():
        raise ValueError('retained proof requires a factory task store')
    with Store(home) as store:
        cursor = 0
        while True:
            page = store.query(task_id, kinds=['operator_input'], since=cursor)
            if not page['items']:
                break
            cursor = page['cursor']
            for item in page['items']:
                record = store.read(task_id, item['id'])
                provenance = record['values'].get('provenance') or {}
                if (provenance.get('retained_pack_proof_sha256') == digest
                        and 'retained-pack-proof' in record['source_artifacts']):
                    if store.artifact_bytes(task_id, 'retained-pack-proof') != proof:
                        raise ValueError('retained proof differs from the admitted artifact')
                    return json.loads(proof)
    raise ValueError('retained proof was not admitted by the operator for this task')


def verify_retained_pack(pack_path, recipe, bounds, target, proof_pin):
    """Recheck a digest-bound prior result in the verified local lab cache."""
    from jiuwenswarm.factory.lab_mailbox import open_mailbox

    def require(condition, reason):
        if not condition:
            raise ValueError(reason)

    proof = admitted_pack_proof(proof_pin)
    quant = proof['quantization']
    origin = quant['provenance']
    output = quant['output']
    prior = proof['verification']
    observed = prior['values']
    require(prior['task_id'] == quant['run_id'] and prior['obs_id'] == origin['verification_observation']
            and observed['attempt_id'] == origin['attempt_id'] and observed['verifier_done'] is True,
            'retained verification is not the passing quantization output')
    require(re.fullmatch(r'[0-9a-f]{40}', quant['inputs']['producer_commit'])
            and re.fullmatch(r'[0-9a-f]{64}', origin['result_artifact_sha256']),
            'retained quantization producer identity is missing')
    required = {'pack_readable', 'target_matches', 'expert_types', 'non_expert_types', 'tensor_set',
                'scale_tensors_present', 'scale_tensors_identical', 'source_is_recipe_source', 'total_bytes'}
    rows = observed['verifier_checks']
    require(required <= {row['name'] for row in rows if row['status'] == 'pass'}
            and all(row['status'] == 'pass' for row in rows), 'prior source-to-pack checks did not pass')
    require(canonical_target(target) == canonical_target(quant['inputs']['target']) == canonical_target(recipe['target'])
            and recipe['source']['digest'] == quant['inputs']['source_digest'], 'retained proof names another recipe or source')
    pack = load_pack(pack_path, hash_files=True)
    measured = manifest_of(pack)
    keys = ('name', 'bytes', 'header_sha256')
    def identity(files, fields):
        return [tuple(row[key] for key in fields) for row in files]
    expected = output['files']
    require(identity(measured['files'], keys) == identity(expected, keys), 'current shard header or size differs')
    require(identity(observed['hashed_shard_manifest']['files'], (*keys, 'sha256')) ==
            identity(expected, (*keys, 'sha256')), 'prior verification names another hashed pack')
    require(bounds[0] <= measured['total_bytes'] == output['bytes'] <= bounds[1]
            and measured['tensors'] == output['tensors'] and measured['census'] == output['census'],
            'current byte range or tensor census differs')
    cache = getattr(open_mailbox(), 'blobs', None)
    require(cache is not None, 'retained verification requires a local verified lab blob cache')
    root = Path(pack_path)
    if not root.is_dir():
        root = root.parent
    for shard in expected:
        digest = shard['sha256']
        require(cache.has(digest, shard['bytes']) and os.path.samefile(root / shard['name'], cache.path(digest)),
                f"current shard {shard['name']} is not the verified cache blob")
    require(identity(measured['files'], (*keys, 'sha256')) == identity(expected, (*keys, 'sha256')),
            'current shard SHA-256 differs')
    detail = (f"Current full SHA-256s, headers and cache identity match {len(expected)} shards. "
              f"Source comparison reused from {prior['task_id']}:{prior['obs_id']} "
              f"for producer {quant['inputs']['producer_commit']} and attempt {origin['attempt_id']}.")
    return [dict(name='retained_pack_identity', status='pass', stage=STAGE, detail=detail)], measured
