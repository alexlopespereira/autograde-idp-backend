"""Translate a small TaskFlow dialect to data. Never import or run a submission."""

import ast
import re
import unicodedata
from datetime import date
from urllib.parse import parse_qsl

from .runtime import ENDPOINTS, api_url, normalize
from .transform import apply_plan


def require(condition, message):
    if not condition:
        raise ValueError(message)


class StripImports(ast.NodeTransformer):
    def visit_Import(self, node):
        return None

    visit_ImportFrom = visit_Import


def _name_parts(value, exercise):
    """Normalize only the human suffix. Never use it to select a student or resource."""
    prefix = f"exercicio-{exercise}-"
    if not isinstance(value, str) or not value.startswith(prefix):
        return []
    suffix = unicodedata.normalize("NFD", value[len(prefix) :])
    suffix = "".join(c for c in suffix if not unicodedata.combining(c)).upper()
    if len(suffix) > 180 or not re.fullmatch(r"[A-Z0-9]+(?:[-_ ]+[A-Z0-9]+)*", suffix):
        return []
    return re.split(r"[-_ ]+", suffix)


def _matches_roster(parts, expected, exercise):
    if not parts:
        return False
    if expected is None:
        return True
    roster = _name_parts(expected, exercise)
    if parts == roster:
        return True
    # Allow omitted names and initials, preserving order and one real name.
    remaining = iter(roster)
    complete = False
    for part in parts:
        for word in remaining:
            if part == word or (len(part) == 1 and word.startswith(part)):
                complete |= (
                    part == word
                    and len(word) > 1
                    and word not in {"DA", "DE", "DO", "DAS", "DOS"}
                )
                break
        else:
            return False
    return complete


def parse_submission(text, exercise, expected=None):
    require(isinstance(text, str) and len(text.encode()) <= 8192, "Use até 8 KiB.")
    try:
        module = ast.parse(text)
        require(sum(1 for _ in ast.walk(module)) <= 650, "Simplifique o arquivo.")
        stack = [(module, 0)]
        while stack:
            node, level = stack.pop()
            require(level <= 35, "Reduza os níveis de expressões.")
            stack.extend((child, level + 1) for child in ast.iter_child_nodes(node))
        StripImports().visit(module)
    except (SyntaxError, RecursionError, ValueError) as exc:
        raise ValueError(
            f"Revise a sintaxe e o tamanho do arquivo. Linha {getattr(exc, 'lineno', '?')}."
        ) from None
    error = "Use @dag(dag_id=..., schedule=None, catchup=False) e chame a DAG uma vez."
    etl = exercise != "7.1"
    # Resolve only the literal name supplied in the starter. Never evaluate Python.
    binding = "TABELA_DESTINO" if etl else "NOME_DAG"
    name_assignment = None
    if len(module.body) == 3:
        name_assignment = module.body[0]
        require(
            isinstance(name_assignment, ast.Assign)
            and len(name_assignment.targets) == 1
            and isinstance(name_assignment.targets[0], ast.Name)
            and name_assignment.targets[0].id == binding
            and isinstance(name_assignment.value, ast.Constant)
            and isinstance(name_assignment.value.value, str),
            error,
        )
        if not etl:
            module.body.pop(0)
    require(len(module.body) == 2 + etl, error)
    fn, start = module.body[-2:]
    require(isinstance(fn, ast.FunctionDef) and len(fn.decorator_list) == 1, error)
    deco = fn.decorator_list[0]
    require(isinstance(deco, ast.Call), error)
    keys = {kw.arg: kw.value for kw in deco.keywords}
    require(
        len(deco.keywords) == 3 and set(keys) == {"dag_id", "schedule", "catchup"},
        error,
    )
    ident = keys["dag_id"]
    if (
        isinstance(ident, ast.Name)
        and ident.id == binding
        and name_assignment is not None
    ):
        ident = name_assignment.value
    parts = (
        _name_parts(ident.value, exercise) if isinstance(ident, ast.Constant) else []
    )
    require(
        _matches_roster(parts, expected, exercise),
        f"Use dag_id {expected or 'exercicio-' + exercise + '-MEU-NOME'}. "
        "Pode omitir sobrenomes ou usar iniciais na ordem da matrícula. "
        "Mantenha ao menos um nome por extenso. Aceitamos hífen e sublinhado.",
    )
    if name_assignment is not None:
        require(
            _name_parts(name_assignment.value.value, exercise) == parts,
            f"Use o mesmo nome em {binding} e dag_id.",
        )
    deco.keywords = [ast.keyword(arg=k, value=keys[k]) for k in ("schedule", "catchup")]
    shell = ast.parse(
        "@dag(schedule=None, catchup=False)\ndef pipeline(): pass\npipeline()"
    )
    require(fn.name not in {"dag", "task", "extrair", "transformar", "publicar"}, error)
    shell.body[0].name = shell.body[1].value.func.id = fn.name
    shell.body[0].body = fn.body
    require(
        ast.dump(shell.body[0]) == ast.dump(fn)
        and ast.dump(start) == ast.dump(shell.body[1]),
        error,
    )
    return module


def called(node, dotted):
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    parts = dotted.split(".")
    for part in reversed(parts[1:]):
        if not isinstance(func, ast.Attribute) or func.attr != part:
            return False
        func = func.value
    return isinstance(func, ast.Name) and func.id == parts[0]


def arguments(call, positional, optional=()):
    error = (
        "Revise os argumentos da chamada. Não use *args, **kwargs ou parâmetros extras."
    )
    require(len(call.args) <= len(positional), error)
    result = dict(zip(positional, call.args, strict=False))
    for kw in call.keywords:
        require(kw.arg in (*positional, *optional) and kw.arg not in result, error)
        result[kw.arg] = kw.value
    require(set(positional) <= result.keys(), error)
    return result


def assignment(stmt, env, *, pipeline=False):
    error = f"Linha {stmt.lineno}. Use uma atribuição simples e um nome novo."
    require(
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name),
        error,
    )
    key = stmt.targets[0].id
    require(
        key not in env
        and key
        not in {
            "requests",
            "bigquery",
            "TABELA_DESTINO",
            "extrair",
            "transformar",
            "publicar",
        }
        and (pipeline or key != "linhas"),
        error,
    )
    return key, stmt.value


def literal(node, env):
    error = "Use apenas constantes para a URL e os parâmetros da API."
    if isinstance(node, ast.Name) and node.id in env:
        return env[node.id]
    if isinstance(node, ast.Constant) and type(node.value) in (str, int):
        return node.value
    if isinstance(node, ast.Dict):
        result = {}
        for k, v in zip(node.keys, node.values, strict=True):
            key = literal(k, env)
            value = literal(v, env)
            require(
                isinstance(key, str)
                and key not in result
                and type(value) in (str, int),
                error,
            )
            result[key] = value
        return result
    raise ValueError(error)


def request_plan(call, env, source):
    error = "Faça um GET no endereço da atividade usando os parâmetros do enunciado."
    if called(call, "requests.request"):
        args = arguments(
            call, ("method", "url"), ("params", "timeout", "allow_redirects")
        )
        require(literal(args["method"], env) == "GET", error)
    else:
        require(called(call, "requests.get"), error)
        if len(call.args) == 2:
            args = arguments(call, ("url", "params"), ("timeout", "allow_redirects"))
        else:
            args = arguments(call, ("url",), ("params", "timeout", "allow_redirects"))
    if "allow_redirects" in args:
        flag = args["allow_redirects"]
        require(isinstance(flag, ast.Constant) and flag.value is False, error)
    timeout = literal(args["timeout"], env) if "timeout" in args else 5
    require(
        type(timeout) is int and 1 <= timeout <= 5, "Use timeout de 1 a 5 segundos."
    )
    url = literal(args["url"], env)
    endpoint, expected = ENDPOINTS[source]
    require(
        isinstance(url, str) and "#" not in url and url.partition("?")[0] == endpoint,
        error,
    )
    try:
        query = parse_qsl(
            url.partition("?")[2],
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=4,
        )
    except ValueError:
        raise ValueError(error) from None
    params = literal(args["params"], env) if "params" in args else {}
    require(isinstance(params, dict), error)
    query.extend((k, str(v)) for k, v in params.items())
    require(len(query) == len(expected) and dict(query) == expected, error)
    # Re-encode matched values. No submitted URL, headers or redirect target survives.
    return api_url(source), timeout


def extract(body, source):
    error = "Em extrair, faça uma única chamada GET e devolva resposta.json()."
    env, response, payload, plan = {}, None, None, None
    for i, stmt in enumerate(body):
        tail = i == len(body) - 1
        if tail:
            require(isinstance(stmt, ast.Return), error)
            value = stmt.value
            if isinstance(value, ast.Name) and value.id == payload:
                return plan
            key = None
        elif (
            isinstance(stmt, ast.Expr)
            and response
            and called(stmt.value, response + ".raise_for_status")
        ):
            arguments(stmt.value, ())
            continue
        else:
            key, value = assignment(stmt, env)
            require(key not in (response, payload), error)
        as_json = (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "json"
        )
        if as_json:
            arguments(value, ())
            value = value.func.value
            if isinstance(value, ast.Name) and value.id == response:
                if tail:
                    return plan
                payload = key
                continue
        if isinstance(value, ast.Call):
            require(plan is None, error)
            plan = request_plan(value, env, source)
            if tail and as_json:
                return plan
            if as_json:
                payload = key
            else:
                response = key
        else:
            require(not tail and not as_json, error)
            env[key] = literal(value, env)
    raise ValueError(error)


def check_config(value):
    error = 'Use bigquery.LoadJobConfig(write_disposition="WRITE_TRUNCATE").'
    require(called(value, "bigquery.LoadJobConfig"), error)
    params = arguments(value, (), ("write_disposition", "create_disposition"))
    require("write_disposition" in params, error)
    for k, node in params.items():
        group, value = (
            ("WriteDisposition", "WRITE_TRUNCATE")
            if k == "write_disposition"
            else ("CreateDisposition", "CREATE_NEVER")
        )
        require(
            ast.dump(node)
            in {
                ast.dump(ast.Constant(value=value)),
                ast.dump(ast.parse(f"bigquery.{group}.{value}", mode="eval").body),
            },
            error,
        )


def publish(body):
    error = "Crie o cliente da aula, carregue linhas em TABELA_DESTINO e aguarde job.result()."
    client = config = job = None
    env = set()
    for index, stmt in enumerate(body):
        if index == len(body) - 1:
            require(isinstance(stmt, (ast.Expr, ast.Return)), error)
            call = stmt.value
            require(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "result",
                error,
            )
            arguments(call, ())
            if job:
                require(
                    isinstance(call.func.value, ast.Name) and call.func.value.id == job,
                    error,
                )
                return
            key, value = None, call.func.value
        else:
            key, value = assignment(stmt, env)
            env.add(key)
        if key and called(value, "bigquery.Client"):
            require(client is None, error)
            args = arguments(value, (), ("project", "location"))
            require(
                {k: literal(v, {}) for k, v in args.items()}
                == {"project": "idp-airflow-lab-2026", "location": "us-central1"},
                error,
            )
            client = key
        elif key and called(value, "bigquery.LoadJobConfig"):
            require(config is None, error)
            check_config(value)
            config = key
        else:
            require(
                client
                and job is None
                and called(value, client + ".load_table_from_json"),
                error,
            )
            args = arguments(value, ("json_rows", "destination"), ("job_config",))
            for arg, expected in (
                ("json_rows", "linhas"),
                ("destination", "TABELA_DESTINO"),
            ):
                require(
                    isinstance(args[arg], ast.Name) and args[arg].id == expected, error
                )
            cfg = args.get("job_config")
            if config:
                require(isinstance(cfg, ast.Name) and cfg.id == config, error)
            else:
                check_config(cfg)
            if key is None:
                return
            job = key
    raise ValueError(error)


class Transform:
    """Lower supported expressions to inert operations with anonymous local slots."""

    def __init__(self, source):
        self.slots = {"dados": 0}
        self.metric = "preco_usd" if source == "coingecko" else "quantidade"
        self.loops = 0

    def slot(self, key):
        require(
            key
            not in {
                "datetime",
                "timezone",
                "timedelta",
                "fim_utc",
                "sorted",
                "str",
                "dados",
            },
            "Escolha outro nome para a variável.",
        )
        return self.slots.setdefault(key, len(self.slots))

    def loop(self, target, it, depth):
        self.loops += 1
        require(
            depth == 0 and self.loops <= 3,
            "Use até três laços simples, sem aninhamento.",
        )
        seq = self.expr(it)
        names = target.elts if isinstance(target, ast.Tuple) else [target]
        require(
            1 <= len(names) <= 2 and all(isinstance(n, ast.Name) for n in names),
            "Revise o índice do laço.",
        )
        return [self.slot(n.id) for n in names], seq

    def expr(self, n):
        error = f"Linha {n.lineno}. Operação fora das regras de transformar. Confira o tutorial."
        if isinstance(n, ast.Name) and n.id in self.slots:
            return ("var", self.slots[n.id])
        if isinstance(n, ast.Constant):
            require(
                type(n.value) is str
                and n.value in {"prices", "results", "time", "count"},
                error,
            )
            return ("field", n.value)
        if isinstance(n, ast.Subscript):
            return ("read", self.expr(n.value), self.expr(n.slice))
        if isinstance(n, ast.Dict) and not n.keys:
            return ("map",)
        if isinstance(n, ast.List) and not n.elts:
            return ("list",)
        if isinstance(n, ast.Dict):
            require(
                len(n.keys) == 2
                and all(
                    isinstance(k, ast.Constant) and isinstance(k.value, str)
                    for k in n.keys
                ),
                error,
            )
            pairs = {k.value: v for k, v in zip(n.keys, n.values, strict=True)}
            require(set(pairs) == {"dia", self.metric}, error)
            return ("row", self.expr(pairs["dia"]), self.expr(pairs[self.metric]))
        if isinstance(n, ast.Compare):
            ops = {ast.Lt: "lt", ast.LtE: "le", ast.Gt: "gt", ast.GtE: "ge"}
            require(all(type(op) in ops for op in n.ops), error)
            return (
                "compare",
                [ops[type(op)] for op in n.ops],
                [self.expr(v) for v in [n.left, *n.comparators]],
            )
        if isinstance(n, ast.BoolOp) and isinstance(n.op, ast.And):
            return ("and", [self.expr(v) for v in n.values])
        if (
            isinstance(n, ast.BinOp)
            and isinstance(n.op, ast.Sub)
            and called(n.right, "timedelta")
        ):
            days = arguments(n.right, ("days",))["days"]
            require(isinstance(days, ast.Constant) and days.value == 7, error)
            return ("week", self.expr(n.left))
        if called(n, "fim_utc"):
            arguments(n, ())
            return ("end",)
        for op in ("sorted", "str"):
            if called(n, op):
                require(len(n.args) == 1 and not n.keywords, error)
                return (op, self.expr(n.args[0]))
        if called(n, "datetime.fromtimestamp"):
            args = arguments(n, ("timestamp", "tz"))
            stamp = args["timestamp"]
            require(
                ast.dump(args["tz"])
                == ast.dump(ast.parse("timezone.utc", mode="eval").body),
                error,
            )
            require(
                isinstance(stamp, ast.BinOp)
                and isinstance(stamp.op, ast.Div)
                and isinstance(stamp.right, ast.Constant)
                and stamp.right.value == 1000,
                error,
            )
            return ("stamp", self.expr(stamp.left))
        if called(n, "datetime.strptime"):
            args = arguments(n, ("date_string", "format"))
            require(
                isinstance(args["format"], ast.Constant)
                and args["format"].value == "%Y%m%d",
                error,
            )
            return ("parse", self.expr(args["date_string"]))
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr in {"date", "isoformat", "items"}
        ):
            arguments(n, ())
            return (n.func.attr, self.expr(n.func.value))
        raise ValueError(error)

    def block(self, body, depth=0):
        result = []
        for node in body:
            error = f"Linha {node.lineno}. Use atribuições, for, if e return."
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                value = self.expr(node.value)
                if isinstance(target, ast.Name):
                    result.append(("set", self.slot(target.id), value))
                elif isinstance(target, ast.Subscript):
                    result.append(
                        ("put", self.expr(target.value), self.expr(target.slice), value)
                    )
                else:
                    raise ValueError(error)
            elif isinstance(node, ast.For) and not node.orelse:
                slots, seq = self.loop(node.target, node.iter, depth)
                result.append(("for", slots, seq, self.block(node.body, depth + 1)))
            elif isinstance(node, ast.If) and not node.orelse:
                result.append(
                    ("if", self.expr(node.test), self.block(node.body, depth + 1))
                )
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                call = node.value
                require(
                    isinstance(call.func, ast.Attribute)
                    and call.func.attr == "append"
                    and len(call.args) == 1
                    and not call.keywords,
                    error,
                )
                result.append(
                    ("append", self.expr(call.func.value), self.expr(call.args[0]))
                )
            else:
                raise ValueError(error)
        return result

    def build(self, body):
        require(
            body and isinstance(body[-1], ast.Return) and body[-1].value is not None,
            "Devolva as sete linhas em transformar.",
        )
        result = self.block(body[:-1])
        final = body[-1].value
        if isinstance(final, ast.ListComp):
            require(len(final.generators) == 1, "Use uma compreensão simples.")
            gen = final.generators[0]
            require(
                not gen.is_async and not gen.ifs,
                "Use um laço simples para filtrar datas.",
            )
            slots, seq = self.loop(gen.target, gen.iter, 0)
            result.extend(
                [
                    ("set", -1, ("list",)),
                    (
                        "for",
                        slots,
                        seq,
                        [("append", ("var", -1), self.expr(final.elt))],
                    ),
                ]
            )
            return result, ("var", -1)
        return result, self.expr(final)


def check_sample(source, plan):
    # Vary values, ordering, time boundaries and intraday observations.
    for end in (date(2026, 1, 4), date(2024, 3, 2)):
        if source == "coingecko":
            raw = {
                "prices": [
                    [
                        (end.toordinal() - date(1970, 1, 1).toordinal() - i) * 86400000
                        + h,
                        100 + i + h / 1000,
                    ]
                    for i in range(9)
                    for h in (81000000, 1)
                ]
            }
        else:
            raw = {
                "results": [
                    {"time": f"202501{i:02d}", "count": (i - 6) * end.day}
                    for i in range(12, 5, -1)
                ]
            }
        expected = normalize(source, raw, end)
        try:
            apply_plan(plan, source, raw, end, expected)
        except (
            TypeError,
            IndexError,
            KeyError,
            ValueError,
            ArithmeticError,
            OSError,
        ) as exc:
            raise ValueError(
                "Amostra incorreta. Confira datas, ordem, campos e valores dos sete dias."
            ) from exc


def pipeline_plan(module, source):
    fn = module.body[-2]
    error = (
        "Defina as três tarefas @task extrair(), transformar(dados) e publicar(linhas)."
    )
    require(len(fn.body) >= 4, error)
    bodies = {}
    for node in fn.body[:3]:
        require(
            isinstance(node, ast.FunctionDef)
            and node.name in {"extrair", "transformar", "publicar"}
            and node.name not in bodies,
            error,
        )
        arg = {"extrair": "", "transformar": "dados", "publicar": "linhas"}[node.name]
        shell = ast.parse(f"@task\ndef {node.name}({arg}): pass").body[0]
        shell.body = node.body
        require(ast.dump(node) == ast.dump(shell), error)
        bodies[node.name] = node.body
    chain = "Encadeie publicar(transformar(extrair())) uma vez. Pode usar variáveis intermediárias."
    steps = []
    last = None
    env = set()

    def follow(call):
        if isinstance(call, ast.Name) and call.id == last:
            return
        require(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and not call.keywords,
            chain,
        )
        name = call.func.id
        require(name in bodies and len(call.args) == int(name != "extrair"), chain)
        if call.args:
            follow(call.args[0])
        steps.append(name)

    for stmt in fn.body[3:-1]:
        key, value = assignment(stmt, env, pipeline=True)
        require(key not in env and isinstance(value, ast.Call), chain)
        follow(value)
        env.add(key)
        last = key
    require(
        isinstance(fn.body[-1], ast.Expr) and called(fn.body[-1].value, "publicar"),
        chain,
    )
    follow(fn.body[-1].value)
    require(steps == ["extrair", "transformar", "publicar"], chain)
    request = extract(bodies["extrair"], source)
    publish(bodies["publicar"])
    transform = Transform(source).build(bodies["transformar"])
    check_sample(source, transform)
    return request, transform
