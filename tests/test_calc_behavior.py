"""pairwise-calculator-expression 深度行为测试。

与仓库自带的契约测试 ``tests/test_calc.py``（15 个 ``fn(1) is not None``）互补，
本文件按题面六条修复方针逐条验证：

1. 求值按优先级（1+2×3 == 7，朴素左到右 == 9）；
2. 等号按一次性（连按 = 幂等，不重放 lastOp）；
3. 输入按字符合法（白名单 + 单点规则，1..5 被拒而非变 1.5）；
4. 历史按表达式去重（规范化键 upsert + MRU，回填再保存不产生重复）；
5. 异常按提示阻断（8÷0 -> DIV_BY_ZERO + 中文提示，错误态阻断后续 =）；
6. 精度按显示约束（Decimal 求值 + 12 位有效数字/18 字符宽度，无 Inf/NaN/尾尘）。

另覆盖九个流水线入口的一致性、脏输入健壮性、HTML 产物与渲染器逐字一致。
纯标准库 + pytest。
"""

import json
import math
from pathlib import Path

import pytest

import web.calc as mod

REPO_ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = REPO_ROOT / "web" / "calculator.html"

ALL_ENTRIES = [
    "cal_precedence", "cal_equals_once", "cal_char_legal", "cal_history_dedupe",
    "cal_zero_guard", "cal_precision", "load_calc", "build_calc", "render_calc",
    "validate_calc", "metrics_calc", "audit_calc", "fallback_calc",
    "determinism_calc", "replay_calc",
]

SIX_DOMAIN = [
    "cal_precedence", "cal_equals_once", "cal_char_legal",
    "cal_history_dedupe", "cal_zero_guard", "cal_precision",
]


# --------------------------------------------------------------------------- #
# 0. 契约与信封
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("name", ALL_ENTRIES)
def test_every_entry_f1_returns_jsonable_ok_dict(name):
    r = getattr(mod, name)(1)
    assert isinstance(r, dict)
    assert r.get("ok") is True, (name, r)
    json.dumps(r, ensure_ascii=False)  # 不抛即 JSON 可序列化


def test_entry_wrappers_never_raise_on_garbage():
    garbage = [object(), [1, 2, 3], {"weird": object()}, 3.14, True, None]
    for name in ALL_ENTRIES:
        fn = getattr(mod, name)
        for g in garbage:
            r = fn(g) if name not in ("cal_precision",) else fn(g)
            assert isinstance(r, dict), (name, g, r)
            assert "ok" in r


# --------------------------------------------------------------------------- #
# 1. 求值按优先级
# --------------------------------------------------------------------------- #

def test_canonical_precedence_1_plus_2_times_3_is_7():
    r = mod.cal_precedence(1)
    assert r["all_pass"] is True
    assert r["fixed"]["result"] == "7"
    assert r["naive"]["result"] == "9"
    assert r["naive"]["bug_reproduced"] is True
    # 求值顺序证据：先归约 2×3=6，再 1+6=7
    assert [t["value"] for t in r["fixed"]["trace"]] == ["6", "7"]
    assert [t["op"] for t in r["fixed"]["trace"]] == ["*", "+"]


@pytest.mark.parametrize("expr,expected", [
    ("1+2×3", "7"),
    ("1+2*3", "7"),
    ("(1+2)×3", "9"),
    ("2+3×4-1", "13"),
    ("10÷2÷5", "1"),       # 同级除法左结合
    ("2×3+4×5", "26"),
    ("-2+3×4", "10"),      # 一元负号
    ("0.1+0.2", "0.3"),
    ("3+4×2÷(1-5)", "1"),
    ("((2+3)×(4+1))", "25"),
])
def test_precedence_expression_strings(expr, expected):
    r = mod.cal_precedence(expr)
    assert r["accepted"] is True
    assert r["display"] == expected, (expr, r.get("display"), r.get("error"))


def test_precedence_batch_list_payload():
    r = mod.cal_precedence(["1+2×3", "2×3", ""])
    assert r["mode"] == "batch"
    assert r["results"][0]["display"] == "7"
    assert r["results"][1]["display"] == "6"
    # 空表达式是领域错误而非入口崩溃
    assert r["results"][2]["accepted"] is False
    assert r["results"][2]["error"]["code"] == "EMPTY_EXPRESSION"


def test_parser_rejects_illegal_and_malformed():
    for expr, code in [("1..5", "MULTIPLE_DECIMAL_POINT"),
                       ("1+2a", "ILLEGAL_CHAR"),
                       ("2^3", "ILLEGAL_CHAR"),
                       ("1+", "UNEXPECTED_END"),
                       ("(1+2", "MISSING_PAREN"),
                       ("1)", "UNEXPECTED_TOKEN")]:
        v = mod.validate_expression(expr)
        assert v["valid"] is False, expr
        assert any(e["code"] == code for e in v["errors"]), (expr, v["errors"])


def test_naive_ltr_reproduces_original_bug():
    naive = mod.naive_evaluate_ltr("1+2×3")
    assert naive["display"] == "9"
    assert [s["screen"] for s in mod.naive_double_equal("2+3")] == ["5", "8", "11"]


# --------------------------------------------------------------------------- #
# 2. 等号按一次性
# --------------------------------------------------------------------------- #

def test_equals_once_canonical_scenario():
    r = mod.cal_equals_once(1)
    assert r["all_pass"] is True
    assert r["fixed"]["first_equal"]["display"] == "5"
    second = r["fixed"]["second_equal"]
    assert second["status"] == "idempotent"
    assert second["display"] == "5"
    assert second["repeat_applied"] is False
    assert second["history_added"] is False
    assert r["fixed"]["final_screen"] == "5"
    assert r["fixed"]["history_count"] == 1
    # 朴素实现连按越算越离谱
    assert [t["screen"] for t in r["naive"]["trace"]] == ["5", "8", "11"]


def test_equals_once_string_expression_double_press():
    r = mod.cal_equals_once("2+3")
    assert r["first"]["display"] == "5"
    assert r["second"]["status"] == "idempotent"
    assert r["second"]["display"] == "5"
    assert r["third"]["display"] == "5"
    assert r["one_shot_holds"] is True


def test_equals_after_result_operator_continue_still_works():
    calc = mod.Calculator()
    for ch in ["2", "+", "3"]:
        calc.input_digit(ch) if ch.isdigit() else calc.input_operator(ch)
    assert calc.press_equal()["display"] == "5"
    calc.input_operator("+")
    calc.input_digit("4")
    out = calc.press_equal()
    assert out["display"] == "9"
    assert out["status"] == "evaluated"


def test_third_equal_still_idempotent_and_no_extra_history():
    calc = mod.Calculator()
    calc.input_text("6×7")
    assert calc.press_equal()["display"] == "42"
    assert calc.press_equal()["status"] == "idempotent"
    assert calc.press_equal()["status"] == "idempotent"
    assert len(calc.history.records) == 1


# --------------------------------------------------------------------------- #
# 3. 输入按字符合法
# --------------------------------------------------------------------------- #

def test_char_legal_canonical_matrix():
    r = mod.cal_char_legal(1)
    assert r["all_pass"] is True
    by_text = {c["text"]: c for c in r["cases"]}
    assert by_text["1+2×3"]["pass"] is True
    assert by_text["1..5"]["pass"] is True
    assert by_text["1..5"]["codes"] == ["MULTIPLE_DECIMAL_POINT"]
    assert by_text["1+2×a"]["codes"] == ["ILLEGAL_CHAR"]
    assert by_text["2^3"]["codes"] == ["ILLEGAL_CHAR"]
    assert by_text["1@2"]["codes"] == ["ILLEGAL_CHAR"]


def test_char_gate_whitelist_and_positions():
    gate = mod.char_gate("1+2×a^3")
    assert gate["accepted"] is False
    chars = {(p["char"], p["code"]) for p in gate["problems"]}
    assert ("a", "ILLEGAL_CHAR") in chars
    assert ("^", "ILLEGAL_CHAR") in chars
    assert mod.char_gate(" 12.5 + (3×4)÷2 ")["accepted"] is True


def test_double_dot_never_reaches_parser_as_1_5():
    # 门禁层
    assert mod.char_gate("1..5")["accepted"] is False
    # 解析层直接拒绝，而不是 naive_dot_coerce 的静默改写
    with pytest.raises(mod.CalcError) as ei:
        mod.evaluate("1..5")
    assert ei.value.code == "MULTIPLE_DECIMAL_POINT"
    assert mod.naive_dot_coerce("1..5") == "1.5"  #  bug 对照证据


def test_keypad_second_dot_rejected_and_expression_stays_legal():
    calc = mod.Calculator()
    calc.input_digit("1")
    assert calc.input_dot()["accepted"] is True
    rej = calc.input_dot()
    assert rej["accepted"] is False
    assert rej["code"] == "MULTIPLE_DECIMAL_POINT"
    calc.input_digit("5")
    assert calc.expr == "1.5"
    assert calc.press_equal()["display"] == "1.5"


def test_operator_replacement_and_leading_sign():
    calc = mod.Calculator()
    calc.input_digit("1")
    calc.input_operator("+")
    calc.input_operator("×")          # 末尾运算符纠偏
    assert calc.expr == "1×"
    calc.input_digit("2")
    assert calc.press_equal()["display"] == "2"
    calc2 = mod.Calculator()
    assert calc2.input_operator("×")["accepted"] is False   # 空表达式不能以乘除开头
    assert calc2.input_operator("−")["accepted"] is True    # 允许前导一元负号


# --------------------------------------------------------------------------- #
# 4. 历史按表达式去重
# --------------------------------------------------------------------------- #

def test_history_dedupe_canonical():
    r = mod.cal_history_dedupe(1)
    assert r["all_pass"] is True
    fixed = r["fixed"]
    assert fixed["total_records"] == 3
    assert fixed["unique_expressions"] == 3
    assert fixed["dedup_hits"] == 2
    assert fixed["newest_first_keys"] == ["1+2*3+4", "2+3", "1+2*3"]
    # 朴素 append-only 留下 5 条、2 条重复冗余
    assert r["naive"]["total_records"] == 5
    assert r["naive"]["duplicate_extra"] == 2
    keys = [rec["key"] for rec in fixed["records"]]
    assert len(keys) == len(set(keys))


def test_history_store_upsert_moves_to_mru_and_keeps_id():
    store = mod.HistoryStore()
    a1 = store.add("1+2×3", "7")
    a2 = store.add("2+3", "5")
    a1b = store.add("1+2*3", "7")     # 同一规范化键
    assert a1b["action"] == "deduplicated"
    assert a1b["id"] == a1["id"]
    assert a1b["hit_count"] == 2
    assert [r["key"] for r in store.records] == ["2+3", "1+2*3"]  # 去重项置顶到末尾
    assert store.find("1+2×3")["id"] == a1["id"]


def test_history_pick_backfill_then_reedit_creates_new_expression():
    calc = mod.Calculator()
    calc.input_text("1+2×3")
    assert calc.press_equal()["display"] == "7"
    pick = calc.pick_history("1+2×3")
    assert pick["status"] == "picked"
    assert calc.expr == "1+2×3"       # 回填
    again = calc.press_equal()        # 原样再保存 -> 去重
    assert again["history_action"] == "deduplicated"
    assert len(calc.history.records) == 1
    # 继续编辑成不同表达式 -> 新增
    calc.pick_history("1+2×3")
    calc.input_operator("+")
    calc.input_digit("4")
    out = calc.press_equal()
    assert out["display"] == "11"
    assert out["history_action"] == "added"
    assert len(calc.history.records) == 2


def test_history_dedupe_sequence_payload():
    r = mod.cal_history_dedupe({"sequence": ["1+1", "1+1", "2×2"]})
    assert r["mode"] == "sequence"
    assert len(r["records"]) == 2
    assert r["unique_count"] == 2


# --------------------------------------------------------------------------- #
# 5. 异常按提示阻断
# --------------------------------------------------------------------------- #

def test_zero_guard_canonical():
    r = mod.cal_zero_guard(1)
    assert r["all_pass"] is True
    first = r["fixed"]["first_equal"]
    assert first["status"] == "error"
    assert first["code"] == "DIV_BY_ZERO"
    assert first["message"] == "除数不能为零"
    assert "除数不能为零" in r["fixed"]["screen_after_error"]
    second = r["fixed"]["second_equal"]
    assert second["status"] == "blocked"
    assert second["blocked"] is True
    assert second["history_added"] is False
    assert r["fixed"]["history_count_after_error"] == 0
    assert r["fixed"]["parenthesis_case"]["code"] == "DIV_BY_ZERO"
    assert r["fixed"]["zero_numerator_case"]["display"] == "0"
    assert r["naive"]["screen"] == "Infinity"


def test_divide_by_zero_variants_blocked():
    for expr in ["8÷0", "1/0", "5÷(2-2)", "10/(3-3)"]:
        calc = mod.Calculator()
        calc.input_text(expr)
        out = calc.press_equal()
        assert out["status"] == "error", expr
        assert out["code"] == "DIV_BY_ZERO", expr
        # 错误态下继续按 = 与运算符都被阻断
        assert calc.press_equal()["status"] == "blocked"
        op = calc.input_operator("+")
        assert op["accepted"] is False and op["code"] == "ERROR_STATE"
        # C 清除后恢复
        cleared = calc.press_clear()
        assert cleared["state"] == "input"
        assert calc.input_digit("1")["accepted"] is True


def test_evaluate_never_returns_infinity():
    with pytest.raises(mod.CalcError) as ei:
        mod.evaluate("1/0")
    assert ei.value.code == "DIV_BY_ZERO"
    with pytest.raises(mod.CalcError):
        mod.format_display(float("inf"))
    with pytest.raises(mod.CalcError):
        mod.format_display(mod.Decimal("nan"))


# --------------------------------------------------------------------------- #
# 6. 精度按显示约束
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("expr,expected", [
    ("0.1+0.2", "0.3"),
    ("1÷3", "0.333333333333"),
    ("2÷3", "0.666666666667"),
    ("1÷7", "0.142857142857"),
    ("10÷4", "2.5"),
    ("1÷8", "0.125"),
    ("999999999999×999999999999", "9.99999999998e+23"),
    ("0.00000000000001", "0.00000000000001"),
])
def test_precision_canonical_strings(expr, expected):
    rep = mod.evaluate_display(expr)
    assert rep["display"] == expected
    assert len(rep["display"]) <= mod.DISPLAY_MAX_WIDTH


def test_precision_canonical_report_and_fuzz():
    r = mod.cal_precision(1)
    assert r["all_pass"] is True
    assert r["summary"]["fuzz_violations"] == 0
    assert r["summary"]["fuzz_count"] == 200
    # 朴素 float 尾尘被对照记录
    dust = next(c for c in r["cases"] if c["expr"] == "0.1+0.2")
    assert dust["naive_float"] == "0.30000000000000004"


def test_formatter_width_fit_and_no_nonfinite():
    assert mod.format_display(mod.Decimal("1000000000000")) == "1000000000000"
    assert len(mod.format_display(mod.Decimal("123456789012345678901234567890.12"))) <= 18
    with pytest.raises(mod.CalcError):
        mod.format_display(mod.Decimal("Infinity"))


def test_precision_custom_constraints_dict():
    r = mod.cal_precision({"precision": 6, "display_width": 12})
    assert r["ok"] is True
    assert r["constraints"]["significant_digits"] == 6
    assert r["constraints"]["display_max_width"] == 12


# --------------------------------------------------------------------------- #
# 7. 流水线闭环
# --------------------------------------------------------------------------- #

def test_load_tolerates_all_payload_shapes():
    assert mod.load_calc(1)["config"]["precision_significant_digits"] == 12
    d = mod.load_calc({"seed": 5, "precision": 10,
                       "history": [{"expr": "1+1", "result": "2"}]})
    assert d["config"]["seed"] == 5
    assert d["config"]["precision_significant_digits"] == 10
    assert d["history_count"] == 1
    assert mod.load_calc('{"seed": 9}')["config"]["seed"] == 9
    assert mod.load_calc("[1,2,3]")["event_count"] == 3
    bad = mod.load_calc("not-json-{[")
    assert bad["source"] == "raw_text" and bad["raw_text"] == "not-json-{["
    assert mod.load_calc(object())["ok"] is True


def test_build_canonical_timeline():
    b = mod.build_calc(1)
    assert b["all_fixes_ok"] is True
    assert set(b["fixes"]) == set(mod.FIX_SLUGS)
    assert b["timeline_events"] == 44
    assert b["event_type_counts"] == {
        "backspace": 1, "clear": 4, "digit": 10, "dot": 2, "equals": 13,
        "history_pick": 3, "operator": 5, "text": 6,
    }
    assert b["summary"]["final_screen"] == "0.333333333333"
    assert b["summary"]["history_count"] == 6
    assert b["fingerprint"]


def test_validate_checklist_full_pass_and_rejects_bad():
    v = mod.validate_calc(1)
    assert v["valid"] is True
    assert v["passed_count"] == v["check_count"] == 10
    assert v["errors"] == []
    assert v["bad_config_rejected"] is True
    bad_cfg = mod.validate_config({"precision_significant_digits": 999})
    assert bad_cfg["valid"] is False
    assert mod.validate_config(mod.DEFAULT_CONFIG)["valid"] is True


def test_metrics_headline_numbers():
    m = mod.metrics_calc(1)
    assert m["all_requirements_met"] is True
    assert m["precedence_canonical_result"] == "7"
    assert m["precedence_naive_ltr_result"] == "9"
    assert m["equals_second_display"] == "5"
    assert m["naive_double_equal_trace"] == ["5", "8", "11"]
    assert m["history_fixed_count"] == 3
    assert m["history_naive_count"] == 5
    assert m["history_dedup_hits"] == 2
    assert m["zero_guard_prompt"] == "除数不能为零"
    assert m["zero_guard_second_status"] == "blocked"
    assert m["naive_zero_screen"] == "Infinity"
    assert m["precision_0_1_plus_0_2"] == "0.3"
    assert m["precision_1_div_3"] == "0.333333333333"
    assert m["precision_fuzz_violations"] == 0


def test_audit_six_checks_and_counts():
    a = mod.audit_calc(1)
    assert a["all_checks_passed"] is True
    assert a["failed"] == []
    assert len(a["checks"]) == 6
    assert [c["slug"] for c in a["checks"]] == mod.FIX_SLUGS
    assert all(c["pass"] for c in a["checks"])
    assert a["event_type_counts"]["equals"] == 13


def test_fallback_all_cases_safe():
    fb = mod.fallback_calc(1)
    assert fb["all_safe"] is True
    assert fb["passed_cases"] == fb["total_cases"]
    assert fb["all_errors_structured"] is True
    assert fb["total_cases"] >= 12


def test_determinism_double_run_identical():
    d = mod.determinism_calc(1)
    assert d["deterministic"] is True
    assert d["build_equal"] is True and d["metrics_equal"] is True
    # 直接双跑 build 的指纹一致
    assert mod._build_impl(1)["fingerprint"] == mod._build_impl(1)["fingerprint"]


def test_replay_canonical_matches_build_snapshot():
    rp = mod.replay_calc(1)
    assert rp["canonical"] is True
    assert rp["replayed_events"] == 44
    assert rp["ignored_events"] == 0
    assert rp["matches_built_snapshot"] is True
    assert rp["snapshot"]["screen"] == "0.333333333333"
    assert rp["snapshot"]["history_count"] == 6


def test_replay_custom_events_apply_and_ignore_unknown():
    rp = mod.replay_calc([
        {"type": "digit", "char": "7"},
        {"type": "operator", "op": "+"},
        {"type": "digit", "char": "2"},
        {"type": "equals"},
        {"type": "weird_unknown"},
        42,
    ])
    assert rp["canonical"] is False
    assert rp["snapshot"]["screen"] == "9"
    assert rp["ignored_events"] == 2   # weird_unknown + 非 dict 原始事件
    assert rp["matches_built_snapshot"] is None


def test_replay_dict_events_payload():
    rp = mod.replay_calc({"events": [{"type": "text", "text": "2×3"}, {"type": "equals"}]})
    assert rp["snapshot"]["screen"] == "6"


# --------------------------------------------------------------------------- #
# 8. HTML 产物
# --------------------------------------------------------------------------- #

def test_shipped_html_exists_and_renderer_matches_disk():
    assert HTML_PATH.exists()
    disk = HTML_PATH.read_text(encoding="utf-8")
    r = mod.render_calc(1)
    assert r["html"] == disk
    assert r["html_length"] == len(disk)
    assert r["all_mechanisms_present"] is True
    for key, present in r["contains"].items():
        assert present is True, key


def test_html_implements_all_six_fixes():
    html = HTML_PATH.read_text(encoding="utf-8")
    # 修复 1：递归下降优先级
    assert "parseTerm" in html and "parseExpression" in html
    assert "优先级" in html and "递归下降" in html
    # 修复 2：等号一次性
    assert "idempotent" in html and "一次性" in html
    # 修复 3：字符合法门禁
    assert "LEGAL_CHARS" in html and "MULTIPLE_DECIMAL_POINT" in html
    assert "PROMPT_ILLEGAL_CHAR" in html
    # 修复 4：历史去重
    assert "historyList" in html and "deduplicated" in html and "去重" in html
    # 修复 5：除零阻断
    assert "DIV_BY_ZERO" in html and "除数不能为零" in html
    # 修复 6：精度显示约束
    assert "formatDisplay" in html and "toPrecision" in html
    # 交互骨架
    assert 'data-action="equals"' in html
    assert 'id="exprInput"' in html and 'id="historyList"' in html
    assert "keydown" in html
    # 题面 canonical 用例以芯片形式可一键装载
    for demo in ["1+2×3", "2+3", "1..5", "8÷0", "0.1+0.2", "1÷3"]:
        assert f'data-demo="{demo}"' in html
    # 自包含：无外部 CDN / 外链脚本
    assert "<script src=" not in html
    assert "https://cdn" not in html


def test_render_layout_tree_has_core_nodes():
    r = mod.render_calc(1)
    ids = {n["id"] for n in mod._flatten_tree(r["layout_tree"])}
    for required in ["calculator-app", "exprInput", "display", "errorBar", "keypad",
                     "key-equals", "historyList", "clearHistory"]:
        assert required in ids, required
    assert r["layout_node_count"] >= 18


# --------------------------------------------------------------------------- #
# 9. 模块自身可冒烟运行
# --------------------------------------------------------------------------- #

def test_main_smoke_runs(capsys, monkeypatch):
    monkeypatch.setattr("sys.argv", ["calc.py"])
    mod.main()
    out = capsys.readouterr().out
    assert "smoke" in out
    assert "[OK ] cal_precedence" in out
    assert "1+2×3 -> 7" in out
    assert "10/10 checks" in out
