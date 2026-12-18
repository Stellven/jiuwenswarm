import pytest

from jiuwenswarm.factory import engine_generation as gen
from jiuwenswarm.factory.scheduler import engine_recipe_choices
from jiuwenswarm.factory.capability_capsules.speculative_decode_suite.run import configuration


def row(**tuning):
    spec = dict(mode="ngram-mod", exact=False, lookup=5, batch=8)
    if tuning:
        spec["tuning"] = tuning
    return dict(recipe=dict(flash_attention=True, speculation=spec), report_sha256="a" * 64, correct=True)


def test_first_seen_coverage_uses_only_comparable_evidence_and_returns_to_proposals():
    parent = dict(row(draft_min=4), tok_s=780, first_seen_tok_s=380)
    axes = ["lookup", "draft_min", "threads"]
    history = [parent, dict(row(), tok_s=820)]
    policy = {"lookup_limit": 4, "coverage": 2}
    for i in range(2):
        plan = gen.generate(history, parent, axes, ["threads"], policy, "standard")
        assert plan["program"]["selection"]["objective"] == "first_seen"
        recipes = plan["recipes"]
        assert all(r["speculation"]["lookup"] <= 4 for r in recipes)
        assert not any(r == h["recipe"] for r in recipes for h in history)
        history.append(dict(parent, recipe=recipes[0], first_seen_tok_s=410,
                            report_sha256=str(i) * 64, first_seen_drafted=5))
    followup = gen.generate(history, parent, axes, ["threads"], policy, "standard")
    assert followup["program"]["selection"]["objective"] == "standard"
    assert len(followup["program"]["selection"]["active_reports"]) == 2
    assert followup["program"]["vary"] == ["threads"]
    with pytest.raises(ValueError, match="exploration"):
        gen.generate(history, parent, axes, [], dict(policy, coverage=0))


def test_verified_prior_defers_only_supported_losses_and_retracts_on_success():
    from jiuwenswarm.factory.release import digest_of

    parent = dict(row(), tok_s=800, first_seen_tok_s=380)
    policy = dict(lookup_limit=4, coverage=2)
    history = [parent]
    pack = digest_of(["locked-scope"])
    priors = dict(schema="rsi.runtime-priors/1", pack_id=pack, nsys="completed",
                  ncu="unavailable", build_failed=[], receipts=[])
    for lookup in (1, 2):
        recipe = gen.mutate(parent["recipe"], {"lookup": lookup})
        report = digest_of(recipe)
        history.append(dict(parent, recipe=recipe, report_sha256=report, tok_s=700, first_seen_tok_s=300))
        priors["receipts"].append(dict(pack_id=pack, tactic_id=digest_of([pack, recipe]),
            matrix_options=engine_recipe_choices(recipe), measured_decode_tok_s=700, outcome="regressed",
            evidence_ids=[report, digest_of([report]), parent["report_sha256"]]))

    def plan():
        return gen.generate(history, parent, ["lookup", "draft_min"], ["lookup"], policy,
                            "first_seen", priors)

    planned = plan()
    assert planned["program"]["selection"]["tactics"]["deferred"] == 2
    assert all(r["speculation"]["lookup"] > 4 for r in planned["recipes"])
    history.append(dict(parent, recipe=gen.mutate(parent["recipe"], {"lookup": 3}),
                        report_sha256="b" * 64, tok_s=700, first_seen_tok_s=381))
    assert plan()["program"]["selection"]["tactics"]["deferred"] == 0
    priors["receipts"][0]["measured_decode_tok_s"] += 1
    with pytest.raises(ValueError, match="comparable Factory history"):
        plan()


def test_standard_promotions_reject_noisy_peak_and_expand_on_saturation():
    from jiuwenswarm.factory.engine_learning import qualify
    incumbent = dict(row(), tok_s=800, peak_vram_mib=4000, wave=4)
    noisy = dict(incumbent, report_sha256="b"*64, tok_s=820, wave=5)
    flat = dict(incumbent, report_sha256="c"*64, tok_s=800, wave=6)
    clear = dict(incumbent, report_sha256="d"*64, tok_s=850, wave=7)
    policy = dict(after_wave=4, anchor=incumbent["report_sha256"])
    panels = {r["report_sha256"]: dict(x=r["tok_s"], y=r["tok_s"]) for r in [incumbent, flat, clear]}
    panels[noisy["report_sha256"]] = dict(x=940, y=700)
    history = qualify([incumbent, noisy, flat, clear], policy, panels)
    assert [r["promotion"]["eligible"] for r in history[1:]] == [False, False, True]
    assert history[-1]["promotion"]["parent"] == incumbent["report_sha256"]
    menu = gen.generate(history[:3], incumbent, ["lookup", "threads", "graph_opt", "residual"], ["threads"],
                        dict(objective="standard", lookup_limit=8, max_candidates=64))
    assert menu["program"]["selection"]["saturated"]
    assert len(menu["recipes"]) == 64
    spec = next(r["speculation"] for r in menu["recipes"] if r["speculation"].get("tuning", {}).get("graph_opt"))
    assert gen.launch(spec, configuration("ngram-mod", 8), {})[1]["GGML_CUDA_GRAPH_OPT"] == "1"
    panels[clear["report_sha256"]]["x"] = 0
    with pytest.raises(ValueError, match="workload panel"):
        qualify([incumbent, clear], policy, panels)


def test_factory_partitions_graph_and_preserves_launcher_bounds():
    spec = row(graph_chunk=1024, threads_batch=4, hybrid=1, residual=1)["recipe"]["speculation"]
    settings = configuration("ngram-mod", 8, lookup=5)
    argv, env = gen.launch(spec, settings, {})
    assert env["LLAMA_HYBRID_MEM_OPT"] == env["LLAMA_KERNEL_FUSE"] == "1"
    assert env["GGML_CUDA_GRAPH_CHUNK_SIZE"] == "1024"
    assert argv[argv.index("--threads-batch") + 1] == "4"
    with pytest.raises(ValueError, match="pinned"):
        gen.launch(spec, settings, {"GGML_CUDA_GRAPH_CHUNK_SIZE": "512"})
    with pytest.raises(ValueError):
        gen.launch({**spec, "tuning": {"graph_chunk": -1}}, settings, {})


def test_generator_compounds_parent_and_excludes_verified_failure():
    p = row(ssm_scan=1)
    failed = dict(row(ssm_scan=1, rms=1), correct=False, report_sha256="b" * 64)
    plan = gen.generate([p, failed], p, ["ssm_scan", "rms", "threads"], ["rms"])
    assert plan["program"]["fallback"] and plan["program"]["exclude"][0]["report_sha256"] == "b" * 64
    variants = [r["speculation"].get("tuning", {}) for r in plan["recipes"]]
    assert all(not {"rms", "ssm_scan"} <= t.keys() for t in variants)
    assert {"rms": 1} in variants
    plan = gen.generate([p], p, ["ssm_scan", "threads", "draft_min"], ["threads", "draft_min"])
    for r in plan["recipes"]:
        assert engine_recipe_choices(r) != engine_recipe_choices(p["recipe"])
        spec = r["speculation"]
        argv, env = gen.launch(spec, configuration("ngram-mod", 8, lookup=5), {})
        assert env["LLAMA_CUDA_SSM_SCAN_OPT"] == "1" and "--threads" in argv
        assert argv[argv.index("--spec-ngram-mod-n-min") + 1] in ("2", "3", "4")
    with pytest.raises(ValueError):
        gen.launch(p["recipe"]["speculation"], configuration("ngram-mod", 8), {"LLAMA_CUDA_SSM_SCAN_OPT": "0"})


@pytest.mark.parametrize("invalid", [{"env": 1}, {"threads": True}, {"draft_min": 9}, {"ssm_conv": 0}, {"poll": -1}])
def test_scheduler_rejects_unsafe_runtime_rule(invalid):
    with pytest.raises(ValueError):
        engine_recipe_choices(row(**invalid)["recipe"])


def test_candidate_reconstructs_retained_traits_and_rejects_a_changed_model():
    from jiuwenswarm.factory.engine_generation_candidate import from_verified, reconstruct
    from jiuwenswarm.factory.release import digest_of

    config = dict(factory_id="isolated", case_id="example", model_sha256="a" * 64, head_tree="c" * 40,
                  workloads_sha256="b" * 64, bundle_sha256="d" * 64, reference_sha256="e" * 64, switches={})
    executable = "1" * 64
    current = row()
    waves = []
    for index, axis in enumerate(("threads", "ssm_scan")):
        rules = gen.generate([current], current, ["threads", "ssm_scan"], [axis])
        program = rules["program"]
        report = digest_of([index])
        wave = dict(parity=True, manager_report_sha256=report, parent_report_sha256=current["report_sha256"],
                    executable_sha256=executable, recipe=rules["recipes"][0], tok_s=100 + index,
                    source_tree=config["head_tree"], job_id=digest_of([report]), junit_sha256=digest_of([report, "uc6"]),
                    generator={**program, "revision": digest_of(program), "parent_tok_s": 99 + index,
                               "proposal_sha256": digest_of([axis])})
        waves.append(wave)
        current = dict(recipe=wave["recipe"], report_sha256=report, correct=True)
    replay = dict(waves=waves, status="verified", unattended={"pin": "f" * 64}, uc6_passes=2, managed_waves=2,
                  case_id=config["case_id"])
    document = from_verified(replay, config)
    pin = digest_of(document)
    assert reconstruct(document, pin, config, executable) == waves[1]["recipe"]
    with pytest.raises(ValueError):
        reconstruct(document, pin, dict(config, model_sha256="2" * 64), executable)
    with pytest.raises(ValueError, match="first-seen"):
        from_verified(replay, config, objective="first_seen")
    for index, wave in enumerate(waves):
        wave["first_seen"] = {"tok_s": 80 - index, "parity_by_workload": {"prompt": True}}
    first = from_verified(replay, config, objective="first_seen")
    assert first["steps"][-1]["first_seen_tok_s"] == 80
    assert reconstruct(first, digest_of(first), config, executable) == waves[0]["recipe"]
    assert from_verified(replay, config) == document
    document["steps"][0]["set"]["threads"] = 4
    with pytest.raises(ValueError):
        reconstruct(document, pin, config, executable)


def test_final_standard_receipt_requires_the_same_profile_coverage():
    from jiuwenswarm.factory.engine_learning import assess_reports

    def report(rate):
        return dict(stable=True, parity=True, tok_s=rate, peak_vram_mib=2000,
                    cpu_profile={"status": "measured"}, cuda_op_probe={"status": "measured", "top_ops": ["op"]},
                    workloads={k: {"tok_s": rate} for k in ("a", "b")})

    before, after = report(800), report(910)
    assert assess_reports(before, after, "parent")["eligible"]
    after["cuda_op_probe"] = {"status": "unavailable"}
    gate = assess_reports(before, after, "parent")
    assert not gate["eligible"] and gate["reason"] == "incomplete-profile"
