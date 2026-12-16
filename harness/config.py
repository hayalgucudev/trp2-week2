"""
config.py - settings, read from environment variables each time they are used
(so tests can change them, and you can edit the secret file without restarting).
"""
import os


def data_dir() -> str:
    return os.environ.get("DATA_DIR", "data")


def port() -> int:
    return int(os.environ.get("PORT", "8080"))


def repo_url() -> str:
    return os.environ.get("REPO_URL", "https://github.com/hayalgucudev/trp2-week2")


def harness_version() -> str:
    return os.environ.get("HARNESS_VERSION", "0.1.0")


def commit_sha() -> str:
    return os.environ.get("GIT_COMMIT", "0000000000000000000000000000000000000000")


def secret() -> str:
    """The registration secret Sim Hours shows you ONCE. Put it in SIMHOURS_SECRET,
    or in the file data/secret.txt (read on every call, so no restart is needed)."""
    for name in ("SIMHOURS_SIGNING_SECRET", "SIMHOURS_SECRET"):
        s = os.environ.get(name, "").strip()
        if s:
            return s
    try:
        with open(os.path.join(data_dir(), "secret.txt"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def allow_unsigned() -> bool:
    """Local testing only. NEVER set this on the public server."""
    return os.environ.get("ALLOW_UNSIGNED", "") == "1"


def deliver_budget_seconds() -> float:
    """How long one delivery may spend retrying a flaky service (deadline is 120s)."""
    return float(os.environ.get("DELIVER_BUDGET", "40"))


def amount_unit() -> str:
    """The Halden Trail world (2.0.0) uses US CENTS in every tool. Set AMOUNT_UNIT=dollars to change."""
    return os.environ.get("AMOUNT_UNIT", "cents")


def policy_tz() -> str:
    """Date rules are evaluated in this time zone (the scenario runs on US Eastern time)."""
    return os.environ.get("POLICY_TZ", "America/New_York")


def public_url() -> str:
    """Your public https address (the tunnel). Used for the webhook address in the release record."""
    return os.environ.get("PUBLIC_URL", "").rstrip("/")
