"""Accept only a closed Python grammar. Never import a student's file."""

import ast
import hmac
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from .grammar import pipeline_steps

START = datetime.fromisoformat("2026-12-18T18:30:00-03:00")
END = datetime.fromisoformat("2026-12-20T23:59:00-03:00")
SOURCES = {"7.1": "hello", "7.2": "coingecko", "7.3": "openfda"}
PREFIX = {"7.1": "hello", "7.2": "btc", "7.3": "fda"}
FILES = {"7.1": "minha_primeira_dag.py", "7.2": "bitcoin.py", "7.3": "openfda.py"}
HELLO = """from airflow.sdk import dag, task


@dag(schedule=None, catchup=False)
def minha_primeira_dag():
    @task
    def apresentar(nome):
        print(f"Olá! Meu nome é {nome}.")

    apresentar("{{ dag_run.conf['nome'] }}")


minha_primeira_dag()
"""
FLOW = """from airflow.sdk import dag
from aula07 import extrair, validar, publicar


@dag(schedule=None, catchup=False)
def pipeline():
    dados = extrair("FONTE", dias=7)
    linhas = validar(dados)
    publicar(linhas)


pipeline()
"""


def example(exercise):
    return HELLO if exercise == "7.1" else FLOW.replace("FONTE", SOURCES[exercise])


def dag_name(exercise, full_name):
    """Derive the classroom display name from the private roster only."""
    if exercise not in PREFIX:
        raise ValueError("Exercício inválido.")
    text = unicodedata.normalize("NFKD", full_name or "")
    folded = "".join(c for c in text if not unicodedata.combining(c)).upper()
    slug = re.sub(r"[^A-Z0-9]+", "_", folded).strip("_")
    if not slug or len(slug) > 180:
        raise ValueError("Revise o nome completo na matrícula.")
    return "exercicio-" + exercise + "_" + slug


def table_id(exercise, full_name):
    if exercise not in ("7.2", "7.3"):
        raise ValueError("Atividade sem tabela.")
    return dag_name(exercise, full_name).replace(".", "_", 1)


def display_name(identifier):
    return identifier.replace("exercicio-7_", "exercicio-7.", 1)


def student_id(email, secret):
    return (
        "a"
        + hmac.new(
            secret.encode(), email.strip().lower().encode(), "sha256"
        ).hexdigest()[:16]
    )


def validate(exercise, source, name="", times=(), now=None):
    if (
        exercise not in SOURCES
        or not isinstance(source, str)
        or len(source.encode()) > 8192
    ):
        raise ValueError("Exercício inválido ou arquivo maior que 8 KiB.")
    if re.search(
        r"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY|github_pat_|gh[pousr]_[A-Za-z0-9]{20,}|"
        r"(?:api[_-]?key|token|senha|password|secret)\s*[:=]\s*\S)",
        source,
    ):
        raise ValueError("Remova credenciais do arquivo, inclusive dos comentários.")
    try:
        tree = ast.parse(source)
    except (SyntaxError, RecursionError, ValueError) as exc:
        raise ValueError(
            f"Python inválido na linha {getattr(exc, 'lineno', '?')}."
        ) from None
    if sum(1 for _ in ast.walk(tree)) > 160:
        raise ValueError("Estrutura excede o modelo da aula.")
    # Normalize local identifiers, never user strings, calls, imports or attributes.
    expected = ast.parse(example(exercise))

    def canonical(module):
        defs = [n for n in ast.walk(module) if isinstance(n, ast.FunctionDef)]
        ids = [n.name for n in defs] + [
            n.id
            for n in ast.walk(module)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        ]
        reserved = {"dag", "task", "print", "extrair", "validar", "publicar", "nome"}
        if len(set(ids)) != len(ids) or reserved.intersection(ids):
            raise ValueError("Cada função e resultado deve ter nome próprio.")
        mapping = {v: f"id_{i}" for i, v in enumerate(ids)}
        for n in ast.walk(module):
            if isinstance(n, ast.FunctionDef):
                n.name = mapping[n.name]
            if isinstance(n, ast.Name) and n.id in mapping:
                n.id = mapping[n.id]
        return ast.dump(module)

    if exercise != "7.1":
        pipeline_steps(tree, SOURCES[exercise])
    elif canonical(tree) != canonical(expected):
        raise ValueError(
            'Use uma tarefa com print(f"Olá! Meu nome é {nome}.") e o parâmetro nome do modelo.'
        )
    if exercise == "7.1" and (
        not isinstance(name, str) or not name.isalpha() or len(name) > 30
    ):
        raise ValueError(
            "Escolha um primeiro nome ou apelido de até 30 letras, visível à turma."
        )
    if (
        not isinstance(times, (list, tuple))
        or len(times) > 19
        or (exercise == "7.1" and times)
    ):
        raise ValueError("Agenda incompatível com a atividade ou cota excedida.")
    now = now or datetime.now(timezone.utc)
    schedule = []
    for raw in times:
        if not isinstance(raw, str):
            raise ValueError("Use data e hora ISO com fuso.")
        t = datetime.fromisoformat(raw)
        if not t.tzinfo or not max(now, START) < t < END:
            raise ValueError(
                "Agende um horário futuro dentro da janela e informe o fuso."
            )
        schedule.append(t.astimezone(timezone.utc).isoformat())
    if len(set(schedule)) != len(schedule):
        raise ValueError("Horário repetido.")
    return sorted(schedule)


def render(exercise, student, revision, source=None):
    if not re.fullmatch("a[0-9a-f]{16}", student) or not re.fullmatch(
        "[0-9a-f]{32}", revision
    ):
        raise ValueError("Identificador inválido.")
    dag_id = PREFIX[exercise] + "_" + student
    minutes = 1 if exercise == "7.1" else 5
    header = f"""from datetime import timedelta
from pathlib import Path
from airflow.sdk import dag, task

DAG_ID = {dag_id!r}
REVISION = {revision!r}
# The display name lives only in the private Composer bucket.
_name_file = Path(__file__).with_suffix(".txt")
DISPLAY_NAME = _name_file.read_text(encoding="utf-8").strip() if _name_file.is_file() else DAG_ID
"""
    decorator = f"""
@dag(dag_id=DAG_ID, dag_display_name=DISPLAY_NAME,
     schedule=None, catchup=False, is_paused_upon_creation=False,
     max_active_runs=1, dagrun_timeout=timedelta(minutes={minutes}),
     tags=["aula07", "rev:" + REVISION])
"""
    if exercise == "7.1":
        body = HELLO[HELLO.index("def minha_primeira_dag") :].replace(
            "@task\n", "@task(retries=0, execution_timeout=timedelta(seconds=60))\n"
        )
    else:
        header += "SOURCE = " + repr(SOURCES[exercise]) + "\n"
        template = Path(__file__).with_name("runtime.py").read_text()
        steps = pipeline_steps(
            ast.parse(source or example(exercise)), SOURCES[exercise]
        )
        header += "AGGREGATE = " + repr(steps[1] if len(steps) == 4 else None) + "\n"
        body = template.replace("# DAG_FACTORY", decorator)
        decorator = ""
    code = header + decorator + body
    compile(code, dag_id, "exec")
    return dag_id, code
