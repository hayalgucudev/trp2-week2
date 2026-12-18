"""
config.py - settings, read from environment variables each time they are used
(so tests can change them, and you can edit the secret file without restarting).
"""
import os


def workdir() -> str:
    # Sandbox sets SIMHOURS_WORKDIR; all working files must live under it.
    return os.environ.get("SIMHOURS_WORKDIR", "").strip() or os.getcwd()


def data_dir() -> str:
    explicit = os.environ.get("DATA_DIR", "").strip()
    if explicit:
        return explicit
    # When running in sandbox, keep state under the sandbox workdir.
    if os.environ.get("SIMHOURS_WORKDIR", "").strip():
        return os.path.join(workdir(), "data")
    return "data"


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


def model_openai_base_url() -> str:
    # Priority: sandbox SIMHOURS_* then local HARNESS_*.
    return (os.environ.get("SIMHOURS_MODEL_OPENAI_BASE_URL", "").strip()
            or os.environ.get("HARNESS_MODEL_OPENAI_BASE_URL", "").strip()).rstrip("/")


def model_anthropic_base_url() -> str:
    return (os.environ.get("SIMHOURS_MODEL_ANTHROPIC_BASE_URL", "").strip()
            or os.environ.get("HARNESS_MODEL_ANTHROPIC_BASE_URL", "").strip()).rstrip("/")


def model_base_url() -> str:
    # Generic base URL for local use; format decides wire protocol.
    return (os.environ.get("HARNESS_MODEL_BASE_URL", "").strip()
            or model_openai_base_url() or model_anthropic_base_url()).rstrip("/")


def model_format() -> str:
    # 'openai' or 'anthropic'. Default inferred from which URL is set.
    fmt = (os.environ.get("HARNESS_MODEL_FORMAT", "").strip()
           or os.environ.get("SIMHOURS_MODEL_FORMAT", "").strip()).lower()
    if fmt in ("openai", "anthropic"):
        return fmt
    if os.environ.get("SIMHOURS_MODEL_ANTHROPIC_BASE_URL", "").strip() or os.environ.get("HARNESS_MODEL_ANTHROPIC_BASE_URL", "").strip():
        return "anthropic"
    return "openai"


def model_api_key() -> str:
    # Never write this to disk or logs. Priority: SIMHOURS then HARNESS.
    return (os.environ.get("SIMHOURS_MODEL_API_KEY", "").strip()
            or os.environ.get("HARNESS_MODEL_API_KEY", "").strip())


def model_name() -> str:
    # Optional override; sandbox may provide its own model routing.
    return (os.environ.get("SIMHOURS_MODEL", os.environ.get("SIMHOURS_MODEL_NAME", "")).strip()
            or os.environ.get("HARNESS_MODEL", "").strip())


def budget_usd() -> float | None:
    raw = os.environ.get("SIMHOURS_BUDGET_USD", "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def git_remote() -> str:
    return os.environ.get("SIMHOURS_GIT_REMOTE", "").strip()


def simhours_env_present() -> bool:
    return any(os.environ.get(k, "").strip() for k in (
        "SIMHOURS_MODEL_OPENAI_BASE_URL", "SIMHOURS_MODEL_ANTHROPIC_BASE_URL",
        "SIMHOURS_MODEL_API_KEY", "SIMHOURS_BUDGET_USD", "SIMHOURS_GIT_REMOTE",
        "SIMHOURS_WORKDIR"))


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
