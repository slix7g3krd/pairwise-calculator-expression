# pairwise-calculator-expression

## 领域

应用开发

## 主题

计算器表达式与历史

## 说明

求值按优先级、等号按一次性、输入按字符合法、历史按表达式去重、异常按提示阻断、精度按显示约束。

## 目录

- `web/__init__.py`
- `web/calc.py`：15 个入口的完整实现（纯标准库、确定性、可 JSON 序列化、脏输入不抛异常）
  - 六个修复场景：`cal_precedence` / `cal_equals_once` / `cal_char_legal`
    / `cal_history_dedupe` / `cal_zero_guard` / `cal_precision`
  - 九个流水线入口：`load_calc` / `build_calc` / `render_calc` / `validate_calc`
    / `metrics_calc` / `audit_calc` / `fallback_calc` / `determinism_calc` / `replay_calc`
  - 内置真实引擎：严格字符白名单 + 递归下降解析（加减层 < 乘除层，括号/一元符号/左结合）、
    Decimal 求值 + 12 位有效数字/18 字符宽度显示约束、`Calculator` 状态机、
    `HistoryStore` 表达式去重（规范化键 upsert + MRU 置顶）
- `web/calculator.html`：由 `render_calc(1)["html"]` 返回且与磁盘文件**逐字一致**的
  自包含演示页（内联 CSS/JS，无外部依赖），在真实浏览器里落地全部六条修复；
  JS 核心 `window.CalcCore` 与 Python `Calculator` 逐条对应
- `tests/test_calc.py`：仓库自带的 15 个契约用例（`fn(1) is not None`）
- `tests/test_calc_behavior.py`：71 个深度行为断言（六条修复的不变量、canonical 数字、
  自定义/脏输入路径、44 事件时间线计数、HTML 产物一致性）
- `conftest.py`：把仓库根目录加入 `sys.path`
- `/home/zhangfeng/feedback/calculator_selfcheck/behavior_check.py`：
  128 项独立行为自检（仓库外，不参与提交）

## 六条修复的落地方式

| 题面方针 | 入口 | 核心机制与可验证证据（`fn(1)` 标准夹具） |
|---|---|---|
| 求值按优先级 | `cal_precedence` | 递归下降三层文法 `expr→term→factor→atom`，乘除先归约：`1+2×3` trace 为 `2×3=6 → 1+6=7`，结果 **7**；朴素左到右模型复现题面错误结果 **9**（`(1+2)×3`）。8 个锁定用例全过：`(1+2)×3=9`、`2+3×4-1=13`、`10÷2÷5=1`、`3+4×2÷(1-5)=1` 等 |
| 等号按一次性 | `cal_equals_once` | `Calculator.press_equal` 在 `result` 态再按 `=` 返回 `idempotent`，不重放 `lastOp/lastOperand`、不写历史。`2+3=` 得 5 后连按两次 `=` 均为 **5**（朴素实现 `5→8→11`）；求值后按运算符仍以屏幕结果续算：`2+3=5 → +4 = 9` |
| 输入按字符合法 | `cal_char_legal` | 字符白名单（数字/`.`/`+ - * /`/`× ÷ −`/括号/空白）+ 每个数字段至多一个小数点。`1..5` 在击键门禁（第二个点被拒，序列最终只能是 `1.5`）、文本门禁、词法解析三层都被 `MULTIPLE_DECIMAL_POINT` 拒绝；`a`/`^`/`@`/`$` 以 `ILLEGAL_CHAR` 拦截；朴素脏清洗把 `1..5` 折叠成 `1.5` 作为 bug 对照 |
| 历史按表达式去重 | `cal_history_dedupe` | 去重键 `normalize_key`（`×→*`、`÷→/`、`−→-`、去空白）；`HistoryStore.add` 命中同键即更新结果/`hit_count`、保留同一 `id` 并移到 MRU 末尾。标准脚本：3 个不同表达式 + 2 次回填重复保存 → 固定 **3 条**（最新在前 `1+2*3+4, 2+3, 1+2*3`）；朴素 append-only 为 5 条、2 条重复冗余。回填后编辑成 `1+2×3+4=11` 正确新增 |
| 异常按提示阻断 | `cal_zero_guard` | 除法节点显式检查右操作数为 0 → 抛 `CalcError(DIV_BY_ZERO, "除数不能为零")`（含 `5÷(2-2)`、`10/(3-3)`）；状态机进入 `error` 态，主屏与红色提示条显示中文 prompt，错误态下再按 `=` 返回 `blocked`、按运算符返回 `ERROR_STATE`，不写历史；`C` 复位。朴素 JS 语义 `8/0 → Infinity` 直接上屏且可继续计算，作为对照证据 |
| 精度按显示约束 | `cal_precision` | Decimal（50 位上下文）求值，`ROUND_HALF_UP` 保留 12 位有效数字；`format_display` 优先固定写法、超 18 字符则递减有效数字走科学计数法；非有限值抛 `RESULT_OUT_OF_RANGE`。锁定串：`0.1+0.2→0.3`（朴素 float 露 `0.30000000000000004`）、`1÷3→0.333333333333`、`2÷3→0.666666666667`、`1÷7→0.142857142857`、`999999999999²→9.99999999998e+23`；200 条确定性模糊语料零违规 |

九个流水线入口把上述模型组装成闭环：`load` 宽松归一化（dict/JSON 串/list/脏输入）、
`build` 跑 44 事件确定性主会话时间线（事件计数
`digit=10/operator=5/dot=2/equals=13/text=6/clear=4/history_pick=3/backspace=1`，
终态 `0.333333333333`、历史 6 条）、`render` 产出布局树 + 说明文本 + 可运行 HTML、
`validate` 10 项验收全过且能拒绝坏表达式/越界配置、`metrics` 汇总关键数字、
`audit` 6 条修复检查与事件计数、`fallback` 16/16 脏输入安全结构化、
`determinism` 双跑指纹一致、`replay` canonical 与 build 快照逐字相等并容忍未知事件。

## 运行

```bash
python -m pytest -q            # 15 契约 + 71 行为断言，共 86 passed
python web/calc.py             # 15 个入口的冒烟输出
python3 /home/zhangfeng/feedback/calculator_selfcheck/behavior_check.py
                               # 128 项独立行为自检（ALL PASS）
# 浏览器直接打开 web/calculator.html：
#   点键 / 物理键盘输入；六个“验证用例”芯片一键装载题面场景；
#   点历史项回填编辑；localStorage 持久化（不可用时仅内存）。
```

初始状态：15 个用例全部失败（函数均抛出 `NotImplementedError`）；实现后全部通过。
