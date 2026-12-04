import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from scripts import audit_planilhas as audit

BASE = "https://private.example.invalid/course"
ROSTER = "https://private.example.invalid/roster"
STUDENT = "student@example.invalid"
NAME = "Synthetic Student"
CLASS = "SYNTHETIC-01"
CSV = f"email,nome,turma,github_username\n{STUDENT},{NAME},{CLASS},student-test\n"


class AuditPrivacyTest(unittest.TestCase):
    def run_audit(self, handler, expected, message, *mode):
        env = {"ROSTER_URL": ROSTER, "EXERCISES_BASE_URL": BASE}
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(audit, "http_get", handler),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            status = audit.run_cli(["audit", *mode])
        self.assertEqual(status, expected)
        stdout = out.getvalue()
        self.assertIn(message, stdout)
        self.assertEqual(err.getvalue(), "")
        for value in (STUDENT, NAME, CLASS, "student-test", BASE, ROSTER, "private-marker"):
            self.assertNotIn(value, stdout)

    def test_student_without_calendar(self):
        self.run_audit(
            lambda url: (200, CSV) if url == ROSTER else (404, ""),
            1, "1 aluno(s) sem NENHUMA turma", "roster",
        )

    def test_account_lookup_mismatch(self):
        with patch.object(audit, "parse_roster", return_value={}):
            self.run_audit(
                lambda url: (200, CSV), 1, "1 conta(s) da planilha NAO resolvem", "roster",
            )

    def test_duplicate_roster_error_for_both_modes(self):
        duplicate = CSV + f"{STUDENT},{NAME},{CLASS},student-test\n"
        for mode in ("roster", "calendario"):
            with self.subTest(mode=mode):
                self.run_audit(lambda url: (200, duplicate), 1, "parser RECUSA o CSV", mode)

    def test_invalid_calendar_content(self):
        def get(url):
            return (200, CSV) if url == ROSTER else (200, "turma: [private-marker")
        self.run_audit(get, 1, "1 calendario(s) recusado(s)")

    def test_network_error_redacts_url(self):
        def get(url):
            raise OSError(url)
        self.run_audit(get, 2, "A auditoria nao concluiu")

    def test_valid_roster_still_passes(self):
        self.run_audit(lambda url: (200, CSV), 0, "Nada fatal.", "roster")
