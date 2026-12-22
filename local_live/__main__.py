"""Operator-only launcher. Neither this directory nor its credentials enter the public image."""
import argparse
import os
from pathlib import Path
import secrets
import subprocess

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "pia-local-live"
ORIGIN = "http://127.0.0.1:8011"
DB = "insight_local_live"


def compose():
    if os.getenv("RENDER") or os.getenv("DOCKER_HOST"):
        raise SystemExit("Требуется локальный Docker без DOCKER_HOST.")
    endpoint = subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True
    ).strip()
    if not endpoint.startswith(("npipe:////./pipe/", "unix:///")):
        raise SystemExit("Удалённый Docker запрещён.")
    folder = ROOT / ".local" / PROJECT
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    credentials = folder / ".env"
    if not credentials.exists():
        with credentials.open("x", encoding="ascii") as output:
            for name in ("POSTGRES_PASSWORD", "MIGRATION_PASSWORD", "APP_DB_PASSWORD"):
                output.write(f"{name}={secrets.token_hex(32)}\n")
        credentials.chmod(0o600)
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("POSTGRES", "COMPOSE_", "APP_", "LLM_", "MOZG_", "MIGRATION_", "SESSION_"))}
    env.update(POSTGRES_DB=DB, POSTGRES_USER="live_admin", APP_ORIGIN=ORIGIN, APP_PORT="8011")
    base = ["docker", "compose", "-p", PROJECT, "--env-file", str(credentials),
            "-f", str(ROOT / "compose.yaml")]

    def run(*args):
        subprocess.run([*base, *args], env=env, cwd=ROOT, check=True)

    return run


def prepare(run):
    run("build", "app")
    run("up", "-d", "--wait", "db")
    for job in ("roles", "migrate"):
        run("run", "--rm", "--no-deps", job)
    run("run", "--rm", "--no-deps", "-v", mount(), "migrate",
        "python", "-m", "local_live.server", "grant")


def mount():
    return f"{ROOT / 'local_live'}:/app/local_live:ro"


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False, description="Платный локальный разбор синтетических отзывов")
    parser.add_argument("--allow-paid", required=True, action="store_true")
    parser.add_argument("--calls", type=int, required=True, choices=range(1, 21))
    args = parser.parse_args()
    run = compose()
    prepare(run)
    run("run", "--rm", "--no-deps", "--name", PROJECT + "-web",
        "-p", "127.0.0.1:8011:8000", "-v", mount(), "app",
        "python", "-m", "local_live.server", "--allow-paid", str(args.calls))


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None
