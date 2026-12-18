"""Exercise one demo session across a restart of the isolated CI stack."""
import os
import subprocess
import time
from uuid import uuid4

import httpx


def main():
    project = os.environ["COMPOSE_PROJECT_NAME"]
    base = "http://127.0.0.1:" + str(int(os.environ.get("APP_PORT", "8000")))
    if not project.startswith(("pia-ci-", "pia8a-audit-")):
        raise SystemExit("Require an isolated CI Compose project")
    compose = ["docker", "compose", "-f", "compose.yaml", "-f", "compose.control.yaml"]
    files = {"file": ("sample.csv", "text\nПеревод отправлен. Статус неясен.".encode(), "text/csv")}
    data = dict(column="text", duplicate_policy="first_only", journey="phone_transfer",
                period_from="2026-01-01", period_to="2026-01-31")
    with httpx.Client(base_url=base, trust_env=False, timeout=10,
                      headers={"Origin": base, "X-Product-Insight": "1"}) as client:
        for path, state in [("live", "alive"), ("ready", "ready")]:
            assert client.get("/health/" + path).raise_for_status().json() == {"mode": "demo", "status": state}
        assert client.get("/api/v1/session").raise_for_status().json()["mode"] == "demo"
        preview = client.post("/api/v1/preview", data=data, files=files).raise_for_status().json()
        data.update(fingerprint=preview["fingerprint"], request_id=str(uuid4()),
                    expected_mode="demo", data_confirmed="true")
        run = client.post("/api/v1/runs", data=data, files=files).raise_for_status().json()
        path = "/api/v1/runs/" + run["run_id"]
        for _ in range(60):
            before = client.get(path).raise_for_status().json()
            if before["status"] not in ("queued", "running"):
                break
            time.sleep(0.5)
        assert before["mode"] == "demo" and before["status"] == "completed"
        assert before["eligible_count"] == 1 and before["groups"][0]["count"] == 1
        subprocess.run([*compose, "stop", "app", "db"], check=True)
        subprocess.run([*compose, "up", "-d", "--no-build", "--wait", "--wait-timeout", "120"], check=True)
        after = client.get(path).raise_for_status().json()
        assert (after["run_id"], after["revision"], after["groups"]) == (
            before["run_id"], before["revision"], before["groups"])
        assert after["mode"] == "demo" and after["status"] == "completed"
        print("PASS demo session, run, groups and revision after app and DB restart")


if __name__ == "__main__":
    main()
