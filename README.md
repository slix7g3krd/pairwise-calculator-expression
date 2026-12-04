# pairwise-calculator-expression

## 领域

应用开发

## 主题

计算器表达式与历史

## 说明

求值按优先级、等号按一次性、历史按表达式去重。

## 目录

- `web/__init__.py`
- `web/calc.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_calc.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
