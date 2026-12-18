"""Accept only a closed Python grammar. Never import a student's file."""

import ast
import hmac
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from .grammar import parse_submission, pipeline_plan

START = datetime.fromisoformat("2026-12-18T18:30:00-03:00")
END = datetime.fromisoformat("2026-12-20T23:59:00-03:00")
SOURCES = {"7.1": "hello", "7.2": "coingecko", "7.3": "openfda"}
PREFIX = {"7.1": "hello", "7.2": "btc", "7.3": "fda"}
FILES = {"7.1": "minha_primeira_dag.py", "7.2": "bitcoin.py", "7.3": "openfda.py"}
HELLO = """from airflow.sdk import dag, task


@dag(dag_id="exercicio-7.1-ALUNO-TESTE", schedule=None, catchup=False)
def minha_primeira_dag():
    @task
    def apresentar():
        print("Olá! Meu nome é Aluno.")

    apresentar()


minha_primeira_dag()
"""
# Students using the earlier guide can still submit its exact template.
_LEGACY_HELLO = """from airflow.sdk import dag, task


@dag(dag_id="exercicio-7.1-ALUNO-TESTE", schedule=None, catchup=False)
def minha_primeira_dag():
    @task
    def apresentar(nome):
        print(f"Olá! Meu nome é {nome}.")

    apresentar("{{ dag_run.conf['nome'] }}")


minha_primeira_dag()
"""


def dag_name(exercise, full_name):
    """Derive the classroom display name from the private roster only."""
    if exercise not in PREFIX:
        raise ValueError("Exercício inválido.")
    text = unicodedata.normalize("NFKD", full_name or "")
    folded = "".join(c for c in text if not unicodedata.combining(c)).upper()
    slug = re.sub(r"[^A-Z0-9]+", "_", folded).strip("_")
    if not slug or len(slug) > 180:
        raise ValueError("Revise o nome completo na matrícula.")
    return "exercicio-" + exercise + "-" + slug.replace("_", "-")


def table_id(exercise, full_name):
    if exercise not in ("7.2", "7.3"):
        raise ValueError("Atividade sem tabela.")
    return "exercicio-" + dag_name(exercise, full_name).removeprefix(
        "exercicio-"
    ).replace(".", "_", 1).replace("-", "_")


def display_name(identifier):
    return identifier.replace("exercicio-7_", "exercicio-7.", 1).replace("_", "-")


def student_id(email, secret):
    return (
        "a"
        + hmac.new(
            secret.encode(), email.strip().lower().encode(), "sha256"
        ).hexdigest()[:16]
    )


def _check_alias(value):
    if not isinstance(value, str) or not value.isalpha() or len(value) > 30:
        raise ValueError(
            "Use um primeiro nome ou apelido de até 30 letras, visível à turma."
        )
    return value


def _greeting(tree, legacy_name):
    """Accept exactly one literal greeting, or the original parameterized task."""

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

    message = 'Use @task sem parâmetros, print("Olá! Meu nome é Alex.") e a chamada apresentar().'
    if legacy_name:
        _check_alias(legacy_name)
    actual = canonical(tree)
    if actual == canonical(parse_submission(_LEGACY_HELLO, "7.1")):
        return _check_alias(legacy_name)
    literals = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    if len(literals) != 1:
        raise ValueError(message)
    match = re.fullmatch(r"Olá! Meu nome é (.+)\.", literals[0].value)
    if not match:
        raise ValueError(message)
    alias = _check_alias(match.group(1))
    literals[0].value = "Olá! Meu nome é Aluno."
    if ast.dump(tree) != canonical(parse_submission(HELLO, "7.1")):
        raise ValueError(message)
    return alias


def private_greeting(code, alias):
    """Personalize only the trusted task sent to Composer, keeping GitHub anonymous."""
    marker = 'print("Olá! Meu nome é Aluno.")'
    if code.count(marker) != 1:
        raise ValueError("Versão da tarefa de apresentação inválida.")
    return code.replace(marker, f'print("Olá! Meu nome é {_check_alias(alias)}.")')


def validate(exercise, source, name="", times=(), now=None, *, full_name=None):
    return validate_submission(exercise, source, name, times, now, full_name=full_name)[
        0
    ]


def validate_submission(
    exercise, source, name="", times=(), now=None, *, full_name=None
):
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
    expected_name = dag_name(exercise, full_name) if full_name is not None else None
    tree = parse_submission(source, exercise, expected_name)
    alias = ""
    if exercise == "7.1":
        alias = _greeting(tree, name)
    else:
        pipeline_plan(tree, SOURCES[exercise])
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
    return sorted(schedule), alias


def render(exercise, student, revision, source=None, *, full_name=None):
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
        expected_name = dag_name(exercise, full_name) if full_name is not None else None
        request, transform = pipeline_plan(
            parse_submission(source, exercise, expected_name), SOURCES[exercise]
        )
        header += "REQUEST = " + repr(request) + "\n"
        header += "TRANSFORM = " + repr(transform) + "\n"
        header += Path(__file__).with_name("transform.py").read_text() + "\n"
        body = template.replace("# DAG_FACTORY", decorator)
        decorator = ""
    code = header + decorator + body
    compile(code, dag_id, "exec")
    return dag_id, code
