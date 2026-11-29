"""Fix Proof LLM part (llm/fix_patch.py): prompt, cache, ledger, budget, strict reply schema, retry message, cost plan.
No network: every call is a fake."""
import json

from repojudge.llm import client as llm_client
from repojudge.llm import fix_patch
from repojudge.llm.usage import Usage

CFG = llm_client.Config("anthropic", "http://fake", "claude-sonnet-5-5", "k")
PKT = dict(finding_id="file:0dc58104", title="TeamResource is a brain controller", kind="brain_controller",
           subject_file="src/web/TeamResource.java", subject_source="   1| package web;\n   2| class TeamResource {}",
           target_service_file="src/service/TeamService.java", target_service_source="   1| package service;",
           allowed_files=["src/web/TeamResource.java", "src/service/TeamService.java"], allowed_new_dir="src/service",
           bar=46.5, wmc=57, wmc_must_reach=46)
GOOD = {"summary": "Move updateTeam logic into TeamService.",
        "edits": [{"op": "replace_method", "file": "src/web/TeamResource.java", "method": "updateTeam", "start_line": 238,
                   "new_source": "public ResponseEntity<Team> updateTeam(@RequestBody Team t) { return null; }"},
                  {"op": "add_members", "file": "src/service/TeamService.java", "position": "methods",
                   "source": "public Team updateTeam(Team t) { return t; }"},
                  {"op": "add_imports", "file": "src/service/TeamService.java", "imports": ["java.util.List"]}],
        "moved": [{"from": "TeamResource.updateTeam", "to": "TeamService.updateTeam"}]}
U = {"input_tokens": 9000, "output_tokens": 3000}


def fake_call(calls):
    def call(cfg, system, user):
        calls.append(user)
        return GOOD, U
    return call


def test_default_call_passes_long_answer_options(monkeypatch):
    seen = {}
    monkeypatch.setattr(llm_client, "complete_text", lambda cfg, s, u, **kw: (seen.update(kw), ('{"edits": []}', {}))[1])
    fix_patch.default_call(CFG, "s", "u")
    assert seen == dict(max_tokens=32000, effort="medium", timeout=300)


def test_user_message_has_packet_json_and_numbered_sources():
    msg = fix_patch.build_user_message(PKT, None)
    assert '"wmc_must_reach":46' in msg and "subject_source" not in msg
    assert "Numbered source of src/web/TeamResource.java at commit B:\n   1| package web;" in msg
    assert "rejected" not in msg


def test_request_calls_once_then_serves_cache(tmp_path):
    calls, usage = [], Usage(cfg=CFG)
    reply, meta = fix_patch.request_edits(PKT, None, usage, tmp_path / "c", call=fake_call(calls))
    assert reply == GOOD and not meta["cache_hit"] and meta["error"] is None
    assert meta["usage"]["input_tokens"] == 9000 and meta["usage"]["usd"] > 0 and meta["model"] == "claude-sonnet-5-5"
    again, meta2 = fix_patch.request_edits(PKT, None, Usage(cfg=CFG), tmp_path / "c", call=lambda *a: 1 / 0)
    assert again == GOOD and meta2["cache_hit"] and meta2["prompt_sha"] == meta["prompt_sha"] and len(calls) == 1
    assert usage.calls == 1 and usage.rows[0]["finding"] == "file:0dc58104"


def test_cache_key_depends_on_model_and_corrupt_cache_is_a_miss(tmp_path):
    other = llm_client.Config("anthropic", "http://fake", "claude-haiku-5-5", "k")
    assert fix_patch.cache_key(CFG, "s", "u") != fix_patch.cache_key(other, "s", "u")
    user = fix_patch.build_user_message(PKT, None)
    cache = tmp_path / "c"
    cache.mkdir()
    (cache / f"{fix_patch.cache_key(CFG, fix_patch.SYSTEM, user)}.json").write_text("{trunc")
    calls = []
    reply, meta = fix_patch.request_edits(PKT, None, Usage(cfg=CFG), cache, call=fake_call(calls))
    assert reply == GOOD and len(calls) == 1 and not meta["cache_hit"]


def test_budget_stop_makes_no_call(tmp_path):
    usage = Usage(cfg=CFG, budget_usd=0.01)
    usage.add({"input_tokens": 10_000_000, "output_tokens": 0})
    calls = []
    reply, meta = fix_patch.request_edits(PKT, None, usage, tmp_path, call=fake_call(calls))
    assert reply is None and calls == [] and "budget" in meta["error"] and usage.budget_stopped


def test_no_key_and_dry_run_give_no_answer(tmp_path):
    reply, meta = fix_patch.request_edits(PKT, None, Usage(cfg=None, read_env=False), tmp_path, call=None)
    assert reply is None and meta["error"] == "LLM off (no key)"
    reply, meta = fix_patch.request_edits(PKT, None, Usage(cfg=CFG, dry_run=True), tmp_path, call=None)
    assert reply is None and "dry run" in meta["error"]


def test_api_error_is_none_with_billed_usage(tmp_path):
    def boom(cfg, s, u):
        raise llm_client.InvalidSampleError("invalid sample: cut at max_tokens (16000)", {"input_tokens": 5, "output_tokens": 16000})
    usage = Usage(cfg=CFG)
    reply, meta = fix_patch.request_edits(PKT, None, usage, tmp_path, call=boom)
    assert reply is None and "max_tokens" in meta["error"] and meta["usage"]["output_tokens"] == 16000
    assert usage.errors == 1 and usage.tokens_out == 16000 and not list(tmp_path.glob("*.json"))


def test_parse_good_reply():
    edits, summary, moved, errors = fix_patch.parse_edits(GOOD)
    assert errors == [] and len(edits) == 3 and summary.startswith("Move") and moved == GOOD["moved"]


def test_parse_schema_errors_drop_only_bad_edits():
    bad = dict(GOOD, extra=1, edits=[
        GOOD["edits"][0],
        {"op": "rewrite_file", "file": "x"},
        {"op": "replace_method", "file": "a.java", "method": "m", "start_line": True, "new_source": "void m() {}"},
        {"op": "replace_method", "file": "a.java", "method": "m", "start_line": 3, "new_source": "@GetMapping void m() {}"},
        {"op": "add_members", "file": "a.java", "position": "top", "source": "int x;"},
        {"op": "add_imports", "file": "a.java", "imports": ["java.util.List", "not valid!"]},
        {"op": "remove_imports", "file": "../etc/passwd", "imports": ["a.B"]},
        {"op": "delete_method", "file": "a.java", "method": "m", "start_line": 4, "why": "x"},
        {"op": "create_file", "file": "a.java"},
        "not an object"],
        moved=[{"from": "A.m"}], summary=3)
    edits, summary, moved, errors = fix_patch.parse_edits(bad)
    assert edits == [GOOD["edits"][0]] and summary == "" and moved == []
    text = "\n".join(errors)
    for needle in ("unknown top-level field 'extra'", "edit 1: unknown op 'rewrite_file'", "edit 2: start_line",
                   "edit 3: new_source must start at the signature", "edit 4: position", "edit 5: invalid import name",
                   "edit 6: file must be a repo-relative path", "edit 7: unknown field 'why'",
                   "edit 8: missing field 'source'", "edit 9: not an object", "moved 0", "summary must be a string"):
        assert needle in text, needle
    assert fix_patch.parse_edits(["x"])[3] == ["reply is not a JSON object"]
    assert fix_patch.parse_edits({"edits": "x"})[3] == ["edits must be a list"]


def test_retry_message_names_the_gate_and_previous_edits(tmp_path):
    gate = {"id": "G5", "name": "No new compile errors (JDT, source level)", "status": "failed",
            "summary": "2 new compile errors", "evidence": {"new_errors": [
                {"file": "TeamService.java", "line": 9, "message": f"Foo{i} cannot be resolved to a type"} for i in range(8)]}}
    fb = fix_patch.build_retry_feedback(GOOD["edits"], gate)
    assert fb["gate_id"] == "G5" and len(fb["evidence_lines"]) == 8
    msg = fix_patch.build_user_message(PKT, fb)
    assert "rejected by gate G5 No new compile errors (JDT, source level): 2 new compile errors" in msg
    assert "Foo0 cannot be resolved" in msg and "Foo7" in msg and '"method":"updateTeam"' in msg
    assert "Return a corrected complete edit set" in msg
    calls = []
    fix_patch.request_edits(PKT, None, Usage(cfg=CFG), tmp_path, call=fake_call(calls))
    fix_patch.request_edits(PKT, fb, Usage(cfg=CFG), tmp_path, call=fake_call(calls))
    assert len(calls) == 2 and "gate G5" in calls[1]          # a retry is a new prompt, never the first one's cache


def test_cost_plan_written_without_key(tmp_path):
    manifest = dict(finding_id="rule_divergence:1", kind="rule_divergence", fix="declare the dependency deterministically")
    plan = fix_patch.build_cost_plan([PKT, manifest], tmp_path, "claude-sonnet-5-5")
    saved = json.loads((tmp_path / "fix_proof_plan.json").read_text())
    assert saved["calls"] == 1 and saved["deterministic"] == ["rule_divergence:1"] and saved["est_tokens_out"] == 4000
    assert set(plan["est_usd"]) == {"claude-sonnet-5-5", "claude-haiku-5-5"}
    assert plan["est_usd"]["claude-sonnet-5-5"] > plan["est_usd"]["claude-haiku-5-5"] > 0
    p = saved["prompts"][0]
    assert p["prompt_sha"] == fix_patch.prompt_sha(fix_patch.build_system(PKT), p["user"]) and p["est_tokens_in"] > 100


# ---------------------------------------------------------------- llm/client.py long-answer options
class FakeResponse:
    def __init__(self, obj):
        self.data = json.dumps(obj).encode()

    def read(self):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def recording_opener(seen, reply):
    def opener(req, timeout):
        seen.append(dict(body=json.loads(req.data), timeout=timeout))
        return FakeResponse(reply)
    return opener


ANTHROPIC_OK = {"content": [{"type": "text", "text": json.dumps(GOOD)}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 3, "output_tokens": 4}}


def test_proxy_defaults_unchanged_and_overrides_threaded():
    seen = []
    llm_client.complete_json(CFG, "s", "u", opener=recording_opener(seen, ANTHROPIC_OK))
    llm_client.complete_json(CFG, "s", "u", opener=recording_opener(seen, ANTHROPIC_OK), max_tokens=16000,
                             effort="medium", timeout=240)
    assert seen[0]["body"]["max_tokens"] == 4096 and seen[0]["body"]["output_config"] == {"effort": "low"}
    assert seen[0]["timeout"] == 60
    assert seen[1]["body"]["max_tokens"] == 16000 and seen[1]["body"]["output_config"] == {"effort": "medium"}
    assert seen[1]["timeout"] == 240


def test_openai_format_overrides_and_cut_message():
    cfg = llm_client.Config("openai", "http://fake", "gpt-5-mini", "k")
    default = llm_client.build_request_body(cfg, "s", "u")
    assert default["max_tokens"] == 1024 and "reasoning_effort" not in default
    body = llm_client.build_request_body(cfg, "s", "u", max_tokens=16000, effort="medium")
    assert body["max_tokens"] == 16000 and body["reasoning_effort"] == "medium"
    cut = {"choices": [{"message": {"content": "{"}, "finish_reason": "length"}], "usage": {}}
    try:
        llm_client.complete_json(cfg, "s", "u", opener=recording_opener([], cut), max_tokens=16000)
    except llm_client.InvalidSampleError as e:
        assert "16000" in str(e)
    else:
        raise AssertionError("cut reply must be an invalid sample")


def test_direct_sdk_path_gets_overrides(monkeypatch):
    from types import SimpleNamespace
    calls = []
    reply = SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(GOOD))], stop_reason="end_turn",
                            stop_details=None, usage=SimpleNamespace(input_tokens=1, output_tokens=2))
    create = lambda **kw: (calls.append(kw), reply)[1]
    fake = SimpleNamespace(messages=SimpleNamespace(create=create), beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    monkeypatch.setattr(llm_client, "make_anthropic_client", lambda cfg: fake)
    cfg = llm_client.Config(llm_client.DIRECT, llm_client.DIRECT_URL, "claude-haiku-5-5", "k")
    llm_client.complete_json(cfg, "s", "u")
    llm_client.complete_json(cfg, "s", "u", max_tokens=16000, effort="medium", timeout=240)
    assert calls[0]["max_tokens"] == 4096 and calls[0]["output_config"] == {"effort": "low"} and "timeout" not in calls[0]
    assert calls[1]["max_tokens"] == 16000 and calls[1]["output_config"] == {"effort": "medium"} and calls[1]["timeout"] == 240


# ---------------------------------------------------------------- strategy- and language-aware prompts (all kinds)
TS_FILE = "packages/cli/src/agents/agent-chat.controller.ts"


def pkt(strategy, subject=TS_FILE, **kw):
    return dict(PKT, kind=kw.pop("kind", "brain_controller"), strategy=strategy, subject_file=subject, **kw)


def test_v1_brain_controller_prompt_is_unchanged():
    for p in (PKT, dict(PKT, strategy="move_method"), dict(PKT, strategy={"name": "move_method", "text": "x"})):
        assert fix_patch.build_system(p) == fix_patch.use_block_format(fix_patch.SYSTEM)
        assert fix_patch.read_max_tokens(p) == 32000 and "@@BLOCK n@@" in fix_patch.build_system(p)
    assert fix_patch.build_system(pkt("move_method", kind="god_class", subject="a/B.java")) != fix_patch.SYSTEM


def test_each_strategy_gets_its_block_core_rules_and_answer_budget():
    needles = dict(
        split_controller=("NEW controller classes", "class-level routing annotations", "@RequestMapping",
                          "injects ONLY the services", "Delete every moved endpoint"),
        extract_class=("NEW class", "one-line delegation", "fields only they use"),
        extract_interface=("exactly the methods / members the listed dependents use", "implements",
                           "change ONLY the listed dependents", "Never change behaviour"),
        split_module=("RE-EXPORT them from the old path", "keeps working unchanged"),
        declare_dependency=("manifest", "Never edit lock files"),
        move_method=("business logic", "must not import web or HTTP types"))
    for strategy, words in needles.items():
        for subject in ("src/web/TeamResource.java", TS_FILE):
            system = fix_patch.build_system(pkt(strategy, subject=subject, kind="god_class"))
            assert f"Strategy {strategy}" in system and "Rules (every patch is machine-checked" in system
            assert "allowed_new_files" in system and "success_criteria" in system
            for w in words:
                assert w in system, (strategy, w)
        big = strategy in ("split_controller", "extract_class", "extract_interface", "split_module")
        assert fix_patch.read_max_tokens(pkt(strategy)) == 32000 and big in (True, False)


def test_language_blocks_java_and_typescript():
    java = fix_patch.build_system(pkt("extract_class", subject="src/a/B.java"))
    ts = fix_patch.build_system(pkt("extract_class"))
    assert "Java / Spring" in java and "Eclipse JDT" in java and '"imports": ["a.b.Type"]' in java
    assert "TypeScript / Node.js" in ts and "tsc --noEmit" in ts and "import { X } from './x';" in ts
    assert '"module_end"' in ts and "@ts-ignore" in ts and '{"from": "./x", "name": "X"}' in ts
    assert fix_patch.read_language(dict(PKT, language="ts")) == "typescript"


def test_default_call_gets_large_budget_for_split_strategies(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(llm_client, "complete_text", lambda cfg, s, u, **kw: (seen.append((s, kw)), (json.dumps(GOOD), U))[1])
    fix_patch.request_edits(pkt("split_controller"), None, Usage(cfg=CFG), tmp_path)
    fix_patch.request_edits(PKT, None, Usage(cfg=CFG), tmp_path)
    assert seen[0][1] == dict(max_tokens=32000, effort="medium", timeout=300) and "split_controller" in seen[0][0]
    assert seen[1][1]["max_tokens"] == 32000 and seen[1][0] == fix_patch.build_system(PKT)


def test_related_sources_are_rendered_and_stripped_from_the_json():
    p = pkt("extract_interface", related=[{"file": "packages/cli/src/x.service.ts", "source": "   1| export class X {}",
                                           "role": "dependent"}])
    msg = fix_patch.build_user_message(p, None)
    assert "Numbered source of packages/cli/src/x.service.ts at commit B (related):\n   1| export class X {}" in msg
    assert '"related":[{"file":"packages/cli/src/x.service.ts","role":"dependent"}]' in msg
    assert "export class X" not in msg.split("\n\n")[1]
    assert fix_patch.list_related({"related": {"a.ts": " 1| a"}}) == [{"file": "a.ts", "source": " 1| a"}]


def test_parse_typescript_edits_full_statement_imports_and_new_shapes():
    reply = {"summary": "split", "edits": [
        {"op": "add_imports", "file": TS_FILE, "imports": ["import { X } from './x';", "import type { Y } from '@/y';",
                                                           "import * as z from 'zod';", "import './side-effect';",
                                                           "import D, { e } from \"d\"", "import {\n  A,\n  B,\n} from './ab';"]},
        {"op": "remove_imports", "file": TS_FILE, "imports": ["import { Old } from './old';", {"from": "./x"},
                                                              {"from": "./x", "name": "X"}]},
        {"op": "add_members", "file": TS_FILE, "position": "module_end", "source": "export { a } from './a';"},
        {"op": "add_members", "file": "src/A.java", "position": "methods", "class": "Inner", "source": "void m() {}"},
        {"op": "replace_method", "file": TS_FILE, "method": "AgentChatController.getThread", "start_line": 9,
         "new_source": "async getThread() { return 1; }"},
        {"op": "delete_method", "file": TS_FILE, "method": "get name", "start_line": 3},
        {"op": "delete_method", "file": "src/A.java", "method": "A::helper", "start_line": 3},
        {"op": "create_file", "file": "packages/cli/src/agents/agent-thread.controller.ts", "source": "export {};"}]}
    edits, _, _, errors = fix_patch.parse_edits(reply)
    assert errors == [] and len(edits) == 8
    bad = {"edits": [
        {"op": "add_imports", "file": TS_FILE, "imports": ["X from './x'"]},
        {"op": "add_imports", "file": TS_FILE, "imports": [{"from": "./x"}]},
        {"op": "add_imports", "file": "src/A.java", "imports": ["import { X } from './x';"]},
        {"op": "add_members", "file": "src/A.java", "position": "module_end", "source": "int x;"},
        {"op": "delete_method", "file": TS_FILE, "method": "not valid!", "start_line": 3}]}
    edits, _, _, errors = fix_patch.parse_edits(bad)
    text = "\n".join(errors)
    assert edits == [] and "edit 0: invalid import statement" in text and "edit 1: invalid import statement" in text
    assert "edit 2: invalid import name" in text and "edit 3: position" in text and "edit 4: method must be" in text


def test_cost_plan_names_strategy_system_and_larger_estimate(tmp_path):
    plan = fix_patch.build_cost_plan([PKT, pkt("split_module")], tmp_path, "claude-sonnet-5-5")
    v1, ts = plan["prompts"]
    assert "system" not in v1 and v1["est_tokens_out"] == 4000 and v1["strategy"] == "move_method"
    assert ts["strategy"] == "split_module" and ts["language"] == "typescript" and ts["est_tokens_out"] == 10000
    assert ts["prompt_sha"] == fix_patch.prompt_sha(ts["system"], ts["user"]) and plan["est_tokens_out"] == 14000


def test_parse_accepts_replace_class_header_and_extract_interface_names_it():
    good = {"summary": "s", "edits": [{"op": "replace_class_header", "file": "src/A.java", "class": "A",
                                       "new_header": "public class A implements AApi {"}]}
    edits, _, _, errors = fix_patch.parse_edits(good)
    assert errors == [] and len(edits) == 1
    bad = {"edits": [{"op": "replace_class_header", "file": "src/A.java", "class": 3, "new_header": ""},
                     {"op": "replace_class_header", "file": TS_FILE, "class": "A", "new_header": "@X class A {"},
                     {"op": "replace_class_header", "file": "src/A.java", "new_header": "class A {"}]}
    edits, _, _, errors = fix_patch.parse_edits(bad)
    text = "\n".join(errors)
    assert edits == [] and "class must be a class name" in text and "new_header must be a non-empty" in text
    assert "not an annotation" in text and "missing field 'class'" in text
    assert "replace_class_header" in fix_patch.build_system(pkt("extract_interface"))


# ---------------------------------------------------------------- reply text: blocks, tolerant JSON, raw reply kept
def test_reply_text_with_blocks_fences_and_preamble_is_read():
    text = ('Here are the edits:\n```json\n{"summary": "s", "edits": [{"op": "create_file", "file": "a/B.java", '
            '"source": "@@BLOCK 1@@"}]}\n```\n<<<BLOCK 1\nclass B { String s = "}\\"{"; }\nBLOCK 1>>>\n')
    reply = fix_patch.parse_reply_text(text)
    assert reply["edits"][0]["source"] == 'class B { String s = "}\\"{"; }'
    assert fix_patch.parse_reply_text('{"summary": "two\nlines", "edits": []}')["summary"] == "two\nlines"


def test_cut_off_reply_and_missing_block_are_named():
    for text, needle in (('{"summary": "s", "edits": [{"op"', "cut off"),
                         ('{"edits": [{"source": "@@BLOCK 1@@"}]}\n<<<BLOCK 1\nclass', "not closed"),
                         ('{"edits": [{"source": "@@BLOCK 2@@"}]}', "no <<<BLOCK 2")):
        try:
            fix_patch.parse_reply_text(text)
            raise AssertionError(text)
        except ValueError as e:
            assert needle in str(e)


def test_unreadable_reply_text_is_stored_next_to_the_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_client, "complete_text", lambda cfg, s, u, **kw: ("sorry, no json", U))
    reply, meta = fix_patch.request_edits(PKT, None, Usage(cfg=CFG), tmp_path)
    raw = list(tmp_path.glob("*.raw.txt"))
    assert reply is None and "not readable" in meta["error"] and meta["problem"] == "unreadable"
    assert len(raw) == 1 and raw[0].read_text() == "sorry, no json" and not list(tmp_path.glob("*.json"))


def test_no_answer_feedback_asks_for_concise_or_readable_edits():
    cut = fix_patch.render_retry_feedback(fix_patch.build_no_answer_feedback("truncated", "cut at max_tokens (32000)"))
    empty = fix_patch.render_retry_feedback(fix_patch.build_no_answer_feedback("no_edits", None, "cannot see bodies"))
    assert "Be concise" in cut and "cannot see bodies" in empty and "impossible:" in empty
