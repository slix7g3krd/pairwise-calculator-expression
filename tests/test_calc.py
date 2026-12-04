import pytest
import web.calc as mod

CASES = [
    ("cal_precedence", (1,)),
    ("cal_equals_once", (1,)),
    ("cal_char_legal", (1,)),
    ("cal_history_dedupe", (1,)),
    ("cal_zero_guard", (1,)),
    ("cal_precision", (1,)),
    ("load_calc", (1,)),
    ("build_calc", (1,)),
    ("render_calc", (1,)),
    ("validate_calc", (1,)),
    ("metrics_calc", (1,)),
    ("audit_calc", (1,)),
    ("fallback_calc", (1,)),
    ("determinism_calc", (1,)),
    ("replay_calc", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
