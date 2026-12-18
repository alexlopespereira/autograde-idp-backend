"""Bounded interpreter for classroom data operations. No Python callbacks."""

import operator
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal


def apply_plan(plan, source, payload, end, expected):
    """Run the student's data operations and check every result before any write."""
    btc = source == "coingecko"
    key = "prices" if btc else "results"
    values = payload[key]
    if not 7 <= len(values) <= 500:
        raise ValueError("Volume de dados inesperado.")
    # Give the interpreter only scalar API fields. It has no access to clients or credentials.
    items = (
        [(stamp, price) for stamp, price in values]
        if btc
        else [{"time": x["time"], "count": x["count"]} for x in values]
    )
    state = {0: {key: items}}
    comparisons = {
        "lt": operator.lt,
        "le": operator.le,
        "gt": operator.gt,
        "ge": operator.ge,
    }
    budget = 60000
    maps = []
    outputs = []

    def expr(operation):
        nonlocal budget
        budget -= 1
        if budget < 0:
            raise ValueError("Transformação muito grande.")
        op, *args = operation
        if op == "var":
            return state[args[0]]
        if op == "field":
            return args[0]
        if op == "map":
            maps.append({})
            return maps[-1]
        if op == "list":
            outputs.append([])
            return outputs[-1]
        if op == "read":
            obj = expr(args[0])
            if isinstance(obj, dict):
                return obj[expr(args[1])]
        if op == "row":
            day, value = map(expr, args)
            if type(day) is str and type(value) in (int, float, str):
                return day, value
        if op == "end":
            return end
        if op == "compare":
            vals = [expr(v) for v in args[1]]
            return all(
                comparisons[k](vals[i], vals[i + 1]) for i, k in enumerate(args[0])
            )
        if op == "and":
            return all(expr(v) is True for v in args[0])
        if op in {
            "items",
            "sorted",
            "week",
            "date",
            "isoformat",
            "str",
            "parse",
            "stamp",
        }:
            value = expr(args[0])
            if (
                op == "items"
                and isinstance(value, dict)
                and any(value is m for m in maps)
            ):
                return list(value.items())
            if op == "sorted" and isinstance(value, (list, dict)):
                return sorted(value)
            if op == "week" and type(value) is date:
                return value - timedelta(days=7)
            if op == "date" and isinstance(value, datetime):
                return value.date()
            if op == "isoformat" and type(value) is date:
                return value.isoformat()
            if op == "str" and type(value) in (int, float, date):
                return str(value)
            if op == "parse" and isinstance(value, str):
                return datetime.strptime(value, "%Y%m%d")
            if op == "stamp" and type(value) in (int, float):
                return datetime.fromtimestamp(value / 1000, timezone.utc)
        raise ValueError("Expressão de transformação inválida.")

    def run(block):
        for op, *args in block:
            if op == "set":
                state[args[0]] = expr(args[1])
            elif op == "put":
                obj, day, value = map(expr, args)
                if (
                    not any(obj is m for m in maps)
                    or type(day) not in (date, str)
                    or type(value) not in (int, float, str)
                ):
                    raise ValueError("Esperado um valor por dia.")
                obj[day] = value
            elif op == "append":
                rows, row = map(expr, args)
                if (
                    not any(rows is out for out in outputs)
                    or len(rows) >= 7
                    or type(row) is not tuple
                    or len(row) != 2
                ):
                    raise ValueError("Use no máximo sete linhas.")
                rows.append(row)
            elif op == "if":
                if expr(args[0]) is True:
                    run(args[1])
            elif op == "for":
                keys, seq, body = args
                data = expr(seq)
                if not isinstance(data, (list, dict)) or len(data) > 500:
                    raise ValueError("Iteração inválida.")
                for item in list(data):
                    if len(keys) == 1:
                        state[keys[0]] = item
                    else:
                        state[keys[0]], state[keys[1]] = item
                    run(body)
            else:
                raise ValueError("Operação inválida.")

    run(plan[0])
    result = expr(plan[1])
    if not any(result is out for out in outputs) or len(result) != 7:
        raise ValueError("Devolva uma lista com sete linhas.")
    rows = []
    for day, value in result:
        if type(day) is not str:
            raise ValueError("Use datas ISO.")
        if btc and type(value) in (int, float, str):
            amount = Decimal(str(value)).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_UP
            )
            rows.append({"dia": day, "preco_usd": str(amount)})
        elif not btc and type(value) is int:
            rows.append({"dia": day, "quantidade": value})
        else:
            raise ValueError("Tipo da métrica inválido.")
    rows.sort(key=lambda r: r["dia"])
    if rows != expected:
        raise ValueError("Confira a transformação dos sete dias.")
    return rows
