"""Regression checks for CI log hygiene with generated, non-working credentials."""
from pathlib import Path
import secrets

from ci import check_secrets


def test_empty_password_is_not_a_credential():
    assert not list(check_secrets.findings(Path(".env.example"), b"POSTGRES_PASSWORD=\nPOSTGRES_USER=insight\n"))
    assert "credential-file" in check_secrets.findings(Path(".env"), b"")


def test_secret_report_never_prints_value(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    marker = secrets.token_hex(24)
    Path("settings.txt").write_text("POSTGRES_PASSWORD=" + marker + "\n", encoding="ascii")
    monkeypatch.setattr(check_secrets.subprocess, "check_output", lambda *args: b"settings.txt\x00")
    assert check_secrets.main() == 1
    log = capsys.readouterr()
    assert marker not in log.out + log.err and "[REDACTED]" in log.err


def test_workflow_masks_temporary_password_and_keeps_it_local():
    source = (Path(__file__).resolve().parents[1] / ".github/workflows/checks.yml").read_text(encoding="utf-8")
    assert "GITHUB_ENV" not in source
    assert source.index("::add-mask::$password") < source.index('export POSTGRES_PASSWORD="$password"')


def test_ci_keeps_ddl_fixtures_outside_runtime():
    source = (Path(__file__).resolve().parents[1] / ".github/workflows/checks.yml").read_text(encoding="utf-8")
    for variable in ("migration", "runtime"):
        assert source.index(f"::add-mask::${variable}") < source.index("export MIGRATION_PASSWORD")
    assert "CHECK_COMPOSE_ROLES=1 app python -m pytest" in source
    assert "backend/tests/compose_roles.py" in source
    assert "exec -T -e RUN_DB_TESTS=1 app" not in source
    assert 'unset MIGRATION_PASSWORD APP_DB_PASSWORD' in source
