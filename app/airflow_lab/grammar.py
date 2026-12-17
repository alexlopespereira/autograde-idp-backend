"""Validate data dependencies without loading, compiling or evaluating student code."""

import ast

AGGREGATES = {"coingecko": "ultimo_preco_diario", "openfda": "contar_por_dia"}


def pipeline_steps(tree, source):
    aggregate = AGGREGATES[source]
    required = {"extrair", "publicar", "validar"}
    allowed = required | {aggregate}
    if len(tree.body) != 4:
        raise ValueError("Use dois imports, uma função @dag e uma chamada da DAG.")
    first, second, fn, start = tree.body
    imports = {}
    for item in (first, second):
        if not isinstance(item, ast.ImportFrom) or item.level or any(x.asname for x in item.names):
            raise ValueError("Importe dag de airflow.sdk e as tarefas de aula07 sem apelidos.")
        names = {x.name for x in item.names}
        if len(names) != len(item.names):
            raise ValueError("Import repetido.")
        imports[item.module] = names
    if imports.get("airflow.sdk") != {"dag"} or imports.get("aula07") not in (required, allowed):
        raise ValueError(
            f"Importe dag de airflow.sdk e apenas {', '.join(sorted(allowed))} de aula07."
        )
    if not isinstance(fn, ast.FunctionDef) or fn.name in allowed | {"dag"}:
        raise ValueError("Defina a função da DAG sem argumentos, com nome próprio.")
    shell = ast.parse("@dag(schedule=None, catchup=False)\ndef pipeline(): pass\npipeline()")
    shell.body[0].name = shell.body[1].value.func.id = fn.name
    shell.body[0].body = fn.body
    if ast.dump(shell.body[0]) != ast.dump(fn) or ast.dump(shell.body[1]) != ast.dump(start):
        raise ValueError("Mantenha @dag(schedule=None, catchup=False) e chame a DAG uma vez.")

    steps = []
    variables = set()
    last = None

    def visit(expr):
        if isinstance(expr, ast.Name) and expr.id == last:
            return
        if not isinstance(expr, ast.Call) or not isinstance(expr.func, ast.Name):
            raise ValueError(f"Linha {expr.lineno}: use a saída da tarefa anterior.")
        op = expr.func.id
        if op not in imports["aula07"]:
            raise ValueError(f"Linha {expr.lineno}: tarefa não permitida ou ausente nos imports.")
        if op == "extrair":
            expected = ast.parse(f'extrair("{source}", dias=7)', mode="eval").body
            if steps or ast.dump(expr) != ast.dump(expected):
                raise ValueError(f'Use uma única coleta extrair("{source}", dias=7).')
        else:
            if len(expr.args) != 1 or expr.keywords:
                raise ValueError(f"Linha {expr.lineno}: passe somente a saída anterior.")
            visit(expr.args[0])
        steps.append(op)

    for stmt in fn.body[:-1]:
        if not (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            raise ValueError(f"Linha {stmt.lineno}: atribua o resultado a uma variável.")
        var = stmt.targets[0].id
        if var in variables | allowed | {fn.name, "dag"} or isinstance(stmt.value, ast.Name):
            raise ValueError("Dê um nome próprio ao resultado de cada tarefa.")
        visit(stmt.value)
        variables.add(var)
        last = var
    final = fn.body[-1]
    if not isinstance(final, ast.Expr) or not isinstance(final.value, ast.Call):
        raise ValueError("Conclua a DAG com publicar(linhas).")
    visit(final.value)
    # Keep compatibility with the original three-task starter.
    expected = ["extrair", "validar", "publicar"]
    if aggregate in imports["aula07"]:
        expected.insert(1, aggregate)
    if steps != expected:
        raise ValueError("Use uma vez cada tarefa, nesta ordem: " + " → ".join(expected))
    return steps
