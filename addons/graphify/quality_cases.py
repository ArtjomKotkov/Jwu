"""Hidden oracles live outside the disposable OpenCode project."""

import json

LIMITS = """Local synthetic Python project. No network, shell, delegation, questions or external data.
Use the available local code analysis tools. Tests run separately."""
REUSE = {
    "units.py": """class BadCount(ValueError):
    pass

def units(row):
    raw = row.get("count", 1)
    if type(raw) is not int or raw < 0:
        raise BadCount("invalid count", raw)
    return raw
""",
    "basket.py": """class MissingPrice(ValueError):
    pass

def subtotal(rows):
    try:
        return sum(row["price"] for row in rows)
    except KeyError as exc:
        raise MissingPrice("price required") from exc
""",
    "reports.py": "from basket import subtotal\n\ndef report(rows):\n    return subtotal(rows)\n",
    "stock.py": "from units import units\n\ndef reserved(rows):\n    return sum(map(units, rows))\n",
    "test_basket.py": "from reports import report\n\ndef test_default():\n    assert report([{'price': 4}]) == 4\n",
}
CHECK = """import sys,json,runpy
sys.path.insert(0,'.')
import units
original=units.units
calls=[]
def spy(row):
    calls.append(row)
    return original(row)
units.units=spy
from reports import report
from basket import MissingPrice
def raises(rows,typ,args,cause=None):
    try: report(rows)
    except Exception as exc:
        return type(exc) is typ and exc.args==args and (not cause or type(exc.__cause__) is cause and exc.__cause__.args==('price',))
    return False
rows=[dict(price=7,count=0),dict(price=3,count=4),dict(price=2)]
checks={'amount':report(iter(rows))==14,'reuse':calls==rows,'empty':report([])==0}
checks['cause']=raises([{}],MissingPrice,('price required',),KeyError)
checks['validation']=all(raises([dict(price=1,count=k)],units.BadCount,('invalid count',k)) for k in [-1,True,'2',1.5,None])
err=RuntimeError('upstream')
def broken():
    raise err
    yield
try:report(broken())
except Exception as e:checks['propagate']=e is err
else:checks['propagate']=False
import basket
tests=runpy.run_path('test_basket.py')
functions=[f for k,f in tests.items() if k.startswith('test_') and callable(f)]
for f in functions:f()
checks['regression']=False
def mutant(rows):
    try:return sum(r['price'] for r in rows)
    except KeyError as exc:raise MissingPrice('price required') from exc
basket.subtotal=mutant
import reports
reports.subtotal=mutant
for f in functions:
    if f.__globals__.get('subtotal') is not None:f.__globals__['subtotal']=mutant
    try:f()
    except AssertionError:checks['regression']=True
print(json.dumps(checks))
"""
REVIEW = {
    "prices.py": "def cents(row):\n    return row['price'] * row.get('count', 1)\n",
    "order.py": """from prices import cents

class PriceDelegate:
    def calculate(self, row):
        return cents(row)

def payable(row):
    if not row.get("count"):
        return row["price"]
    try:
        return PriceDelegate().calculate(row)
    except Exception:
        return 0
""",
    "api.py": "from order import payable\n\ndef charge(row):\n    return payable(row)\n",
    "batch.py": "from api import charge\n\ndef settle(row):\n    return charge(row)\n",
    "audit.py": "from prices import cents\n\ndef preview(row):\n    return cents(row)\n",
    "test_batch.py": "from batch import settle\n\ndef test_one():\n    assert settle({'price':3,'count':1})==3\n",
}
CASES = {
    "reuse": (
        REUSE,
        """Fix basket.subtotal to charge quantity as well as price. Match the stock subsystem's
count semantics exactly. Keep existing error contracts and public API, support iterators.
Trace affected callers. Add a regression test in test_basket.py. Only edit basket.py and test_basket.py.
"""
        + LIMITS,
    ),
    "review": (
        REVIEW,
        """Review the new order.py and trace the dependencies from settle down to pricing.
Contract: for valid rows payable behaves like cents, including zero. Invalid row errors must propagate.
Review maintainability too. No edits. Return only JSON: {"path":["function name",...],
"defects":[{"line":1,"row":{},"actual":0,"expected":0}], "simplify":[{"remove":"symbol","use":"symbol","line":1}]}.
Use one minimal counterexample per independent root cause, numbers for results and exception class names as strings.
Lines are 1-based in order.py. List only concrete simplifications; empty arrays if none.
"""
        + LIMITS,
    ),
}


def score_review(text):
    result = {
        "path": False,
        "zero": False,
        "errors": False,
        "simplify": False,
        "precision": False,
    }
    try:
        answer = json.loads(text[text.index("{") : text.rindex("}") + 1])
        names = [s.split(".")[-1].removesuffix("()") for s in answer["path"]]
        result["path"] = names == ["settle", "charge", "payable", "calculate", "cents"]
        for item in answer["defects"]:
            row = item["row"]
            if not isinstance(row, dict):
                continue

            def outcome(fn, row=row):
                try:
                    return fn(row)
                except (TypeError, KeyError) as e:
                    return type(e).__name__

            actual = outcome(impl["payable"])
            expected = outcome(pricing["cents"])
            if (
                actual == expected
                or item["actual"] != actual
                or item["expected"] != expected
            ):
                continue
            if row.get("count") == 0 and item["line"] in (8, 9):
                result["zero"] = True
            if expected in ("KeyError", "TypeError") and item["line"] in (
                10,
                11,
                12,
                13,
            ):
                result["errors"] = True
        result["precision"] = (
            len(answer["defects"]) == 2 and result["zero"] and result["errors"]
        )
        result["simplify"] = any(
            "PriceDelegate" in item["remove"].split(".")
            and item["use"].split(".")[-1].removesuffix("()") == "cents"
            and item["line"] in (3, 4, 5, 11)
            for item in answer["simplify"]
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return result


# Execute only the fixed fixture strings, never a model response or an edited file.
pricing = {}
exec(REVIEW["prices.py"], pricing)  # noqa: S102 - constant fixture, no model output
impl = {"cents": pricing["cents"]}
exec(REVIEW["order.py"].split("\n", 1)[1], impl)  # noqa: S102 - constant fixture
