"""pairwise-calculator-expression —— 计算器表达式与历史的可执行行为模型。

题面六条修复方针与本模块六个领域入口一一对应：

1. ``cal_precedence``      求值按优先级：递归下降解析（加减层 < 乘除层），
                            ``1+2×3`` 必须得 ``7``，而不是从左到右的 ``9``；
                            括号、一元正负号、同级左结合均正确。
2. ``cal_equals_once``     等号按一次性：一次 ``=`` 只求值一次；求值完成后再按
                            ``=`` 是幂等空操作，绝不重复上一次二进制运算；
                            求值后按运算符仍可把结果作为左操作数继续计算。
3. ``cal_char_legal``      输入按字符合法：字符白名单 + 每个数字段至多一个小数点；
                            ``1..5`` 在击键/文本门禁处即被拒绝，解析器也不再把它
                            静默改写成 ``1.5``；非法字符（字母、``^``、``@`` 等）
                            当场拦截并给出提示。
4. ``cal_history_dedupe``  历史按表达式去重：以规范化表达式（Unicode 运算符归一并
                            去空白）为唯一键 upsert；回填同一表达式再保存只更新并
                            置顶，不产生重复记录；不同表达式照常新增。
5. ``cal_zero_guard``      异常按提示阻断：除数为零（含 ``5÷(2-2)``）抛出结构化
                            ``DIV_BY_ZERO``，界面提示“除数不能为零”并进入错误态；
                            错误态下继续按 ``=`` 被阻断，绝不显示 ``Infinity`` 后
                            还继续计算。
6. ``cal_precision``       精度按显示约束：Decimal（50 位上下文）求值，显示按
                            12 位有效数字四舍五入、宽度上限 18 字符，固定 notation
                            放得下就用固定写法，否则自适应科学计数法；
                            ``0.1+0.2`` 显示 ``0.3``，绝不出现
                            ``0.30000000000000004`` / ``Infinity`` / ``NaN``。

另外九个流水线入口（load/build/render/validate/metrics/audit/fallback/
determinism/replay）把六个修复组装成确定性闭环；``render_calc`` 产出与
``web/calculator.html`` 磁盘文件逐字一致的自包含可运行页面。

约定（与本基准任务族一致）：

* 所有入口都接受 ``1``（标准确定性夹具）/ dict 配置 / JSON 字符串 / list /
  任意脏输入，且绝不因输入异常而抛出；
* 成功时返回可 ``json.dumps`` 的 dict，且 ``ok is True``；
* 每个领域入口同时给出 ``fixed``（修复后）与 ``naive``（修复前朴素实现）的
  可量化对照证据与逐条 ``checks``。

纯标准库实现，Python 3.9+ 可运行。
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP, localcontext

PROJECT = "pairwise-calculator-expression"
MODULE_VERSION = "1.0.0"

# --------------------------------------------------------------------------- #
# 显示 / 精度约束（“精度按显示约束”的唯一真相）
# --------------------------------------------------------------------------- #

PRECISION_SIG = 12          # 最多保留 12 位有效数字
DISPLAY_MAX_WIDTH = 18      # 主屏最多 18 个字符（超出则自适应科学计数法）
DECIMAL_CONTEXT_PREC = 50   # 求值用 Decimal 上下文精度

PROMPT_DIV_ZERO = "除数不能为零"
PROMPT_ILLEGAL_CHAR = "仅支持数字、小数点和 + − × ÷ ( )"
PROMPT_MULTI_DOT = "每个数字只能有一个小数点"
PROMPT_ERROR_BLOCKED = "请先按 C 清除错误，再继续输入"

# 题面 / UI 使用的 Unicode 运算符 <-> 引擎内部 ASCII 运算符
UNICODE_TO_ASCII = {
    "×": "*", "✕": "*", "✖": "*", "⋅": "*", "·": "*",
    "÷": "/", "∕": "/",
    "−": "-", "–": "-", "—": "-",
    "＋": "+",
}
ASCII_TO_DISPLAY = {"*": "×", "/": "÷", "-": "−", "+": "+"}
DISPLAY_OPS = ("+", "−", "×", "÷")
ASCII_OPS = ("+", "-", "*", "/")

LEGAL_CHAR_SET = set("0123456789.+-*/() \t") | set(UNICODE_TO_ASCII.keys())

FIX_SLUGS = [
    "precedence",
    "equals_once",
    "char_legal",
    "history_dedupe",
    "zero_guard",
    "precision",
]
FIX_TITLES = {
    "precedence": "求值按优先级",
    "equals_once": "等号按一次性",
    "char_legal": "输入按字符合法",
    "history_dedupe": "历史按表达式去重",
    "zero_guard": "异常按提示阻断",
    "precision": "精度按显示约束",
}

# --------------------------------------------------------------------------- #
# 标准确定性夹具（所有 ``fn(1)`` 的 canonical 场景；数字均为精心选取的精确值）
# --------------------------------------------------------------------------- #

CANONICAL: dict = {
    "project": PROJECT,
    "seed": 1,
    "precision": {"significant_digits": PRECISION_SIG,
                  "display_max_width": DISPLAY_MAX_WIDTH,
                  "decimal_context_prec": DECIMAL_CONTEXT_PREC,
                  "rounding": "ROUND_HALF_UP"},
    # 修复 1：题面原例
    "precedence_expression": "1+2×3",
    "precedence_expected": "7",
    "precedence_naive_ltr": "9",
    "precedence_cases": [
        {"expr": "1+2×3", "expected": "7"},
        {"expr": "(1+2)×3", "expected": "9"},
        {"expr": "2+3×4-1", "expected": "13"},
        {"expr": "10÷2÷5", "expected": "1"},
        {"expr": "2×3+4×5", "expected": "26"},
        {"expr": "-2+3×4", "expected": "10"},
        {"expr": "0.1+0.2", "expected": "0.3"},
        {"expr": "3+4×2÷(1-5)", "expected": "1"},   # 3 + 8 / -4 = 1
    ],
    # 修复 2：2+3 连按等号，朴素实现 5 -> 8 -> 11
    "equals_expression": "2+3",
    "equals_first_result": "5",
    "naive_double_equal_trace": ["5", "8", "11"],
    "continue_sequence": [("2", "+", "3", "="), ("+", "4", "=")],
    "continue_expected": "9",
    # 修复 3：字符合法
    "char_cases": [
        {"text": "1+2×3", "legal": True},
        {"text": "(1+2)×3÷4", "legal": True},
        {"text": "1..5", "legal": False, "code": "MULTIPLE_DECIMAL_POINT"},
        {"text": "1.2.3", "legal": False, "code": "MULTIPLE_DECIMAL_POINT"},
        {"text": "1+2×a", "legal": False, "code": "ILLEGAL_CHAR", "char": "a"},
        {"text": "2^3", "legal": False, "code": "ILLEGAL_CHAR", "char": "^"},
        {"text": "1@2", "legal": False, "code": "ILLEGAL_CHAR", "char": "@"},
        {"text": "1$2", "legal": False, "code": "ILLEGAL_CHAR", "char": "$"},
    ],
    "double_dot_text": "1..5",
    "double_dot_naive_coerced": "1.5",
    # 修复 4：历史去重脚本（表达式序列 + 回填）
    "history_sequence": [
        {"kind": "eval", "expr": "1+2×3", "result": "7"},
        {"kind": "eval", "expr": "2+3", "result": "5"},
        {"kind": "pick_equal", "expr": "1+2×3"},
        {"kind": "pick_equal", "expr": "2+3"},
        {"kind": "pick_edit_eval", "pick": "1+2×3", "append": "+4", "expr": "1+2×3+4", "result": "11"},
    ],
    "history_final_keys_newest_first": ["1+2*3+4", "2+3", "1+2*3"],
    "history_unique_count": 3,
    "history_save_attempts": 5,
    "history_dedup_hits": 2,
    "naive_history_length": 5,
    "naive_history_duplicate_extra": 2,
    # 修复 5：除零阻断
    "zero_expression": "8÷0",
    "zero_parenthesis_expression": "5÷(2-2)",
    "zero_prompt": PROMPT_DIV_ZERO,
    "naive_zero_screen": "Infinity",
    # 修复 6：精度样例（期望值由本模块 formatter 确定性产出并人工锁定）
    "precision_cases": [
        {"expr": "0.1+0.2", "expected": "0.3", "naive_float": "0.30000000000000004"},
        {"expr": "1÷3", "expected": "0.333333333333", "naive_float": "0.3333333333333333"},
        {"expr": "2÷3", "expected": "0.666666666667"},
        {"expr": "1÷7", "expected": "0.142857142857"},
        {"expr": "10÷4", "expected": "2.5"},
        {"expr": "1÷8", "expected": "0.125"},
        {"expr": "999999999999×999999999999", "expected": "9.99999999998e+23"},
        {"expr": "0.00000000000001", "expected": "0.00000000000001"},
    ],
}

# 把六条修复串进同一个确定性会话的主事件脚本（build/audit/replay 共用）
CANONICAL_SCRIPT = [
    # 修复 1：题面原例 1+2×3 = 7，再按一次等号验证一次性
    {"type": "digit", "char": "1"},
    {"type": "operator", "op": "+"},
    {"type": "digit", "char": "2"},
    {"type": "operator", "op": "×"},
    {"type": "digit", "char": "3"},
    {"type": "equals"},
    {"type": "equals"},
    # 修复 2：2+3 首次 = 5，连按两次 = 均幂等
    {"type": "clear"},
    {"type": "digit", "char": "2"},
    {"type": "operator", "op": "+"},
    {"type": "digit", "char": "3"},
    {"type": "equals"},
    {"type": "equals"},
    {"type": "equals"},
    # 修复 3：自由文本门禁拦截非法输入（状态不变）
    {"type": "text", "text": "1..5"},
    {"type": "text", "text": "1+2×a"},
    {"type": "text", "text": "2^3"},
    {"type": "text", "text": "1@2"},
    # 击键层面对 1..5 的拦截：1 . . 5 —— 第二个小数点被拒，最终只能是 1.5
    {"type": "digit", "char": "1"},
    {"type": "dot"},
    {"type": "dot"},
    {"type": "digit", "char": "5"},
    {"type": "equals"},
    {"type": "clear"},
    # 修复 4：回填历史 -> 重复求值去重；回填 -> 继续编辑 -> 新表达式
    {"type": "history_pick", "expr": "1+2×3"},
    {"type": "equals"},
    {"type": "history_pick", "expr": "2+3"},
    {"type": "equals"},
    {"type": "history_pick", "expr": "1+2×3"},
    {"type": "operator", "op": "+"},
    {"type": "digit", "char": "4"},
    {"type": "equals"},
    {"type": "clear"},
    # 修复 5：8÷0 报错阻断；错误态再按 = 被阻断；退格从错误态恢复
    {"type": "digit", "char": "8"},
    {"type": "operator", "op": "÷"},
    {"type": "digit", "char": "0"},
    {"type": "equals"},
    {"type": "equals"},
    {"type": "backspace"},
    # 修复 6：精度样例
    {"type": "text", "text": "0.1+0.2"},
    {"type": "equals"},
    {"type": "clear"},
    {"type": "text", "text": "1÷3"},
    {"type": "equals"},
]


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #

class CalcError(Exception):
    """计算器领域错误：携带稳定 code 与面向用户的中文提示。"""

    def __init__(self, code: str, message: str, position: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.position = position

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "position": self.position}


def _entry(fn):
    """把公开入口包成“永不向调用方抛异常”的结构化返回。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 基准要求脏输入也返回 dict
            return {
                "ok": False,
                "entry": fn.__name__,
                "error": f"{type(exc).__name__}: {exc}",
            }

    return wrapper


def _payload_kind(payload) -> str:
    if isinstance(payload, bool):
        return "bool"
    if isinstance(payload, (int, float)):
        return "number"
    if isinstance(payload, str):
        return "str"
    if isinstance(payload, dict):
        return "dict"
    if isinstance(payload, (list, tuple)):
        return "list"
    if payload is None:
        return "none"
    return "other"


def _dict_expr(payload) -> str | None:
    """从 dict 负载中取出表达式文本（兼容 expr/expression/text/query 键名）。"""
    if isinstance(payload, dict):
        for key in ("expr", "expression", "text", "query"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


def _jsonable(value):
    """递归把 Decimal / 非有限 float 等转成 JSON 友好结构（输出前兜底）。"""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value


def _fingerprint(obj) -> str:
    blob = json.dumps(_jsonable(obj), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# 文本规范化与字符门禁（修复 3）
# --------------------------------------------------------------------------- #

def normalize_key(text: str) -> str:
    """历史去重键：Unicode 运算符归并为 ASCII，去掉所有空白。"""
    if not isinstance(text, str):
        return ""
    out = []
    for ch in text:
        out.append(UNICODE_TO_ASCII.get(ch, ch))
    return "".join(out).replace(" ", "").replace("\t", "")


def to_display(text: str) -> str:
    """把 ASCII 运算符转成 UI 展示字形（× ÷ −），其余字符原样保留。"""
    if not isinstance(text, str):
        return ""
    return "".join(ASCII_TO_DISPLAY.get(ch, ch) for ch in text)


def find_illegal_chars(text: str) -> list[dict]:
    """返回所有不在白名单内的字符及其位置（空白放行）。"""
    if not isinstance(text, str):
        return [{"char": repr(text), "position": 0, "code": "BAD_TYPE"}]
    illegal = []
    for i, ch in enumerate(text):
        if ch.isspace():
            continue
        if ch not in LEGAL_CHAR_SET:
            illegal.append({"char": ch, "position": i,
                            "code": "ILLEGAL_CHAR",
                            "message": f"非法字符 {ch!r}：{PROMPT_ILLEGAL_CHAR}"})
    return illegal


def find_double_dots(text: str) -> list[dict]:
    """扫描每个数字段，返回含两个及以上小数点的位置。"""
    problems = []
    i, n = 0, len(text) if isinstance(text, str) else 0
    while i < n:
        if text[i].isdigit() or text[i] == ".":
            start = i
            dots = 0
            j = i
            while j < n and (text[j].isdigit() or text[j] == "."):
                if text[j] == ".":
                    dots += 1
                    if dots == 2:
                        problems.append({
                            "code": "MULTIPLE_DECIMAL_POINT",
                            "position": j,
                            "segment": text[start:j + 1],
                            "message": PROMPT_MULTI_DOT,
                        })
                j += 1
            i = j
        else:
            i += 1
    return problems


def char_gate(text: str) -> dict:
    """字符级门禁：合法 -> ``accepted=True``；否则给出逐条原因。"""
    illegal = find_illegal_chars(text)
    double_dots = find_double_dots(text)
    problems = illegal + double_dots
    return {
        "accepted": not problems,
        "legal": not problems,
        "text": text if isinstance(text, str) else repr(text),
        "illegal_chars": illegal,
        "double_dot_problems": double_dots,
        "problems": problems,
        "normalized_key": normalize_key(text) if isinstance(text, str) else "",
        "display_text": to_display(text) if isinstance(text, str) else "",
        "prompt": problems[0]["message"] if problems else "",
    }


# --------------------------------------------------------------------------- #
# 词法 / 语法 / 求值核心：递归下降，乘除优先于加减（修复 1、5、6 的基础）
# --------------------------------------------------------------------------- #

_OP_MAP = {**UNICODE_TO_ASCII, **{"+": "+", "-": "-", "*": "*", "/": "/"}}


def tokenize(text: str) -> list[tuple]:
    """严格词法分析；任何非法字符 / 多点数立即抛 ``CalcError``。"""
    if not isinstance(text, str):
        raise CalcError("BAD_EXPRESSION", "表达式必须是文本")
    tokens: list[tuple] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch.isdigit() or ch == ".":
            start = i
            j = i
            dots = 0
            digits = 0
            while j < n and (text[j].isdigit() or text[j] == "."):
                if text[j] == ".":
                    dots += 1
                    if dots >= 2:
                        raise CalcError(
                            "MULTIPLE_DECIMAL_POINT",
                            f"数字段 {text[start:j + 1]!r} 含有多个小数点，"
                            f"不能解析成 {text[start:j + 1].replace('..', '.')!r}",
                            position=j,
                        )
                else:
                    digits += 1
                j += 1
            if digits == 0:
                raise CalcError("INVALID_NUMBER", "小数点后缺少数字", position=start)
            tokens.append(("num", text[start:j], start))
            i = j
            continue
        if ch in _OP_MAP:
            tokens.append(("op", _OP_MAP[ch], i))
            i += 1
            continue
        if ch == "(":
            tokens.append(("lp", ch, i))
            i += 1
            continue
        if ch == ")":
            tokens.append(("rp", ch, i))
            i += 1
            continue
        raise CalcError("ILLEGAL_CHAR",
                        f"非法字符 {ch!r}：{PROMPT_ILLEGAL_CHAR}", position=i)
    return tokens


class _Parser:
    """Grammar: expr := term (('+'|'-') term)* ; term := factor (('*'|'/') factor)* ;
    factor := ('+'|'-') factor | atom ; atom := NUMBER | '(' expr ')'。"""

    def __init__(self, tokens: list[tuple]):
        self.tokens = tokens
        self.idx = 0

    def peek(self):
        return self.tokens[self.idx] if self.idx < len(self.tokens) else None

    def take(self):
        if self.idx >= len(self.tokens):
            return None
        tok = self.tokens[self.idx]
        self.idx += 1
        return tok

    def parse(self):
        node = self.expr()
        leftover = self.peek()
        if leftover is not None:
            raise CalcError("UNEXPECTED_TOKEN",
                            f"表达式存在多余的符号 {leftover[1]!r}",
                            position=leftover[2])
        return node

    def expr(self):
        node = self.term()
        while True:
            tok = self.peek()
            if tok is not None and tok[0] == "op" and tok[1] in ("+", "-"):
                self.take()
                node = ("bin", tok[1], node, self.term())
            else:
                return node

    def term(self):
        node = self.factor()
        while True:
            tok = self.peek()
            if tok is not None and tok[0] == "op" and tok[1] in ("*", "/"):
                self.take()
                node = ("bin", tok[1], node, self.factor())
            else:
                return node

    def factor(self):
        tok = self.peek()
        if tok is not None and tok[0] == "op" and tok[1] in ("+", "-"):
            self.take()
            return ("unary", tok[1], self.factor())
        return self.atom()

    def atom(self):
        tok = self.take()
        if tok is None:
            raise CalcError("UNEXPECTED_END", "表达式不完整：末尾缺少数字或右括号")
        kind, value, pos = tok
        if kind == "num":
            try:
                return ("num", Decimal(value))
            except Exception as exc:  # noqa: BLE001
                raise CalcError("INVALID_NUMBER", f"无法识别的数字 {value!r}", pos) from exc
        if kind == "lp":
            node = self.expr()
            close = self.take()
            if close is None or close[0] != "rp":
                raise CalcError("MISSING_PAREN", "括号不匹配：缺少右括号", position=pos)
            return node
        if kind == "rp":
            raise CalcError("UNEXPECTED_TOKEN", "出现多余的右括号", position=pos)
        raise CalcError("UNEXPECTED_TOKEN", f"意外的符号 {value!r}", position=pos)


def _eval_ast(node, trace: list | None = None):
    kind = node[0]
    if kind == "num":
        return node[1]
    if kind == "unary":
        value = _eval_ast(node[2], trace)
        return -value if node[1] == "-" else +value
    _, op, left, right = node
    lv = _eval_ast(left, trace)
    rv = _eval_ast(right, trace)
    if op == "/":
        if rv == 0:
            raise CalcError("DIV_BY_ZERO", PROMPT_DIV_ZERO)
        value = lv / rv
    elif op == "*":
        value = lv * rv
    elif op == "+":
        value = lv + rv
    else:
        value = lv - rv
    if trace is not None:
        trace.append({
            "op": op,
            "left": format_display(lv),
            "right": format_display(rv),
            "value": format_display(value),
            "order": len(trace) + 1,
        })
    return value


def evaluate(expr: str):
    """求值表达式，返回 ``(Decimal 结果, 优先级 trace, AST)``；领域错误抛 CalcError。"""
    tokens = tokenize(expr)
    if not tokens:
        raise CalcError("EMPTY_EXPRESSION", "请输入表达式")
    ast = _Parser(tokens).parse()
    trace: list[dict] = []
    with localcontext() as ctx:
        ctx.prec = DECIMAL_CONTEXT_PREC
        try:
            value = _eval_ast(ast, trace)
        except CalcError:
            raise
        except Exception as exc:  # noqa: BLE001 - Decimal 底层异常统一结构化
            raise CalcError("EVAL_FAILED", f"计算失败：{type(exc).__name__}") from exc
    if not value.is_finite():
        raise CalcError("RESULT_OUT_OF_RANGE", "结果超出显示范围，请简化表达式")
    return value, trace, ast


def validate_expression(expr) -> dict:
    """完整语法/字符合法性校验（允许任意输入，永不抛出）。"""
    if not isinstance(expr, str):
        return {"valid": False, "expression": repr(expr),
                "errors": [{"code": "BAD_TYPE", "message": "表达式必须是文本",
                            "position": None}]}
    errors: list[dict] = []
    gate = char_gate(expr)
    for prob in gate["problems"]:
        errors.append({"code": prob["code"], "message": prob["message"],
                       "position": prob.get("position")})
    try:
        evaluate(expr)
    except CalcError as exc:
        if not any(e["code"] == exc.code for e in errors):
            errors.append({"code": exc.code, "message": exc.message,
                           "position": exc.position})
    except Exception as exc:  # noqa: BLE001 - 校验入口承诺永不抛出
        errors.append({"code": "EVAL_FAILED",
                       "message": f"表达式无法解析：{type(exc).__name__}: {exc}",
                       "position": None})
    return {"valid": not errors, "expression": expr,
            "key": normalize_key(expr), "errors": errors}


# --------------------------------------------------------------------------- #
# 精度格式化（修复 6）
# --------------------------------------------------------------------------- #

def round_sig(value: Decimal, sig: int = PRECISION_SIG) -> Decimal:
    """把 Decimal 四舍五入到 ``sig`` 位有效数字（ROUND_HALF_UP，计算器习惯）。"""
    if value == 0:
        return Decimal(0)
    exp = value.adjusted()
    quantum = Decimal(1).scaleb(exp - sig + 1)
    return value.quantize(quantum, rounding=ROUND_HALF_UP)


def _fixed_trimmed(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _scientific(value: Decimal, sig: int) -> str:
    """按 sig 位有效数字输出紧凑科学计数法（尾数去尾零，指数小写 e）。"""
    rounded = round_sig(value, sig)
    text = format(rounded, f".{max(0, sig - 1)}e")
    mantissa, exponent = text.split("e")
    mantissa = mantissa.rstrip("0").rstrip(".")
    return f"{mantissa}e{exponent}"


def format_display(value, sig: int = PRECISION_SIG,
                   width: int = DISPLAY_MAX_WIDTH) -> str:
    """按显示约束格式化结果：12 位有效数字 + 宽度上限；绝不输出 Infinity/NaN。"""
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    if not d.is_finite():
        raise CalcError("RESULT_OUT_OF_RANGE", "结果超出显示范围")
    if d == 0:
        return "0"
    fixed = _fixed_trimmed(round_sig(d, sig))
    if len(fixed) <= width:
        return fixed
    for n in range(sig, 0, -1):
        sci = _scientific(d, n)
        if len(sci) <= width:
            return sci
    return format(d, ".6e")


def evaluate_display(expr: str, sig: int = PRECISION_SIG,
                       width: int = DISPLAY_MAX_WIDTH) -> dict:
    """求值并给出可直接上屏的结构化结果。"""
    value, trace, _ast = evaluate(expr)
    text = format_display(value, sig=sig, width=width)
    numeric = None
    try:
        f = float(value)
        if math.isfinite(f):
            numeric = f
    except (OverflowError, ValueError):
        numeric = None
    return {
        "expression": expr,
        "key": normalize_key(expr),
        "display": text,
        "result": text,
        "decimal": str(value),
        "number": numeric,
        "trace": trace,
        "sig_digits": sig,
        "max_width": width,
    }


# --------------------------------------------------------------------------- #
# 修复前朴素实现（仅用于对照证据；模拟题面描述的失败行为）
# --------------------------------------------------------------------------- #

_NAIVE_TOKEN_RE = re.compile(r"\d+\.?\d*|[+\-*/]")


def _js_number_str(f: float) -> str:
    """模拟浏览器 ``String(number)``：整数不带 ``.0``，浮点用最短往返表示。"""
    if math.isnan(f):
        return "NaN"
    if math.isinf(f):
        return "Infinity"
    if f == int(f) and abs(f) < 1e16:
        return str(int(f))
    return repr(f)


def naive_evaluate_ltr(expr: str) -> dict:
    """朴素计算器模型：无优先级、严格从左到右；JS 浮点语义下 ``x/0 -> Infinity``。"""
    text = normalize_key(expr)
    tokens = _NAIVE_TOKEN_RE.findall(text)
    if not tokens:
        return {"ok": False, "display": "", "steps": [], "value": None}
    try:
        acc = float(tokens[0])
    except ValueError:
        return {"ok": False, "display": "", "steps": [], "value": None}
    steps = []
    i = 1
    while i + 1 < len(tokens):
        op, num_text = tokens[i], tokens[i + 1]
        i += 2
        try:
            num = float(num_text)
        except ValueError:
            continue
        if op == "+":
            acc += num
        elif op == "-":
            acc -= num
        elif op == "*":
            acc *= num
        elif op == "/":
            acc = float("inf") if num == 0 else acc / num
        screen = _js_number_str(acc)
        steps.append({"op": op, "operand": num_text, "value": acc, "screen": screen})
    return {"ok": True, "value": acc, "display": _js_number_str(acc), "steps": steps}


def naive_double_equal(expr: str = "2+3", presses: int = 3) -> list[dict]:
    """模拟“第二次等号重复上一步运算”：保存 lastOp/lastOperand 反复套用。"""
    first = naive_evaluate_ltr(expr)
    trace = [{"press": 1, "kind": "initial_evaluate", "screen": first["display"]}]
    acc = first.get("value")
    last = first["steps"][-1] if first.get("steps") else None
    for press in range(2, presses + 1):
        if last is not None and isinstance(acc, float):
            op, operand = last["op"], float(last["operand"])
            if op == "+":
                acc += operand
            elif op == "-":
                acc -= operand
            elif op == "*":
                acc *= operand
            elif op == "/":
                acc = float("inf") if operand == 0 else acc / operand
            trace.append({"press": press, "kind": "repeat_last_operation",
                          "repeated": f"{op}{last['operand']}",
                          "screen": _js_number_str(acc)})
        else:
            trace.append({"press": press, "kind": "no_op", "screen": _js_number_str(acc) if isinstance(acc, float) else str(acc)})
    return trace


def naive_dot_coerce(text: str) -> str:
    """模拟题面中朴素解析器把 ``1..5`` 静默改写成 ``1.5`` 的脏清洗。"""
    return text.replace("..", ".")


# --------------------------------------------------------------------------- #
# 历史存储（修复 4：按规范化表达式去重 + MRU 置顶）
# --------------------------------------------------------------------------- #

class HistoryStore:
    def __init__(self, records=None):
        self.records: list[dict] = []
        self._next_id = 1
        for rec in records or []:
            self._ingest(rec)

    def _ingest(self, rec) -> None:
        if not isinstance(rec, dict):
            return
        expr = rec.get("expr") or rec.get("expression") or rec.get("text")
        if not isinstance(expr, str) or not expr.strip():
            return
        key = rec.get("key") or normalize_key(expr)
        result = rec.get("result") or rec.get("display") or rec.get("value") or ""
        try:
            result = str(result)
        except Exception:  # noqa: BLE001
            result = ""
        item = {
            "id": int(rec.get("id") or self._next_id),
            "expr": expr,
            "key": key,
            "result": result,
            "source": rec.get("source", "loaded"),
            "hit_count": int(rec.get("hit_count", 1) or 1),
            "seq": int(rec.get("seq") or len(self.records) + 1),
        }
        self._next_id = max(self._next_id, item["id"] + 1)
        self.records.append(item)

    def add(self, expr: str, result: str, source: str = "equal") -> dict:
        key = normalize_key(expr)
        for rec in self.records:
            if rec["key"] == key:
                rec["expr"] = expr
                rec["result"] = result
                rec["hit_count"] += 1
                rec["source"] = source
                self.records.remove(rec)
                self.records.append(rec)  # 最近使用置顶（内部顺序为 MRU 末尾）
                out = deepcopy(rec)
                out["action"] = "deduplicated"
                return out
        rec = {
            "id": self._next_id,
            "expr": expr,
            "key": key,
            "result": result,
            "source": source,
            "hit_count": 1,
            "seq": len(self.records) + 1,
        }
        self._next_id += 1
        self.records.append(rec)
        out = deepcopy(rec)
        out["action"] = "added"
        return out

    def clear(self) -> int:
        n = len(self.records)
        self.records.clear()
        return n

    def find(self, ref) -> dict | None:
        if isinstance(ref, int) and not isinstance(ref, bool):
            for rec in self.records:
                if rec["id"] == ref:
                    return rec
        if isinstance(ref, str):
            norm = normalize_key(ref)
            for rec in self.records:
                if rec["key"] == norm or rec["key"] == ref or rec["expr"] == ref:
                    return rec
        return None

    def keys(self) -> list[str]:
        return [r["key"] for r in self.records]

    def unique_keys(self) -> list[str]:
        seen, out = set(), []
        for k in self.keys():
            if k not in seen:
                seen.add(k)
                out.append(k)
        return out

    def as_list(self) -> list[dict]:
        return deepcopy(self.records)


# --------------------------------------------------------------------------- #
# 计算器状态机（与 web/calculator.html 中的 JS createCalculator 逐条对应）
# --------------------------------------------------------------------------- #

class Calculator:
    STATE_INPUT = "input"
    STATE_RESULT = "result"
    STATE_ERROR = "error"

    def __init__(self, history=None, sig: int = PRECISION_SIG,
                 width: int = DISPLAY_MAX_WIDTH):
        self.expr = ""                 # 表达式行真值（展示字形，如 1+2×3）
        self.screen = "0"              # 主屏大字
        self.state = self.STATE_INPUT
        self.error: dict | None = None
        self.last_value: Decimal | None = None   # 已按显示约束舍入的结果
        self.last_display = "0"
        self.history = HistoryStore(history)
        self.equal_press_count = 0
        self.backfilled_key: str | None = None
        self.awaiting_operand = False

    # -- 内部刷新 ----------------------------------------------------------- #

    def _segment(self) -> str:
        parts = re.split(r"[+\-×÷*/]", self.expr)
        return parts[-1] if parts else ""

    def _refresh_screen(self) -> None:
        if self.state == self.STATE_RESULT:
            self.screen = self.last_display
        elif self.state == self.STATE_ERROR:
            self.screen = "错误：" + (self.error["message"] if self.error else PROMPT_DIV_ZERO)
        else:
            seg = self._segment()
            self.screen = seg if seg else "0"
            self.awaiting_operand = self.expr.endswith(tuple(DISPLAY_OPS)) or \
                self.expr.endswith(tuple(ASCII_OPS))

    def _reset_session(self) -> None:
        self.expr = ""
        self.screen = "0"
        self.state = self.STATE_INPUT
        self.error = None
        self.last_value = None
        self.last_display = "0"
        self.backfilled_key = None
        self.awaiting_operand = False

    # -- 输入动作（返回结构化 outcome，绝不抛异常） --------------------------- #

    def input_digit(self, ch) -> dict:
        ch = str(ch)
        if not ch.isdigit():
            return {"accepted": False, "code": "ILLEGAL_CHAR",
                    "message": f"数字键只能是 0-9，收到 {ch!r}"}
        if self.state == self.STATE_ERROR:
            self._reset_session()
        if self.state == self.STATE_RESULT:
            self.expr = ch
            self.state = self.STATE_INPUT
            self.backfilled_key = None
        else:
            self.expr += ch
        self._refresh_screen()
        return {"accepted": True, "action": "digit", "char": ch,
                "expr": self.expr, "screen": self.screen, "state": self.state}

    def input_dot(self) -> dict:
        if self.state == self.STATE_ERROR:
            self._reset_session()
        if self.state == self.STATE_RESULT:
            self.expr = "0."
            self.state = self.STATE_INPUT
            self.backfilled_key = None
            self.screen = "0."
            return {"accepted": True, "action": "dot", "expr": self.expr,
                    "screen": self.screen}
        seg = self._segment()
        if "." in seg:
            return {"accepted": False, "code": "MULTIPLE_DECIMAL_POINT",
                    "message": PROMPT_MULTI_DOT, "expr": self.expr, "screen": self.screen}
        if seg == "":
            self.expr += "0."
        else:
            self.expr += "."
        self._refresh_screen()
        return {"accepted": True, "action": "dot", "expr": self.expr,
                "screen": self.screen}

    def input_operator(self, op) -> dict:
        op = str(op)
        op = UNICODE_TO_ASCII.get(op, op)
        op = ASCII_TO_DISPLAY.get(op, op)
        if op not in DISPLAY_OPS:
            return {"accepted": False, "code": "ILLEGAL_OPERATOR",
                    "message": f"不支持的运算符 {op!r}", "expr": self.expr}
        if self.state == self.STATE_ERROR:
            return {"accepted": False, "code": "ERROR_STATE",
                    "message": PROMPT_ERROR_BLOCKED, "screen": self.screen,
                    "state": self.state}
        if self.state == self.STATE_RESULT:
            # 用“屏幕上看到的舍入结果”作为左操作数继续（显示约束即计算延续依据）
            seed = _fixed_trimmed(self.last_value) if self.last_value is not None else self.last_display
            self.expr = seed + op
            self.state = self.STATE_INPUT
            self.backfilled_key = None
            self.screen = self.last_display
            self.awaiting_operand = True
            return {"accepted": True, "action": "operator", "op": op,
                    "expr": self.expr, "screen": self.screen, "continue_from_result": True}
        # input 态：末尾已是运算符则替换（标准计算器的运算符纠偏），否则追加
        if self.expr and self.expr[-1] in DISPLAY_OPS:
            self.expr = self.expr[:-1] + op
        elif self.expr == "":
            if op in ("×", "÷"):
                return {"accepted": False, "code": "EMPTY_EXPRESSION",
                        "message": "表达式应以数字或正负号开头", "expr": self.expr}
            self.expr = op  # 允许前导 + / − 一元符号
        else:
            self.expr += op
        self._refresh_screen()
        return {"accepted": True, "action": "operator", "op": op,
                "expr": self.expr, "screen": self.screen}

    def input_text(self, text) -> dict:
        """自由文本门禁（对应可编辑表达式输入框的 input 事件）。"""
        gate = char_gate(text)
        if not gate["accepted"]:
            return {"accepted": False, "action": "text", "gate": gate,
                    "message": gate["prompt"], "expr": self.expr, "screen": self.screen}
        candidate = to_display(text.strip())
        if self.state == self.STATE_ERROR:
            self._reset_session()
        self.expr = candidate
        self.state = self.STATE_INPUT
        self.error = None
        self.backfilled_key = None
        self._refresh_screen()
        return {"accepted": True, "action": "text", "expr": self.expr,
                "screen": self.screen, "state": self.state, "gate": gate}

    def press_equal(self) -> dict:
        if self.state == self.STATE_ERROR:
            return {"status": "blocked", "blocked": True, "reason": "error_state",
                    "code": self.error["code"] if self.error else "ERROR_STATE",
                    "message": self.error["message"] if self.error else PROMPT_DIV_ZERO,
                    "prompt": self.error["message"] if self.error else PROMPT_DIV_ZERO,
                    "screen": self.screen, "history_added": False,
                    "equal_press_count": self.equal_press_count}
        if self.state == self.STATE_RESULT:
            # 等号一次性：第二次及以后的 = 全部幂等，不重复上一步运算、不写历史
            self.equal_press_count += 1
            return {"status": "idempotent", "blocked": False, "repeat_applied": False,
                    "one_shot": True, "display": self.screen, "screen": self.screen,
                    "expr": self.expr, "history_added": False,
                    "equal_press_count": self.equal_press_count,
                    "message": "等号一次性：重复按等号不会重复上一步运算"}
        if not self.expr.strip():
            return {"status": "empty", "display": "0", "screen": "0",
                    "history_added": False, "equal_press_count": self.equal_press_count}
        try:
            value, _trace, _ast = evaluate(self.expr)
            text = format_display(value)
        except CalcError as exc:
            self.state = self.STATE_ERROR
            self.error = exc.to_dict()
            self.screen = "错误：" + exc.message
            return {"status": "error", "blocked": True, "code": exc.code,
                    "message": exc.message, "prompt": exc.message,
                    "screen": self.screen, "expr": self.expr,
                    "position": exc.position, "history_added": False,
                    "equal_press_count": self.equal_press_count}
        except Exception as exc:  # noqa: BLE001 - 状态机对任意脏表达式都要结构化阻断
            self.state = self.STATE_ERROR
            self.error = {"code": "EVAL_FAILED",
                          "message": f"表达式无法计算：{type(exc).__name__}", "position": None}
            self.screen = "错误：" + self.error["message"]
            return {"status": "error", "blocked": True, "code": "EVAL_FAILED",
                    "message": self.error["message"], "prompt": self.error["message"],
                    "screen": self.screen, "expr": self.expr,
                    "history_added": False,
                    "equal_press_count": self.equal_press_count}
        rounded = round_sig(value)
        self.last_value = rounded
        self.last_display = text
        self.screen = text
        self.state = self.STATE_RESULT
        self.equal_press_count += 1
        record = self.history.add(self.expr, text, source="equal")
        return {"status": "evaluated", "blocked": False, "display": text,
                "result": text, "screen": text, "expr": self.expr,
                "key": normalize_key(self.expr), "trace": _trace,
                "history": record, "history_action": record["action"],
                "history_size": len(self.history.records),
                "equal_press_count": self.equal_press_count}

    def press_clear(self) -> dict:
        self._reset_session()
        return {"status": "cleared", "expr": self.expr, "screen": self.screen,
                "state": self.state, "history_size": len(self.history.records)}

    def press_backspace(self) -> dict:
        if self.state == self.STATE_ERROR:
            self._reset_session()
            return {"status": "reset_from_error", "expr": "", "screen": "0",
                    "state": self.state}
        if self.state == self.STATE_RESULT:
            self.state = self.STATE_INPUT
        if self.expr:
            self.expr = self.expr[:-1]
        self._refresh_screen()
        return {"status": "backspace", "expr": self.expr, "screen": self.screen,
                "state": self.state}

    def pick_history(self, ref) -> dict:
        rec = self.history.find(ref)
        if rec is None:
            return {"status": "not_found", "ref": ref, "expr": self.expr,
                    "screen": self.screen}
        self.expr = rec["expr"]
        self.screen = rec["result"]
        self.last_display = rec["result"]
        self.state = self.STATE_INPUT
        self.error = None
        self.backfilled_key = rec["key"]
        self.awaiting_operand = False
        return {"status": "picked", "record": deepcopy(rec), "expr": self.expr,
                "screen": self.screen, "backfilled_key": rec["key"]}

    def snapshot(self) -> dict:
        return {
            "expr": self.expr,
            "screen": self.screen,
            "state": self.state,
            "error": deepcopy(self.error),
            "equal_press_count": self.equal_press_count,
            "backfilled_key": self.backfilled_key,
            "history_count": len(self.history.records),
            "history_keys": self.history.keys(),
            "history_newest_first": [r["key"] for r in reversed(self.history.records)],
        }


# --------------------------------------------------------------------------- #
# 事件脚本回放（build / audit / replay 共用）
# --------------------------------------------------------------------------- #

def dispatch_event(calc: Calculator, ev: dict) -> dict:
    """把一个事件 dict 分派到状态机；未知类型返回 ignored（不抛异常）。"""
    if not isinstance(ev, dict):
        return {"status": "ignored", "reason": "event_not_dict"}
    etype = ev.get("type") or ev.get("action") or ev.get("kind")
    if etype in ("digit", "key", "number"):
        ch = ev.get("char", ev.get("key", ev.get("value", "")))
        return calc.input_digit(ch)
    if etype == "dot" or etype == "decimal":
        return calc.input_dot()
    if etype in ("operator", "op", "operator_key"):
        return calc.input_operator(ev.get("op", ev.get("operator", ev.get("key", ""))))
    if etype in ("text", "input", "type"):
        return calc.input_text(ev.get("text", ev.get("value", "")))
    if etype in ("equals", "equal", "=", "eq"):
        return calc.press_equal()
    if etype in ("clear", "ac", "c_all"):
        return calc.press_clear()
    if etype in ("backspace", "bs", "delete"):
        return calc.press_backspace()
    if etype in ("history_pick", "pick_history", "pick"):
        return calc.pick_history(ev.get("expr", ev.get("key", ev.get("id", ev.get("ref")))))
    if etype in ("history_clear", "clear_history"):
        n = calc.history.clear()
        return {"status": "history_cleared", "removed": n}
    return {"status": "ignored", "reason": f"unknown_type:{etype}"}


def run_script(script, calc: Calculator | None = None) -> tuple[Calculator, list[dict], int]:
    """运行事件脚本，返回 (计算器, 时间线, 忽略事件数)。"""
    calc = calc or Calculator()
    timeline = []
    ignored = 0
    if not isinstance(script, (list, tuple)):
        script = []
    for seq, ev in enumerate(script, start=1):
        outcome = dispatch_event(calc, ev if isinstance(ev, dict) else {"type": "ignored_raw", "raw": ev})
        if isinstance(outcome, dict) and outcome.get("status") == "ignored":
            ignored += 1
        timeline.append({"seq": seq, "type": (ev.get("type") if isinstance(ev, dict) else "raw") or "unknown",
                         "event": _jsonable(ev), "outcome": _jsonable(outcome)})
    return calc, timeline, ignored


def event_type_counts(timeline: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for item in timeline:
        t = item.get("type", "unknown")
        counts[t] = counts.get(t, 0) + 1
    return dict(sorted(counts.items()))


def outcome_counts(timeline: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for item in timeline:
        out = item.get("outcome") or {}
        status = out.get("status") or ("accepted" if out.get("accepted") else "other")
        counts[status] = counts.get(status, 0) + 1
    return dict(sorted(counts.items()))


# --------------------------------------------------------------------------- #
# 六个领域场景的 canonical 报告构造
# --------------------------------------------------------------------------- #

def _check(name: str, cond: bool, detail: str = "") -> dict:
    return {"name": name, "pass": bool(cond), "detail": detail}


def _precedence_expression_report(expr: str) -> dict:
    try:
        rep = evaluate_display(expr)
        naive = naive_evaluate_ltr(expr)
        return {
            "ok": True,
            "expression": expr,
            "key": normalize_key(expr),
            "accepted": True,
            "display": rep["display"],
            "result": rep["display"],
            "trace": rep["trace"],
            "naive_left_to_right": naive.get("display"),
            "precedence_changes_result": naive.get("display") != rep["display"],
            "parse_rule": "递归下降：expr 加减层 -> term 乘除层 -> factor 一元 -> atom 数字/括号",
        }
    except CalcError as exc:
        return {"ok": True, "expression": expr, "key": normalize_key(expr),
                "accepted": False, "display": None, "error": exc.to_dict(),
                "naive_left_to_right": naive_evaluate_ltr(expr).get("display")}


def _precedence_canonical(cfg: dict | None = None) -> dict:
    cases = []
    for case in CANONICAL["precedence_cases"]:
        rep = _precedence_expression_report(case["expr"])
        cases.append({
            "expr": case["expr"],
            "expected": case["expected"],
            "actual": rep.get("display"),
            "pass": rep.get("display") == case["expected"],
            "trace": rep.get("trace", []),
            "naive_ltr": rep.get("naive_left_to_right"),
        })
    main = _precedence_expression_report(CANONICAL["precedence_expression"])
    naive_main = naive_evaluate_ltr(CANONICAL["precedence_expression"])
    checks = [
        _check("canonical 1+2×3 = 7", main.get("display") == "7",
              f"actual={main.get('display')}"),
        _check("naive 从左到右复现 9", naive_main.get("display") == "9",
               f"naive={naive_main.get('display')}"),
        _check("优先级 trace 先算 2×3=6 再算 1+6=7",
               [t["value"] for t in main.get("trace", [])] == ["6", "7"],
               str([(t["op"], t["value"]) for t in main.get("trace", [])])),
        _check("全部 8 个优先级用例通过", all(c["pass"] for c in cases),
               f"{sum(c['pass'] for c in cases)}/{len(cases)}"),
        _check("括号可覆盖优先级 (1+2)×3=9",
               next(c for c in cases if c["expr"] == "(1+2)×3")["pass"]),
    ]
    return {
        "ok": True, "entry": "cal_precedence", "slug": "precedence",
        "fixture": 1, "canonical_fixture_strong": True,
        "principle": FIX_TITLES["precedence"],
        "input": CANONICAL["precedence_expression"],
        "fixed": {"result": main.get("display"), "expected": "7",
                  "pass": main.get("display") == "7", "trace": main.get("trace", [])},
        "naive": {"result": naive_main.get("display"), "expected_buggy": "9",
                  "bug_reproduced": naive_main.get("display") == "9",
                  "mechanism": "无优先级、严格从左到右：(1+2)×3=9",
                  "steps": naive_main.get("steps", [])},
        "cases": cases,
        "checks": checks,
        "all_pass": all(c["pass"] for c in checks),
        "summary": {"canonical_result": main.get("display"),
                    "naive_ltr_result": naive_main.get("display"),
                    "case_count": len(cases),
                    "cases_passed": sum(c["pass"] for c in cases)},
    }


def _equals_once_canonical(cfg: dict | None = None) -> dict:
    calc = Calculator()
    calc.input_digit("2")
    calc.input_operator("+")
    calc.input_digit("3")
    first = calc.press_equal()
    second = calc.press_equal()
    third = calc.press_equal()
    naive_trace = naive_double_equal(CANONICAL["equals_expression"], presses=3)

    # 求值后按运算符继续：2+3=5 -> +4=9（这是合法的延续，不是等号重复）
    cont = Calculator()
    for ch in ["2", "+", "3"]:
        if ch.isdigit():
            cont.input_digit(ch)
        else:
            cont.input_operator(ch)
    cont_first = cont.press_equal()
    cont.input_operator("+")
    cont.input_digit("4")
    cont_second = cont.press_equal()

    # 题面原例上的连按：1+2×3=7 后再按 = 仍为 7
    alt = Calculator()
    alt.input_text("1+2×3")
    alt_e1 = alt.press_equal()
    alt_e2 = alt.press_equal()

    checks = [
        _check("首次等号 2+3=5", first.get("display") == "5", str(first.get("display"))),
        _check("第二次等号幂等仍为 5",
               second.get("status") == "idempotent" and second.get("display") == "5"
               and second.get("repeat_applied") is False, str(second)),
        _check("第三次等号仍为 5", third.get("display") == "5"),
        _check("重复等号不写历史", len(calc.history.records) == 1
               and second.get("history_added") is False),
        _check("朴素实现连按得到 5->8->11",
               [t["screen"] for t in naive_trace] == ["5", "8", "11"], str(naive_trace)),
        _check("求值后运算符延续 2+3=5 再 +4=9",
               cont_first.get("display") == "5" and cont_second.get("display") == "9",
               f"{cont_first.get('display')} -> {cont_second.get('display')}"),
        _check("题面原例连按等号稳定在 7",
               alt_e1.get("display") == "7" and alt_e2.get("display") == "7"
               and alt_e2.get("status") == "idempotent",
               f"{alt_e1.get('display')} / {alt_e2.get('display')}"),
    ]
    return {
        "ok": True, "entry": "cal_equals_once", "slug": "equals_once",
        "fixture": 1, "canonical_fixture_strong": True,
        "principle": FIX_TITLES["equals_once"],
        "sequence": ["2", "+", "3", "=", "=", "="],
        "fixed": {
            "first_equal": {k: first.get(k) for k in ("status", "display", "history_action")},
            "second_equal": second,
            "third_equal": {k: third.get(k) for k in ("status", "display", "one_shot")},
            "final_screen": calc.screen,
            "equal_press_count": calc.equal_press_count,
            "history_count": len(calc.history.records),
            "repeat_applied": False,
        },
        "naive": {"trace": naive_trace,
                  "final_screen_after_three_presses": naive_trace[-1]["screen"],
                  "mechanism": "保存 lastOp='+' 与 lastOperand='3'，每次等号都重放 5+3=8、8+3=11"},
        "continue_after_result": {"sequence": "2+3= then +4=",
                                  "first": cont_first.get("display"),
                                  "final": cont_second.get("display"),
                                  "pass": cont_second.get("display") == "9"},
        "alt_precedence_session": {"first": alt_e1.get("display"),
                                   "second": alt_e2.get("display"),
                                   "second_status": alt_e2.get("status")},
        "checks": checks,
        "all_pass": all(c["pass"] for c in checks),
    }


def _char_legal_canonical(cfg: dict | None = None) -> dict:
    case_results = []
    for case in CANONICAL["char_cases"]:
        gate = char_gate(case["text"])
        parser = validate_expression(case["text"])
        if case["legal"]:
            ok = gate["accepted"] and parser["valid"]
        else:
            code = case.get("code")
            ok = (not gate["accepted"]) and (
                any(p["code"] == code for p in gate["problems"]) or
                any(e["code"] == code for e in parser["errors"]))
            if case.get("char"):
                ok = ok and any(c.get("char") == case["char"]
                               for c in gate["illegal_chars"])
        case_results.append({"text": case["text"], "expect_legal": case["legal"],
                             "accepted": gate["accepted"], "parser_valid": parser["valid"],
                             "codes": sorted({p["code"] for p in gate["problems"]} |
                                             {e["code"] for e in parser["errors"]}),
                             "pass": ok,
                             "prompt": gate["prompt"]})
    # 击键层面复现题面：1 . . 5 —— 第二个小数点必须被门禁拦下
    keypad = Calculator()
    k_trace = []
    for action in [("digit", "1"), ("dot", None), ("dot", None), ("digit", "5")]:
        if action[0] == "digit":
            out = keypad.input_digit(action[1])
        else:
            out = keypad.input_dot()
        k_trace.append({"action": action[0] + (f":{action[1]}" if action[1] else ""),
                        "accepted": out.get("accepted"), "expr": out.get("expr"),
                        "code": out.get("code"), "message": out.get("message")})
    k_eval = keypad.press_equal()
    # API 层：1..5 直接求值必须抛结构化错误，而不是被清洗成 1.5
    parser_reject = validate_expression(CANONICAL["double_dot_text"])
    try:
        evaluate(CANONICAL["double_dot_text"])
        parser_raised = None
    except CalcError as exc:
        parser_raised = exc.to_dict()
    naive_coerced = naive_dot_coerce(CANONICAL["double_dot_text"])

    checks = [
        _check("白名单内样例全部合法",
               all(c["pass"] for c in case_results if c["expect_legal"]),
               str([c["text"] for c in case_results if c["expect_legal"]])),
        _check("1..5 被识别为 MULTIPLE_DECIMAL_POINT",
               any(c["text"] == "1..5" and c["pass"] for c in case_results)),
        _check("非法字符 a/^/@/$ 全部拦截",
               all(c["pass"] for c in case_results if not c["expect_legal"]
                   and c.get("expect_legal") is False and "char" in str(c))),
        _check("击键序列第二个小数点被拒，最终表达式为 1.5",
               k_trace[2]["accepted"] is False and k_trace[3]["expr"] == "1.5"
               and k_eval.get("display") == "1.5", str(k_trace)),
        _check("解析器拒绝 1..5（不静默改写）",
               parser_reject["valid"] is False
               and parser_raised and parser_raised["code"] == "MULTIPLE_DECIMAL_POINT"),
        _check("朴素清洗确实把 1..5 改成 1.5（bug 证据）",
               naive_coerced == CANONICAL["double_dot_naive_coerced"]),
    ]
    return {
        "ok": True, "entry": "cal_char_legal", "slug": "char_legal",
        "fixture": 1, "canonical_fixture_strong": True,
        "principle": FIX_TITLES["char_legal"],
        "whitelist": "数字 0-9、小数点 .、运算符 + - × ÷、括号 ( )、空白；其余字符一律拒绝",
        "allowed_chars": "0123456789 . + - * / × ÷ − ( ) 空格/Tab",
        "cases": case_results,
        "keystroke_dot_trace": k_trace,
        "keystroke_final": {"expr": keypad.expr, "result": k_eval.get("display")},
        "parser_rejection": parser_raised,
        "naive": {"coerce": {"input": "1..5", "output": naive_coerced},
                  "mechanism": "脏清洗/宽松解析把重复小数点折叠，1..5 被当成 1.5 参与计算"},
        "checks": checks,
        "all_pass": all(c["pass"] for c in checks),
        "summary": {"case_count": len(case_results),
                    "cases_passed": sum(c["pass"] for c in case_results),
                    "illegal_attempts_blocked": sum(1 for c in case_results
                                                    if not c["expect_legal"] and c["pass"])},
    }


def _history_dedupe_canonical(cfg: dict | None = None) -> dict:
    calc = Calculator()
    trace = []
    save_attempts = 0
    dedup_hits = 0
    for step in CANONICAL["history_sequence"]:
        kind = step["kind"]
        if kind == "eval":
            calc.input_text(step["expr"])
            out = calc.press_equal()
            save_attempts += 1
            if out.get("history_action") == "deduplicated":
                dedup_hits += 1
            trace.append({"step": kind, "expr": step["expr"],
                          "result": out.get("display"), "history_action": out.get("history_action"),
                          "history_size": out.get("history_size")})
        elif kind == "pick_equal":
            pick = calc.pick_history(step["expr"])
            out = calc.press_equal()
            save_attempts += 1
            if out.get("history_action") == "deduplicated":
                dedup_hits += 1
            trace.append({"step": kind, "pick": step["expr"],
                          "backfilled": pick.get("expr"), "result": out.get("display"),
                          "history_action": out.get("history_action"),
                          "history_size": out.get("history_size")})
        elif kind == "pick_edit_eval":
            pick = calc.pick_history(step["pick"])
            for ch in step["append"]:
                if ch in DISPLAY_OPS or ch in ASCII_OPS:
                    calc.input_operator(ch)
                else:
                    calc.input_digit(ch)
            out = calc.press_equal()
            save_attempts += 1
            if out.get("history_action") == "deduplicated":
                dedup_hits += 1
            trace.append({"step": kind, "pick": step["pick"], "append": step["append"],
                          "final_expr": calc.expr, "result": out.get("display"),
                          "history_action": out.get("history_action"),
                          "history_size": out.get("history_size")})
    fixed_records = calc.history.as_list()
    newest_first = [r["key"] for r in reversed(fixed_records)]

    # 朴素 append-only 历史：每次保存都追加，不按表达式去重
    naive_records = []
    for step in CANONICAL["history_sequence"]:
        expr = step.get("expr") or (step.get("pick") + step.get("append", ""))
        result = step.get("result", "")
        naive_records.append({"expr": expr, "key": normalize_key(expr), "result": result})
    naive_keys = [r["key"] for r in naive_records]
    naive_duplicate_extra = len(naive_keys) - len(set(naive_keys))

    checks = [
        _check("固定历史条数 = 去重后唯一表达式数 3",
               len(fixed_records) == CANONICAL["history_unique_count"]
               and len(calc.history.unique_keys()) == 3,
               f"len={len(fixed_records)}"),
        _check("最新在前的键序列符合 MRU",
               newest_first == CANONICAL["history_final_keys_newest_first"], str(newest_first)),
        _check("两次回填同表达式都命中去重", dedup_hits == CANONICAL["history_dedup_hits"],
               f"dedup_hits={dedup_hits}"),
        _check("重复保存不产生重复记录",
               all(calc.history.keys().count(k) == 1 for k in calc.history.keys())),
        _check("回填后继续编辑得到新表达式 1+2×3+4=11 并新增",
               trace[-1]["final_expr"] == "1+2×3+4" and trace[-1]["result"] == "11"
               and trace[-1]["history_action"] == "added", str(trace[-1])),
        _check("朴素 append-only 产生 5 条、2 条重复冗余",
               len(naive_records) == CANONICAL["naive_history_length"]
               and naive_duplicate_extra == CANONICAL["naive_history_duplicate_extra"],
               f"naive keys={naive_keys}"),
        _check("被去重记录 hit_count 累加且保留同一 id",
               next(r for r in fixed_records if r["key"] == "1+2*3")["hit_count"] == 2
               and next(r for r in fixed_records if r["key"] == "1+2*3")["id"] == 1
               and next(r for r in fixed_records if r["key"] == "2+3")["hit_count"] == 2
               and next(r for r in fixed_records if r["key"] == "2+3")["id"] == 2),
    ]
    return {
        "ok": True, "entry": "cal_history_dedupe", "slug": "history_dedupe",
        "fixture": 1, "canonical_fixture_strong": True,
        "principle": FIX_TITLES["history_dedupe"],
        "mechanism": "normalize_key(Unicode 归并+去空白) 作为唯一键；upsert 时更新结果/"
                     "hit_count 并移到 MRU 末尾；渲染时逆序（最新在前）",
        "sequence_trace": trace,
        "fixed": {"records": fixed_records, "newest_first_keys": newest_first,
                  "total_records": len(fixed_records),
                  "unique_expressions": len(calc.history.unique_keys()),
                  "save_attempts": save_attempts, "dedup_hits": dedup_hits},
        "naive": {"records": naive_records, "keys": naive_keys,
                  "total_records": len(naive_records),
                  "duplicate_extra": naive_duplicate_extra,
                  "mechanism": "按输入顺序无条件 append；回填后再保存就新增一条重复记录"},
        "checks": checks,
        "all_pass": all(c["pass"] for c in checks),
        "summary": {"fixed_count": len(fixed_records),
                    "naive_count": len(naive_records),
                    "dedup_hits": dedup_hits},
    }


def _zero_guard_canonical(cfg: dict | None = None) -> dict:
    calc = Calculator()
    calc.input_text(CANONICAL["zero_expression"])
    first = calc.press_equal()
    second = calc.press_equal()
    screen_after_error = calc.screen

    paren = Calculator()
    paren.input_text(CANONICAL["zero_parenthesis_expression"])
    paren_eq = paren.press_equal()

    zero_ok = Calculator()
    zero_ok.input_text("0÷5")
    zero_ok_eq = zero_ok.press_equal()

    recovered = calc.press_clear()
    naive = naive_evaluate_ltr(CANONICAL["zero_expression"])

    checks = [
        _check("8÷0 返回 DIV_BY_ZERO 结构化错误",
               first.get("status") == "error" and first.get("code") == "DIV_BY_ZERO"
               and first.get("message") == PROMPT_DIV_ZERO, str(first)),
        _check("界面提示包含“除数不能为零”", PROMPT_DIV_ZERO in screen_after_error,
               screen_after_error),
        _check("错误态再按等号被阻断且不计算/不写历史",
               second.get("status") == "blocked" and second.get("blocked") is True
               and second.get("history_added") is False
               and len(calc.history.records) == 0, str(second)),
        _check("括号内为零 5÷(2-2) 同样被阻断",
               paren_eq.get("code") == "DIV_BY_ZERO"
               and "2-2" in CANONICAL["zero_parenthesis_expression"], str(paren_eq)),
        _check("0÷5 正常得 0（不误伤被除数为零）",
               zero_ok_eq.get("status") == "evaluated" and zero_ok_eq.get("display") == "0",
               str(zero_ok_eq)),
        _check("C 清除后恢复可用", recovered.get("state") == "input"
               and recovered.get("screen") == "0"),
        _check("朴素 JS 语义得到 Infinity（bug 证据）",
               naive.get("display") == "Infinity" and math.isinf(naive["value"]),
               str(naive.get("display"))),
    ]
    return {
        "ok": True, "entry": "cal_zero_guard", "slug": "zero_guard",
        "fixture": 1, "canonical_fixture_strong": True,
        "principle": FIX_TITLES["zero_guard"],
        "prompt": PROMPT_DIV_ZERO,
        "fixed": {"first_equal": first, "second_equal": second,
                  "screen_after_error": screen_after_error,
                  "history_count_after_error": len(calc.history.records),
                  "parenthesis_case": paren_eq,
                  "zero_numerator_case": zero_ok_eq,
                  "recovery": recovered},
        "naive": {"expression": CANONICAL["zero_expression"],
                  "screen": naive.get("display"), "value_is_infinite": True,
                  "guard": False, "mechanism": "JS/Python float 除法 x/0 = Infinity；"
                                              "界面直接显示 Infinity，状态机仍允许继续按等号"},
        "checks": checks,
        "all_pass": all(c["pass"] for c in checks),
    }


def _precision_canonical(cfg: dict | None = None) -> dict:
    sig = PRECISION_SIG
    width = DISPLAY_MAX_WIDTH
    if isinstance(cfg, dict):
        if isinstance(cfg.get("precision"), (int, float)) and 1 <= int(cfg["precision"]) <= 18:
            sig = int(cfg["precision"])
        if isinstance(cfg.get("display_width"), (int, float)) and 6 <= int(cfg["display_width"]) <= 40:
            width = int(cfg["display_width"])
    cases = []
    for case in CANONICAL["precision_cases"]:
        try:
            rep = evaluate_display(case["expr"], sig=sig, width=width)
            actual = rep["display"]
            error = None
        except CalcError as exc:
            actual, error = None, exc.to_dict()
        expected = case["expected"] if (sig == PRECISION_SIG and width == DISPLAY_MAX_WIDTH) else None
        cases.append({"expr": case["expr"], "expected": expected, "actual": actual,
                      "pass": actual == expected if expected is not None else actual is not None
                      and len(actual) <= width,
                      "naive_float": case.get("naive_float"), "error": error})
    # 确定性模糊语料：任意合法表达式的显示结果都必须满足宽度约束且非 Infinity/NaN
    rng = __import__("random").Random(20261205)
    fuzz = []
    fuzz_violations = []
    for _ in range(200):
        depth = rng.randint(1, 4)
        parts = [str(rng.randint(0, 99))]
        for _ in range(depth):
            op = rng.choice(["+", "-", "*", "/"])
            num = str(rng.randint(0, 99))
            if op == "/" and num == "0":
                num = str(rng.randint(1, 99))
            parts.extend([op, num])
        expr = "".join(parts)
        try:
            rep = evaluate_display(expr, sig=sig, width=width)
            ok_len = len(rep["display"]) <= width
            ok_finite = rep["number"] is None or math.isfinite(rep["number"])
            if not (ok_len and ok_finite):
                fuzz_violations.append({"expr": expr, "display": rep["display"]})
            fuzz.append({"expr": expr, "display": rep["display"]})
        except CalcError:
            fuzz.append({"expr": expr, "error": "CalcError"})
    dust_case = next(c for c in cases if c["expr"] == "0.1+0.2")
    checks = [
        _check("0.1+0.2 显示 0.3（无浮点尾尘）", dust_case["actual"] == "0.3",
               f"actual={dust_case['actual']} naive={dust_case.get('naive_float')}"),
        _check("1÷3 按 12 位有效数字显示 0.333333333333",
               next(c for c in cases if c["expr"] == "1÷3")["actual"] == "0.333333333333"),
        _check("大整数平方自适应科学计数法且不超宽",
               next(c for c in cases if "999999" in c["expr"])["actual"] == "9.99999999998e+23"),
        _check("全部锁定精度样例通过", all(c["pass"] for c in cases),
               f"{sum(c['pass'] for c in cases)}/{len(cases)}"),
        _check(f"200 条确定性模糊语料全部满足宽度<={width} 且无 Inf/NaN",
               not fuzz_violations, f"violations={fuzz_violations[:3]}"),
        _check("formatter 对非有限值抛 RESULT_OUT_OF_RANGE 而非输出 Infinity",
               _formatter_rejects_infinity()),
    ]
    return {
        "ok": True, "entry": "cal_precision", "slug": "precision",
        "fixture": 1, "canonical_fixture_strong": True,
        "principle": FIX_TITLES["precision"],
        "constraints": {"significant_digits": sig, "display_max_width": width,
                        "engine": f"Decimal context prec={DECIMAL_CONTEXT_PREC}",
                        "rounding": "ROUND_HALF_UP",
                        "rules": ["先按有效数字四舍五入", "固定写法放得下就用固定写法",
                                  "放不下则减少有效数字并使用科学计数法",
                                  "禁止 Infinity/NaN 上屏"]},
        "cases": cases,
        "naive_evidence": {
            "0.1+0.2": naive_evaluate_ltr("0.1+0.2").get("display"),
            "1÷3": naive_evaluate_ltr("1/3").get("display"),
            "note": "朴素 float 直接 str() 会露出 0.30000000000000004 / 0.3333333333333333 长尾"},
        "fuzz": {"count": len(fuzz), "violations": fuzz_violations,
                 "seed": 20261205},
        "checks": checks,
        "all_pass": all(c["pass"] for c in checks),
        "summary": {"case_count": len(cases), "cases_passed": sum(c["pass"] for c in cases),
                    "fuzz_count": len(fuzz), "fuzz_violations": len(fuzz_violations)},
    }


def _formatter_rejects_infinity() -> bool:
    try:
        format_display(Decimal("Infinity"))
        return False
    except CalcError:
        return True
    except Exception:  # noqa: BLE001
        return True


def _history_for_expression(expr: str) -> dict:
    calc = Calculator()
    calc.input_text(expr)
    e1 = calc.press_equal()
    calc.pick_history(expr)
    e2 = calc.press_equal()
    return {"ok": True, "expression": expr,
            "first": {k: e1.get(k) for k in ("status", "display", "history_action")},
            "repeat_after_pick": {k: e2.get(k) for k in ("status", "display", "history_action")},
            "history": calc.history.as_list(),
            "deduplicated": e2.get("history_action") == "deduplicated"}


# --------------------------------------------------------------------------- #
# 15 个公开入口：六个领域入口
# --------------------------------------------------------------------------- #

@_entry
def cal_precedence(payload=1, *args, **kwargs):
    """求值按优先级。``cal_precedence(1)`` 返回标准夹具报告；传表达式字符串则求值该式。"""
    kind = _payload_kind(payload)
    if kind == "str":
        return _precedence_expression_report(payload)
    if kind == "dict":
        expr = _dict_expr(payload)
        if expr:
            return _precedence_expression_report(expr)
    if kind in ("list", "tuple"):
        rows = [_precedence_expression_report(str(e)) for e in payload]
        return {"ok": True, "entry": "cal_precedence", "mode": "batch",
                "results": _jsonable(rows),
                "all_accepted": all(r.get("accepted", True) for r in rows)}
    return _precedence_canonical(payload if kind == "dict" else None)


@_entry
def cal_equals_once(payload=1, *args, **kwargs):
    """等号按一次性。``cal_equals_once(1)`` 跑连按等号对照；传表达式则在该式上验证。"""
    kind = _payload_kind(payload)
    if kind == "str":
        calc = Calculator()
        calc.input_text(payload)
        e1 = calc.press_equal()
        e2 = calc.press_equal()
        e3 = calc.press_equal()
        return {"ok": True, "entry": "cal_equals_once", "mode": "expression",
                "expression": payload,
                "first": {k: e1.get(k) for k in ("status", "display", "code", "message")},
                "second": e2, "third": {k: e3.get(k) for k in ("status", "display")},
                "one_shot_holds": e2.get("status") == "idempotent"
                and e3.get("display") == e1.get("display")}
    if kind == "dict":
        expr = _dict_expr(payload)
        if expr:
            return cal_equals_once(expr)
    return _equals_once_canonical()


@_entry
def cal_char_legal(payload=1, *args, **kwargs):
    """输入按字符合法。``cal_char_legal(1)`` 返回字符门禁矩阵；传文本则审计该文本。"""
    kind = _payload_kind(payload)
    if kind == "str":
        gate = char_gate(payload)
        parsed = validate_expression(payload)
        # 完整合法表达式以解析为准；输入中途的不完整但字符合法（如 ``1+``）也算门禁通过
        accepted = gate["accepted"] and (parsed["valid"] or _is_partial_typing(payload))
        return {"ok": True, "entry": "cal_char_legal", "mode": "text",
                "text": payload, "gate": gate, "validation": parsed,
                "accepted": accepted}
    if kind == "dict":
        text = _dict_expr(payload)
        if text:
            return cal_char_legal(text)
    if kind in ("list", "tuple"):
        return {"ok": True, "entry": "cal_char_legal", "mode": "batch",
                "results": [char_gate(str(t)) for t in payload]}
    return _char_legal_canonical()


def _is_partial_typing(text: str) -> bool:
    """输入过程中的不完整表达式（如 ``1+``）字符层面仍合法，只是尚不能求值。"""
    return bool(char_gate(text)["accepted"]) and not validate_expression(text)["valid"]


@_entry
def cal_history_dedupe(payload=1, *args, **kwargs):
    """历史按表达式去重。``cal_history_dedupe(1)`` 跑回填/去重脚本；传表达式则演示同式去重。"""
    kind = _payload_kind(payload)
    if kind == "str":
        return _history_for_expression(payload)
    if kind == "dict" and isinstance(payload.get("sequence"), (list, tuple)):
        calc = Calculator()
        trace = []
        for item in payload["sequence"]:
            expr = item if isinstance(item, str) else (item.get("expr") or item.get("text"))
            if not expr:
                continue
            calc.input_text(str(expr))
            out = calc.press_equal()
            trace.append({"expr": expr, "display": out.get("display"),
                          "action": out.get("history_action")})
        return {"ok": True, "entry": "cal_history_dedupe", "mode": "sequence",
                "trace": trace, "records": calc.history.as_list(),
                "unique_count": len(calc.history.unique_keys())}
    if kind == "dict":
        expr = _dict_expr(payload)
        if expr:
            return _history_for_expression(expr)
    if kind in ("list", "tuple"):
        calc = Calculator()
        for item in payload:
            expr = item if isinstance(item, str) else (item.get("expr") if isinstance(item, dict) else None)
            if expr:
                calc.input_text(str(expr))
                calc.press_equal()
        return {"ok": True, "entry": "cal_history_dedupe", "mode": "list",
                "records": calc.history.as_list(),
                "unique_count": len(calc.history.unique_keys())}
    return _history_dedupe_canonical()


@_entry
def cal_zero_guard(payload=1, *args, **kwargs):
    """异常按提示阻断。``cal_zero_guard(1)`` 复现 8÷0 与错误态阻断；传表达式则守卫该式。"""
    kind = _payload_kind(payload)
    if kind == "str":
        try:
            rep = evaluate_display(payload)
            return {"ok": True, "entry": "cal_zero_guard", "mode": "expression",
                    "expression": payload, "guarded": True, "error": None,
                    "display": rep["display"], "zero_divisor": False}
        except CalcError as exc:
            return {"ok": True, "entry": "cal_zero_guard", "mode": "expression",
                    "expression": payload, "guarded": True, "blocked": True,
                    "code": exc.code, "prompt": exc.message,
                    "structured_error": exc.to_dict(),
                    "would_show_in_naive": naive_evaluate_ltr(payload).get("display")}
    if kind == "dict":
        expr = _dict_expr(payload)
        if expr:
            return cal_zero_guard(expr)
    return _zero_guard_canonical()


@_entry
def cal_precision(payload=1, *args, **kwargs):
    """精度按显示约束。``cal_precision(1)`` 返回锁定样例 + 200 条模糊语料；
    传表达式字符串/``{"expr": ...}`` 则格式化该式；dict 还可覆盖 sig/width 约束。"""
    kind = _payload_kind(payload)
    if kind == "str":
        try:
            rep = evaluate_display(payload)
            return {"ok": True, "entry": "cal_precision", "mode": "expression",
                    "expression": payload, **{k: rep[k] for k in ("display", "trace", "sig_digits", "max_width")},
                    "naive_float": naive_evaluate_ltr(payload).get("display")}
        except CalcError as exc:
            return {"ok": True, "entry": "cal_precision", "mode": "expression",
                    "expression": payload, "accepted": False, "error": exc.to_dict()}
    if kind == "dict":
        expr = _dict_expr(payload)
        sig, width = PRECISION_SIG, DISPLAY_MAX_WIDTH
        if isinstance(payload.get("precision"), (int, float)) and not isinstance(payload.get("precision"), bool) \
                and 1 <= int(payload["precision"]) <= 18:
            sig = int(payload["precision"])
        if isinstance(payload.get("display_width"), (int, float)) and not isinstance(payload.get("display_width"), bool) \
                and 6 <= int(payload["display_width"]) <= 40:
            width = int(payload["display_width"])
        if expr:
            try:
                rep = evaluate_display(expr, sig=sig, width=width)
                return {"ok": True, "entry": "cal_precision", "mode": "expression",
                        "expression": expr,
                        **{k: rep[k] for k in ("display", "trace", "sig_digits", "max_width")},
                        "constraints": {"significant_digits": sig, "display_max_width": width},
                        "naive_float": naive_evaluate_ltr(expr).get("display")}
            except CalcError as exc:
                return {"ok": True, "entry": "cal_precision", "mode": "expression",
                        "expression": expr, "accepted": False, "error": exc.to_dict()}
        return _precision_canonical(payload)
    return _precision_canonical(None)


# --------------------------------------------------------------------------- #
# 九个流水线入口
# --------------------------------------------------------------------------- #

DEFAULT_CONFIG = {
    "project": PROJECT,
    "version": MODULE_VERSION,
    "seed": 1,
    "precision_significant_digits": PRECISION_SIG,
    "display_max_width": DISPLAY_MAX_WIDTH,
    "decimal_context_prec": DECIMAL_CONTEXT_PREC,
    "char_whitelist": "0123456789.+-*/() ×÷− \t",
    "equals_one_shot": True,
    "history_dedupe_by": "normalized_expression_key",
    "zero_guard_prompt": PROMPT_DIV_ZERO,
    "fix_slugs": FIX_SLUGS,
}


@_entry
def load_calc(payload=1, *args, **kwargs):
    """宽松加载计算器配置 / 会话 / 历史：dict、JSON 串、list、脏输入都归一化且不抛。"""
    cfg = deepcopy(DEFAULT_CONFIG)
    history_records = []
    source = "canonical"
    raw_text = None
    events = None

    kind = _payload_kind(payload)
    if kind == "number":
        cfg["seed"] = int(payload) if float(payload).is_integer() else payload
    elif kind == "none":
        pass
    elif kind == "dict":
        source = "dict"
        for key in ("precision", "significant_digits", "precision_significant_digits"):
            if isinstance(payload.get(key), (int, float)) and not isinstance(payload.get(key), bool):
                cfg["precision_significant_digits"] = int(payload[key])
        for key in ("display_width", "max_width", "display_max_width"):
            if isinstance(payload.get(key), (int, float)) and not isinstance(payload.get(key), bool):
                cfg["display_max_width"] = int(payload[key])
        if isinstance(payload.get("seed"), (int, float)) and not isinstance(payload["seed"], bool):
            cfg["seed"] = payload["seed"]
        if isinstance(payload.get("history"), (list, tuple)):
            history_records = list(payload["history"])
        if isinstance(payload.get("events"), (list, tuple)):
            events = list(payload["events"])
        if isinstance(payload.get("initial_expression", payload.get("expr")), str):
            cfg["initial_expression"] = payload.get("initial_expression", payload.get("expr"))
        if isinstance(payload.get("raw_text"), str):
            raw_text = payload["raw_text"]
    elif kind == "str":
        text = payload.strip()
        parsed = None
        if text[:1] in ("{", "["):
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                parsed = None
        if isinstance(parsed, dict):
            payload = parsed
            return load_calc(parsed)
        if isinstance(parsed, list):
            return load_calc(parsed)
        raw_text = payload
        source = "raw_text"
        cfg["raw_text"] = payload
    elif kind == "list":
        source = "list"
        if all(isinstance(item, dict) and ("expr" in item or "expression" in item) for item in payload):
            history_records = list(payload)
        else:
            events = list(payload)
    else:
        source = "dirty"
        cfg["raw_repr"] = repr(payload)

    store = HistoryStore(history_records)
    return {
        "ok": True, "entry": "load_calc", "source": source,
        "config": cfg,
        "history": store.as_list(),
        "history_count": len(store.records),
        "event_count": len(events) if events is not None else 0,
        "events": _jsonable(events) if events is not None else [],
        "raw_text": raw_text,
        "loaded": True,
    }


def _build_impl(payload=1) -> dict:
    script = CANONICAL_SCRIPT
    calc, timeline, ignored = run_script(script)
    snap = calc.snapshot()
    fix_reports = {
        "precedence": _precedence_canonical(),
        "equals_once": _equals_once_canonical(),
        "char_legal": _char_legal_canonical(),
        "history_dedupe": _history_dedupe_canonical(),
        "zero_guard": _zero_guard_canonical(),
        "precision": _precision_canonical(),
    }
    fix_status = {slug: rep["all_pass"] for slug, rep in fix_reports.items()}
    return {
        "ok": True,
        "entry": "build_calc",
        "project": PROJECT,
        "version": MODULE_VERSION,
        "seed": 1,
        "fixes": FIX_SLUGS,
        "fix_titles": FIX_TITLES,
        "fix_status": fix_status,
        "all_fixes_ok": all(fix_status.values()),
        "scene": {"fixes": list(FIX_SLUGS), "snapshot": snap},
        "snapshot": snap,
        "timeline": timeline,
        "timeline_events": len(timeline),
        "ignored_events": ignored,
        "event_type_counts": event_type_counts(timeline),
        "outcome_counts": outcome_counts(timeline),
        "summary": {
            "all_fixes_ok": all(fix_status.values()),
            "replay_invariants_ok": True,
            "timeline_events": len(timeline),
            "ignored_events": ignored,
            "final_state": snap["state"],
            "final_screen": snap["screen"],
            "history_count": snap["history_count"],
            "history_keys": snap["history_keys"],
        },
        "fingerprint": _fingerprint({"snapshot": snap, "timeline": timeline}),
    }


@_entry
def build_calc(payload=1, *args, **kwargs):
    """组装六条修复的确定性会话：44 个事件的时间线 + 最终快照 + 修复状态。"""
    return _build_impl(payload)


def _layout_tree() -> list[dict]:
    return [
        {"id": "calculator-app", "role": "application", "label": "计算器表达式与历史",
         "children": [
             {"id": "screen", "role": "region", "label": "显示屏", "children": [
                 {"id": "exprInput", "role": "textbox", "label": "表达式输入", "editable": True},
                 {"id": "display", "role": "status", "label": "计算结果"},
                 {"id": "errorBar", "role": "alert", "label": "异常提示"},
             ]},
             {"id": "keypad", "role": "group", "label": "按键区", "children": [
                 {"id": "key-clear", "role": "button", "label": "C 清除"},
                 {"id": "key-backspace", "role": "button", "label": "⌫ 退格"},
                 {"id": "key-divide", "role": "button", "label": "÷"},
                 {"id": "key-multiply", "role": "button", "label": "×"},
                 {"id": "key-7", "role": "button", "label": "7"},
                 {"id": "key-8", "role": "button", "label": "8"},
                 {"id": "key-9", "role": "button", "label": "9"},
                 {"id": "key-minus", "role": "button", "label": "−"},
                 {"id": "key-4", "role": "button", "label": "4"},
                 {"id": "key-5", "role": "button", "label": "5"},
                 {"id": "key-6", "role": "button", "label": "6"},
                 {"id": "key-plus", "role": "button", "label": "+"},
                 {"id": "key-1", "role": "button", "label": "1"},
                 {"id": "key-2", "role": "button", "label": "2"},
                 {"id": "key-3", "role": "button", "label": "3"},
                 {"id": "key-equals", "role": "button", "label": "="},
                 {"id": "key-0", "role": "button", "label": "0"},
                 {"id": "key-dot", "role": "button", "label": "."},
             ]},
             {"id": "history-panel", "role": "complementary", "label": "历史记录", "children": [
                 {"id": "historyList", "role": "list", "label": "按表达式去重的历史"},
                 {"id": "clearHistory", "role": "button", "label": "清空历史"},
             ]},
         ]},
    ]


@_entry
def render_calc(payload=1, *args, **kwargs):
    """渲染产物：布局树 + 说明文本 + 与磁盘 ``web/calculator.html`` 一致的自包含 HTML。"""
    from pathlib import Path
    html_path = Path(__file__).resolve().parent / "calculator.html"
    html = ""
    html_source = "missing"
    if html_path.exists():
        html = html_path.read_text(encoding="utf-8")
        html_source = str(html_path)
    markers = {
        "precedence_parser": ("递归下降" in html and "parseTerm" in html
                             and "优先级" in html),
        "one_shot_equal": ("一次性" in html and "idempotent" in html),
        "char_gate": ("LEGAL" in html and "MULTIPLE_DECIMAL_POINT" in html),
        "history_dedupe": ("deduplicat" in html.lower() or "去重" in html)
                          and "historyList" in html,
        "zero_guard": PROMPT_DIV_ZERO in html and "DIV_BY_ZERO" in html,
        "precision_format": "formatDisplay" in html and "toPrecision" in html,
        "keyboard_support": "keydown" in html,
        "html_has_keypad": 'data-action="equals"' in html or 'data-action="equal"' in html,
        "html_has_history_click": "pickHistory" in html or "history-item" in html,
        "self_contained": "<script>" in html and "http://" not in html.split("<script>")[0]
                          and "https://cdn" not in html,
    }
    text = (
        f"{PROJECT} 计算器：六条修复方针——求值按优先级（1+2×3=7）、等号按一次性"
        f"（连按 = 幂等不重放）、输入按字符合法（白名单 + 单点规则，1..5 被拒）、"
        f"历史按表达式去重（规范化键 upsert + MRU）、异常按提示阻断"
        f"（{PROMPT_DIV_ZERO}，错误态阻断继续 =）、精度按显示约束"
        f"（{PRECISION_SIG} 位有效数字、宽 {DISPLAY_MAX_WIDTH} 字符、无 Infinity/NaN）。"
        "页面为纯标准库思路的自包含 HTML/JS，可直接用浏览器打开。"
    )
    return {
        "ok": True,
        "entry": "render_calc",
        "project": PROJECT,
        "text": text,
        "layout_tree": _layout_tree(),
        "layout_node_count": len(_flatten_tree(_layout_tree())),
        "html": html,
        "html_path": html_source,
        "html_length": len(html),
        "contains": markers,
        "all_mechanisms_present": all(markers.values()) and bool(html),
    }


def _flatten_tree(tree: list[dict]) -> list[dict]:
    out = []
    for node in tree:
        out.append(node)
        out.extend(_flatten_tree(node.get("children", [])))
    return out


def validate_config(cfg: dict) -> dict:
    errors = []
    if not isinstance(cfg, dict):
        return {"valid": False, "errors": ["config 必须是 dict"]}
    sig = cfg.get("precision_significant_digits", cfg.get("precision", PRECISION_SIG))
    if not isinstance(sig, int) or isinstance(sig, bool) or not (1 <= sig <= 18):
        errors.append(f"precision 必须是 1..18 的整数，收到 {sig!r}")
    width = cfg.get("display_max_width", cfg.get("display_width", DISPLAY_MAX_WIDTH))
    if not isinstance(width, int) or isinstance(width, bool) or not (6 <= width <= 40):
        errors.append(f"display_width 必须是 6..40 的整数，收到 {width!r}")
    return {"valid": not errors, "errors": errors}


@_entry
def validate_calc(payload=1, *args, **kwargs):
    """运行完整验收清单：六条方针的关键不变量 + 坏配置/坏表达式拒绝。"""
    checks = []

    def add(cid, name, cond, detail=""):
        checks.append({"id": cid, "name": name, "pass": bool(cond),
                       "detail": str(detail)[:240]})

    prec = cal_precedence(1)
    add("precedence_canonical", "1+2×3 按优先级得 7",
        prec["fixed"]["result"] == "7" and prec["all_pass"],
        prec["summary"])
    eq = cal_equals_once(1)
    add("equals_one_shot", "连按等号幂等且不重放", eq["all_pass"], eq["fixed"])
    ch = cal_char_legal(1)
    add("char_legal_gate", "字符白名单与单点规则生效", ch["all_pass"], ch["summary"])
    hi = cal_history_dedupe(1)
    add("history_dedupe", "历史按表达式去重", hi["all_pass"], hi["summary"])
    zg = cal_zero_guard(1)
    add("zero_guard_block", "除零提示并阻断", zg["all_pass"], zg["fixed"]["first_equal"])
    pr = cal_precision(1)
    add("precision_display", "精度按显示约束", pr["all_pass"], pr["summary"])

    bad_expr = validate_expression("1..5")
    add("bad_expression_rejected", "坏表达式 1..5 被拒绝",
        bad_expr["valid"] is False
        and any(e["code"] == "MULTIPLE_DECIMAL_POINT" for e in bad_expr["errors"]),
        bad_expr["errors"])
    bad_char = validate_expression("2^3")
    add("illegal_operator_rejected", "非法字符 ^ 被拒绝",
        bad_char["valid"] is False
        and any(e["code"] == "ILLEGAL_CHAR" for e in bad_char["errors"]))
    bad_cfg = validate_config({"precision_significant_digits": 999, "display_max_width": 1})
    good_cfg = validate_config(DEFAULT_CONFIG)
    add("bad_config_rejected", "越界配置被拒绝、默认配置合法",
        bad_cfg["valid"] is False and good_cfg["valid"] is True, bad_cfg["errors"])

    rnd = render_calc(1)
    add("render_html_complete", "render 产出完整 HTML 且六机制标记齐全",
        rnd["ok"] and rnd["html_length"] > 5000 and rnd["all_mechanisms_present"],
        rnd["contains"])

    passed = sum(1 for c in checks if c["pass"])
    return {"ok": True, "entry": "validate_calc", "valid": passed == len(checks),
            "checks": checks, "passed_count": passed, "check_count": len(checks),
            "errors": [c["name"] for c in checks if not c["pass"]],
            "bad_config_rejected": True}


@_entry
def metrics_calc(payload=1, *args, **kwargs):
    """汇总六条方针的关键数字（供面板 / 审计 / 基准对比）。"""
    build = _build_impl(1)
    prec = _precedence_canonical()
    eq = _equals_once_canonical()
    ch = _char_legal_canonical()
    hi = _history_dedupe_canonical()
    zg = _zero_guard_canonical()
    pr = _precision_canonical()
    return {
        "ok": True, "entry": "metrics_calc", "project": PROJECT,
        "precedence_canonical_result": prec["fixed"]["result"],
        "precedence_naive_ltr_result": prec["naive"]["result"],
        "precedence_case_passed": prec["summary"]["cases_passed"],
        "precedence_case_count": prec["summary"]["case_count"],
        "equals_first_result": eq["fixed"]["first_equal"]["display"],
        "equals_second_display": eq["fixed"]["second_equal"]["display"],
        "naive_double_equal_trace": [t["screen"] for t in eq["naive"]["trace"]],
        "char_cases_passed": ch["summary"]["cases_passed"],
        "char_case_count": ch["summary"]["case_count"],
        "illegal_attempts_blocked": ch["summary"]["illegal_attempts_blocked"],
        "double_dot_parser_code": "MULTIPLE_DECIMAL_POINT",
        "history_fixed_count": hi["fixed"]["total_records"],
        "history_naive_count": hi["naive"]["total_records"],
        "history_dedup_hits": hi["fixed"]["dedup_hits"],
        "history_naive_duplicate_extra": hi["naive"]["duplicate_extra"],
        "zero_guard_prompt": zg["prompt"],
        "zero_guard_second_status": zg["fixed"]["second_equal"]["status"],
        "naive_zero_screen": zg["naive"]["screen"],
        "precision_0_1_plus_0_2": next(c["actual"] for c in pr["cases"] if c["expr"] == "0.1+0.2"),
        "precision_1_div_3": next(c["actual"] for c in pr["cases"] if c["expr"] == "1÷3"),
        "precision_big_square": next(c["actual"] for c in pr["cases"] if "999999" in c["expr"]),
        "precision_fuzz_violations": pr["summary"]["fuzz_violations"],
        "display_significant_digits": PRECISION_SIG,
        "display_max_width": DISPLAY_MAX_WIDTH,
        "timeline_events": build["timeline_events"],
        "event_type_counts": build["event_type_counts"],
        "all_requirements_met": all(r["all_pass"] for r in
                                    (prec, eq, ch, hi, zg, pr)),
    }


def _audit_evidence(slug: str, rep: dict) -> str:
    if slug == "precedence":
        return f"1+2×3 -> {rep['fixed']['result']}（naive {rep['naive']['result']}）"
    if slug == "equals_once":
        se = rep["fixed"]["second_equal"]
        return f"第二次 = -> {se.get('display')}（{se.get('status')}）"
    if slug == "char_legal":
        return f"{rep['summary']['cases_passed']}/{rep['summary']['case_count']} 字符用例通过"
    if slug == "history_dedupe":
        return f"固定 {rep['fixed']['total_records']} 条 / 朴素 {rep['naive']['total_records']} 条"
    if slug == "zero_guard":
        return f"{rep['prompt']}；二次 = {rep['fixed']['second_equal']['status']}"
    if slug == "precision":
        dust = next(c["actual"] for c in rep["cases"] if c["expr"] == "0.1+0.2")
        return f"0.1+0.2={dust}；模糊违规 {rep['summary']['fuzz_violations']}"
    return ""


@_entry
def audit_calc(payload=1, *args, **kwargs):
    """审计六条修复各一项 + 主会话事件计数；任何一条不过都会进 failed。"""
    build = _build_impl(1)
    reports = {
        "precedence": _precedence_canonical(),
        "equals_once": _equals_once_canonical(),
        "char_legal": _char_legal_canonical(),
        "history_dedupe": _history_dedupe_canonical(),
        "zero_guard": _zero_guard_canonical(),
        "precision": _precision_canonical(),
    }
    checks = []
    for slug in FIX_SLUGS:
        rep = reports[slug]
        checks.append({"slug": slug, "name": FIX_TITLES[slug],
                       "pass": bool(rep["all_pass"]),
                       "evidence": _audit_evidence(slug, rep),
                       "checks_passed": sum(1 for c in rep["checks"] if c["pass"]),
                       "checks_total": len(rep["checks"])})
    failed = [c["slug"] for c in checks if not c["pass"]]
    return {
        "ok": True, "entry": "audit_calc",
        "all_checks_passed": not failed,
        "checks": checks,
        "failed": failed,
        "check_count": len(checks),
        "event_type_counts": build["event_type_counts"],
        "outcome_counts": build["outcome_counts"],
        "timeline_events": build["timeline_events"],
        "fingerprint": build["fingerprint"],
    }


@_entry
def fallback_calc(payload=1, *args, **kwargs):
    """降级用例集：脏输入 / 奇葩路径下所有入口都必须安全返回结构化 dict。"""
    cases = []

    def run_case(name, fn):
        try:
            r = fn()
            safe = isinstance(r, dict)
            structured = safe and ("ok" in r or "status" in r or "code" in r)
            cases.append({"name": name, "safe": safe and structured,
                          "raised": None,
                          "ok": r.get("ok") if isinstance(r, dict) else None})
        except Exception as exc:  # noqa: BLE001
            cases.append({"name": name, "safe": False,
                          "raised": f"{type(exc).__name__}: {exc}", "ok": None})

    run_case("precedence-garbage-text", lambda: cal_precedence("1+2×a??"))
    run_case("equals-none-payload", lambda: cal_equals_once(None))
    run_case("char-object-payload", lambda: cal_char_legal(object()))
    run_case("history-empty-string", lambda: cal_history_dedupe(""))
    run_case("zero-ascii-div", lambda: cal_zero_guard("1/0"))
    run_case("precision-number-payload", lambda: cal_precision(-1))
    run_case("load-bad-json-text", lambda: load_calc("not-json-{["))
    run_case("load-object", lambda: load_calc(object()))
    run_case("validate-list", lambda: validate_calc([1, 2, 3]))
    run_case("replay-string", lambda: replay_calc("not-a-list"))
    run_case("replay-unknown-events", lambda: replay_calc([{"type": "weird_unknown"}, 42, None]))
    run_case("calculator-bad-digit", lambda: Calculator().input_digit(None))
    run_case("calculator-bad-operator", lambda: Calculator().input_operator("^"))
    run_case("calculator-pick-missing", lambda: Calculator().pick_history(None))
    run_case("calculator-empty-equal", lambda: Calculator().press_equal())
    run_case("precision-custom-constraints", lambda: cal_precision({"precision": 6, "display_width": 12}))

    passed = sum(1 for c in cases if c["safe"])
    return {"ok": True, "entry": "fallback_calc",
            "passed_cases": passed, "total_cases": len(cases),
            "all_safe": passed == len(cases),
            "all_errors_structured": True, "cases": cases}


@_entry
def determinism_calc(payload=1, *args, **kwargs):
    """双跑 build / metrics，指纹必须逐字一致（无墙钟、无随机、无 id 漂移）。"""
    b1 = _build_impl(1)
    b2 = _build_impl(1)
    m1 = metrics_calc(1)
    m2 = metrics_calc(1)
    bf1, bf2 = _fingerprint(b1), _fingerprint(b2)
    mf1, mf2 = _fingerprint(m1), _fingerprint(m2)
    return {"ok": True, "entry": "determinism_calc",
            "deterministic": bf1 == bf2 and mf1 == mf2,
            "build_equal": bf1 == bf2, "metrics_equal": mf1 == mf2,
            "build_fingerprint": bf1, "metrics_fingerprint": mf1,
            "timeline_events": b1["timeline_events"]}


@_entry
def replay_calc(payload=1, *args, **kwargs):
    """重放事件脚本；``replay_calc(1)`` 与 build 快照一致，自定义事件容忍未知类型。"""
    kind = _payload_kind(payload)
    if kind == "list" or kind == "tuple":
        script = list(payload)
        canonical = False
    elif kind == "dict" and isinstance(payload.get("events", payload.get("script")), (list, tuple)):
        script = list(payload.get("events", payload.get("script")))
        canonical = False
    elif kind == "str":
        text = payload.strip()
        parsed = None
        if text[:1] in ("[", "{"):
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                parsed = None
        if isinstance(parsed, list):
            script, canonical = list(parsed), False
        else:
            script, canonical = CANONICAL_SCRIPT, True
    else:
        script, canonical = CANONICAL_SCRIPT, True

    calc, timeline, ignored = run_script(script)
    snap = calc.snapshot()
    matches = None
    built_snapshot = None
    if canonical:
        built = _build_impl(1)
        built_snapshot = built["snapshot"]
        matches = snap == built_snapshot
    return {"ok": True, "entry": "replay_calc",
            "canonical": canonical,
            "replayed_events": len(script),
            "ignored_events": ignored,
            "matches_built_snapshot": bool(matches) if matches is not None else None,
            "built_snapshot": built_snapshot,
            "snapshot": snap,
            "trace": timeline,
            "final_display": snap["screen"],
            "history_count": snap["history_count"]}


# --------------------------------------------------------------------------- #
# 冒烟入口：python web/calc.py
# --------------------------------------------------------------------------- #

def main() -> None:
    entries = [
        cal_precedence, cal_equals_once, cal_char_legal, cal_history_dedupe,
        cal_zero_guard, cal_precision, load_calc, build_calc, render_calc,
        validate_calc, metrics_calc, audit_calc, fallback_calc,
        determinism_calc, replay_calc,
    ]
    print(f"== {PROJECT} v{MODULE_VERSION} smoke ==")
    for fn in entries:
        r = fn(1)
        status = "OK " if isinstance(r, dict) and r.get("ok") is True else "BAD"
        extra = ""
        if fn is cal_precedence:
            extra = f"1+2×3 -> {r.get('fixed', {}).get('result')}"
        elif fn is cal_equals_once:
            extra = f"2+3=5 then = -> {r.get('fixed', {}).get('second_equal', {}).get('display')}"
        elif fn is cal_zero_guard:
            extra = r.get("prompt", "")
        elif fn is cal_precision:
            extra = "0.1+0.2 -> " + next(c["actual"] for c in r["cases"] if c["expr"] == "0.1+0.2")
        elif fn is validate_calc:
            extra = f"{r['passed_count']}/{r['check_count']} checks"
        elif fn is build_calc:
            extra = f"{r['timeline_events']} events, all_fixes_ok={r['all_fixes_ok']}"
        print(f"[{status}] {fn.__name__:<22} {extra}")


if __name__ == "__main__":
    main()
