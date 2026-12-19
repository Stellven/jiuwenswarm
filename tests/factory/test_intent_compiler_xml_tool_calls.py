"""Tests for XML <tool_call> and <think> compatibility in Intent Compiler."""
from jiuwenswarm.factory import intent_compiler as ic


def test_xml_tool_action_parses_mimo_read_doc_reply():
    reply = (
        "I'll start by reading the chunked document and inspecting candidate node types."
        "<tool_call><function=read_doc><parameter=doc_id>cuda-op-profile</parameter></function></tool_call>"
        "<tool_call><function=inspect_types><parameter=id1>layer-compute</parameter>"
        "<parameter=id2>step-execution</parameter><parameter=id3>graph-capture</parameter></function></tool_call>"
    )
    action = ic._tool_action(reply)
    assert action == ('read_doc', {'doc_id': 'cuda-op-profile'}, False)


def test_xml_tool_action_parses_mimo_inspect_types_multi_param():
    reply = (
        "<think>Need type definitions first.</think>"
        "<tool_call><function=inspect_types>"
        "<parameter=id1>layer-compute</parameter>"
        "<parameter=id2>step-execution</parameter>"
        "<parameter=id3>graph-capture</parameter>"
        "</function></tool_call>"
    )
    action = ic._tool_action(reply)
    assert action == ('inspect_types', ['layer-compute', 'step-execution', 'graph-capture'], False)


def test_xml_tool_action_parses_inspect_types_json_list_and_read_doc_chunk():
    reply_types = (
        '<tool_call><function=inspect_types>'
        '<parameter=ids>["layer-compute", "graph-capture"]</parameter>'
        '</function></tool_call>'
    )
    assert ic._tool_action(reply_types) == ('inspect_types', ['layer-compute', 'graph-capture'], False)

    reply_doc = (
        '<tool_call><function=read_doc>'
        '<parameter=doc_id>cuda-op-profile</parameter>'
        '<parameter=chunk>C1</parameter>'
        '<parameter=limit>2000</parameter>'
        '</function></tool_call>'
    )
    assert ic._tool_action(reply_doc) == ('read_doc', {'doc_id': 'cuda-op-profile', 'chunk': 'C1', 'limit': 2000}, False)


def test_yaml_tool_action_still_preferred_and_unchanged():
    assert ic._tool_action('read_doc: cuda-op-profile\n') == ('read_doc', 'cuda-op-profile', False)
    assert ic._tool_action('inspect_types:\n  - layer-compute\n  - graph-capture\n') == (
        'inspect_types',
        ['layer-compute', 'graph-capture'],
        False,
    )


def test_reply_body_strips_think_block_before_fenced_yaml():
    reply = (
        "<think>Thinking through the 16 checks...\n"
        "```yaml\nnot: this\n```\n"
        "</think>\n"
        "Here is the compiled decision:\n"
        "```yaml\n"
        "schema: intent.decision/1\n"
        "status: compiled\n"
        "```\n"
    )
    yaml_text, parsed, req_types, err = ic.parse_decision_reply(reply)
    assert err is None
    assert req_types is None
    assert parsed == {'schema': 'intent.decision/1', 'status': 'compiled'}
    assert 'schema: intent.decision/1' in yaml_text


def test_xml_tool_action_parses_tool_json_and_sandbox_action_wrapper():
    tool_json = '<tool>{"inspect_types": ["graph-capture", "step-scheduler", "telemetry"]}</tool>'
    assert ic._tool_action(tool_json) == ('inspect_types', ['graph-capture', 'step-scheduler', 'telemetry'], False)

    sandbox_wrap = (
        '<tool_call><function=sandbox>'
        '<parameter=action>inspect_types</parameter>'
        '<parameter=ids>["graph-capture", "device-backend", "layer-compute"]</parameter>'
        '</function></tool_call>'
    )
    assert ic._tool_action(sandbox_wrap) == ('inspect_types', ['graph-capture', 'device-backend', 'layer-compute'], False)


def test_xml_tool_action_parses_raw_json_and_unnamed_parameter_inside_function():
    raw_json = '<tool_call><function=read_doc>{"doc_id": "cuda-op-profile", "chunk": "C1"}</function></tool_call>'
    assert ic._tool_action(raw_json) == ('read_doc', {'doc_id': 'cuda-op-profile', 'chunk': 'C1'}, False)

    unnamed_param = (
        '<tool_call><function=read_doc>'
        '<parameter>{"doc_id": "cuda-op-profile", "chunk": "C1"}</parameter>'
        '</function></tool_call>'
    )
    assert ic._tool_action(unnamed_param) == ('read_doc', {'doc_id': 'cuda-op-profile', 'chunk': 'C1'}, False)

    malformed_eq = (
        '<tool_call><function=read_doc>'
        '<parameter={"doc_id": "cuda-op-profile", "chunk": "C1"}</parameter>'
        '</function></tool_call>'
    )
    assert ic._tool_action(malformed_eq) == ('read_doc', {'doc_id': 'cuda-op-profile', 'chunk': 'C1'}, False)


def test_xml_tool_action_parses_embedded_json_and_prefers_schema_fenced_block():
    prose_json = 'Let me inspect those types first:\n{"inspect_types": ["layer-compute", "telemetry"]}'
    assert ic._tool_action(prose_json) == ('inspect_types', ['layer-compute', 'telemetry'], False)

    wrapped = (
        '<tool_call><function=compute_agent><parameter>'
        '{"inspect_types": ["layer-compute", "telemetry"]}'
        '</parameter></function></tool_call>'
    )
    assert ic._tool_action(wrapped) == ('inspect_types', ['layer-compute', 'telemetry'], False)

    multi_fence = (
        'Example snippet:\n```yaml\n- id: O6\n```\n\nFull decision:\n'
        '```yaml\nschema: intent.decision/1\nstatus: compiled\n```\n'
    )
    yaml_text, parsed, _, err = ic.parse_decision_reply(multi_fence)
    assert err is None
    assert parsed == {'schema': 'intent.decision/1', 'status': 'compiled'}
    assert 'schema: intent.decision/1' in yaml_text


def test_xml_tool_action_handles_capitalized_aliases_and_nested_parameter_tags():
    r1 = '<tool_call><function=Inspect><parameter=type>directory</parameter></function></tool_call>'
    assert ic._tool_action(r1) == ('inspect_types', ['directory'], False)

    r2 = '<tool_call><function=Inspect><parameter><parameter>Type>layer-compute</parameter></function></tool_call>'
    assert ic._tool_action(r2) == ('inspect_types', ['layer-compute'], False)

    r3 = '<tool_call><function=Inspect><parameter><parameter=Type>layer-compute</parameter></function></tool_call>'
    assert ic._tool_action(r3) == ('inspect_types', ['layer-compute'], False)

    r4 = '<tool_call><function=invoke><parameter=get_inspect_types>["layer-compute", "telemetry"]</parameter></function></tool_call>'
    assert ic._tool_action(r4) == ('inspect_types', ['layer-compute', 'telemetry'], False)


def test_hydrate_small_chunked_docs_pre_reads_only_small_tier1_docs(tmp_path, monkeypatch):
    extracted = tmp_path / 'extracted_docs'
    extracted.mkdir()
    (extracted / 'small-doc.chunks.json').write_text(
        '{"doc_id": "cuda-op-profile", "char_count": 5308, "chunks": [{"chunk_id": "C1", "char_count": 5308}]}',
        encoding='utf-8',
    )
    (extracted / 'huge-doc.chunks.json').write_text(
        '{"doc_id": "huge-spec", "char_count": 90000, "chunks": [{"chunk_id": "C1", "char_count": 90000}]}',
        encoding='utf-8',
    )
    seen = []

    class _Proc:
        returncode = 0
        stdout = 'CHUNK C1 CONTENT'
        stderr = ''

    def fake_run_cli(args, *, onto):
        seen.append(args)
        return _Proc()

    monkeypatch.setattr(ic, '_run_cli', fake_run_cli)
    results = ic._hydrate_small_chunked_docs(tmp_path, tmp_path)
    assert len(results) == 1
    assert seen == [['read-doc', '--work-dir', str(tmp_path), 'cuda-op-profile', '--chunk=C1']]
    assert results[0][0]['ok'] is True
    assert results[0][1] == 'CHUNK C1 CONTENT'


def test_configured_max_rounds_reads_env_and_clamps(monkeypatch):
    monkeypatch.delenv('FACTORY_INTENT_MAX_ROUNDS', raising=False)
    assert ic.configured_max_rounds() == 3
    monkeypatch.setenv('FACTORY_INTENT_MAX_ROUNDS', '5')
    assert ic.configured_max_rounds() == 5
    monkeypatch.setenv('FACTORY_INTENT_MAX_ROUNDS', '99')
    assert ic.configured_max_rounds() == 10
    monkeypatch.setenv('FACTORY_INTENT_MAX_ROUNDS', '0')
    assert ic.configured_max_rounds() == 1
    monkeypatch.setenv('FACTORY_INTENT_MAX_ROUNDS', 'abc')
    assert ic.configured_max_rounds() == 3
