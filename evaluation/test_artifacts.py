"""Offline release checks. Never open a DB connection or start a generation."""
from .corpus import BASE, canonical, digest, read_json, verify


def test_archived_control_integrity():
    root = BASE / "results/7b"
    assert digest((root / "SHA256SUMS").read_bytes()) == "930cee1cba2d9affe112df4e9a33699f422d1e98b8e9194b12ca373477479897"
    checksums = (root / "SHA256SUMS").read_text(encoding="ascii").splitlines()
    expected = {"first-attempt.json", "predictions.json", "metrics.json", "quotes.json"}
    assert len(checksums) == len(expected)
    for line in checksums:
        sha, name = line.split("  ", 1)
        expected.remove(name)
        assert digest((root / name).read_bytes()) == sha, name

    lock_path = BASE / "gold.7b.lock.json"
    assert digest(lock_path.read_bytes()) == "eb3c4198fa98f35147e263d4131c8b5ea76da7e79014d8efd1a73c7a46e63ab3"
    lock = read_json(lock_path)
    verify(lock)
    snapshot = read_json(root / "predictions.json")
    meta = snapshot["meta"]
    report = read_json(root / "metrics.json")
    evidence = read_json(root / "quotes.json")
    assert meta["lock_sha256"] == digest(canonical(lock))
    assert meta["sha256"] == lock["sha256"]
    assert meta["original_snapshot_sha256"] == digest((root / "first-attempt.json").read_bytes())
    assert meta["original_run_id"] == read_json(root / "first-attempt.json")["meta"]["run_id"]
    assert meta["operator_sha256"] == digest((BASE / "control_retry.py").read_bytes())
    assert report["snapshot_sha256"] == evidence["snapshot_sha256"] == digest(canonical(snapshot))
    assert report["meta"] == meta and report["usage"] == snapshot["usage"]
    assert len(snapshot["records"]) == 80 and len(evidence["links"]) == 69
