"""High-signal local checks. Never print matched text or secrets."""
from pathlib import Path
import re
import subprocess
import sys

PATTERNS = {
    "private-key": rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    "provider-key": rb"(?<![\w-])(?:sk-(?:proj-|svcacct-)?|(?:mozg|mzg|mz)[_-]|gh[pousr]_|github_pat_|xox[baprs]-|sk_live_)[\w-]{16,}",
    "cloud-key": rb"\b(?:(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{33,})",
    "jwt": rb"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}",
    "auth": rb"(?i)\b(?:bearer|basic)[ \t]+[A-Za-z0-9+_/=.-]{20,}",
    "credentials-url": rb"(?i)\b[a-z][a-z0-9+.-]*://[^\s/:@]{1,60}:[^\s/@]{3,}@",
    "credential": rb"""(?i)(?:api[_-]?key|access[_-]?token|password|passwd|secret|private[_-]?key|auth[_-]?token|client[_-]?secret)["']?[ \t]*[:=][ \t]*["']?[\w+/=-]{18,}""",
}
RULES = {kind: re.compile(value) for kind, value in PATTERNS.items()}


def findings(path, content):
    name = path.name.lower()
    if (name == ".env" or name.startswith(".env.") and name != ".env.example"
            or name in (".netrc", ".npmrc", "id_rsa", "id_ed25519")
            or path.suffix.lower() in (".p12", ".pfx", ".key")):
        yield "credential-file"
    for label, rule in RULES.items():
        if rule.search(content):
            yield label


def main():
    files = subprocess.check_output(["git", "ls-files", "-z"]).split(b"\0")[:-1]
    if not files:
        raise SystemExit("No tracked files")
    count = 0
    for index, name in enumerate(files, 1):
        path = Path(name.decode("utf-8"))
        if path.is_symlink() or not path.is_file():
            raise SystemExit("Unexpected tracked file type")
        for label in findings(path, path.read_bytes()):
            count += 1
            print(f"Review tracked file #{index}: {label} [REDACTED]", file=sys.stderr)
    print(f"Checked {len(files)} tracked files, findings: {count}")
    return int(bool(count))


if __name__ == "__main__":
    sys.exit(main())
