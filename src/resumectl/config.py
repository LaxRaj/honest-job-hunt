"""Settings, workspace paths, model configuration and env loading."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

DEFAULT_MODEL = "anthropic:claude-sonnet-5-5"
# Fit scoring is high-volume classification: a fast, cheap model is plenty.
DEFAULT_FIT_MODEL = "anthropic:claude-haiku-5-5"
# Bulk side tasks in the job pipeline (form answers, role analysis, outreach drafts, bullet shortening).
DEFAULT_LIGHT_MODEL = "anthropic:claude-haiku-5-5"

# USD per million tokens (input, output), matched by substring of the model id. Cache reads cost 10% of input,
# cache writes 125%. Unknown models are logged with tokens and no price.
PRICES: dict[str, tuple[float, float]] = {
    "haiku-5-5": (0.10, 0.50),
    "sonnet-5-5": (2.0, 10.0),
    "scaledown": (0.05, 0.0),   # ScaleDown SLMs: input only, output free
}
CACHE_READ_MULT = 0.10
CACHE_WRITE_MULT = 1.25

# provider prefix -> env var holding the API key
PROVIDER_KEYS: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "google-gla": "GEMINI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "groq": "GROQ_API_KEY",
    "mistral": "MISTRAL_API_KEY",
}

TYPST_INSTALL_HINT = (
    "Install Typst for best typography: `brew install typst` (macOS), "
    "`cargo install --locked typst-cli`, or download from https://github.com/typst/typst/releases"
)


class ConfigError(RuntimeError):
    """User-facing configuration problem (missing key, missing workspace, ...)."""


def load_env(root: Path | None = None) -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover
        return
    env_file = (root or Path.cwd()) / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)


@dataclass
class Settings:
    root: Path = field(default_factory=Path.cwd)
    model: str = field(default_factory=lambda: os.environ.get("RESUMECTL_MODEL", DEFAULT_MODEL))
    fit_model: str = field(default_factory=lambda: os.environ.get("RESUMECTL_FIT_MODEL", DEFAULT_FIT_MODEL))
    light_model: str = field(default_factory=lambda: os.environ.get("RESUMECTL_LIGHT_MODEL", DEFAULT_LIGHT_MODEL))
    offline: bool = False

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def profile_path(self) -> Path:
        return self.data_dir / "profile.yaml"

    @property
    def targets_dir(self) -> Path:
        return self.data_dir / "targets"

    @property
    def builds_dir(self) -> Path:
        return self.root / "builds"

    @property
    def jobs_db(self) -> Path:
        return self.data_dir / "jobs.db"

    @property
    def preferences_path(self) -> Path:
        return self.data_dir / "preferences.yaml"

    @property
    def answers_path(self) -> Path:
        return self.data_dir / "answers.yaml"

    @property
    def browser_dir(self) -> Path:
        return self.data_dir / "browser"

    @property
    def applications_dir(self) -> Path:
        return self.builds_dir / "applications"

    def target_path(self, slug: str) -> Path:
        return self.targets_dir / f"{slug}.yaml"

    def ensure_workspace(self) -> None:
        for d in (self.data_dir, self.targets_dir, self.builds_dir):
            d.mkdir(parents=True, exist_ok=True)

    def require_profile(self) -> Path:
        if not self.profile_path.exists():
            raise ConfigError(
                f"No profile found at {self.profile_path}. Run `resumectl init` first."
            )
        return self.profile_path


def get_settings(root: Path | None = None, offline: bool = False) -> Settings:
    root = root or Path.cwd()
    load_env(root)
    return Settings(root=root, offline=offline)


def require_api_key(model: str) -> None:
    """Fail fast with a clear message if the configured model's API key is missing."""
    provider = model.split(":", 1)[0] if ":" in model else ""
    env = PROVIDER_KEYS.get(provider)
    if env and not os.environ.get(env):
        raise ConfigError(
            f"Model '{model}' needs ${env}. Set it in your shell or in ./.env "
            f"(see .env.example), or pick another model via RESUMECTL_MODEL. "
            f"Use --dry-run to try the pipeline without any API key."
        )


def typst_available() -> bool:
    return shutil.which("typst") is not None


def soffice_binary() -> str | None:
    for name in ("soffice", "libreoffice"):
        path = shutil.which(name)
        if path:
            return path
    mac = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
    return str(mac) if mac.exists() else None


_KEY_CHECKED: set[str] = set()


def verify_api_key(model: str) -> None:
    """Fail in a second, before any slow work, if the provider rejects the key. Anthropic only; network errors
    are ignored (the real call will report them). Explains the classic trap: an old key exported in the shell
    silently overrides the one in .env."""
    provider = model.split(":", 1)[0] if ":" in model else ""
    if provider != "anthropic" or provider in _KEY_CHECKED:
        return
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return
    try:
        import anthropic

        anthropic.Anthropic(api_key=key, max_retries=0, timeout=10).models.list(limit=1)
        _KEY_CHECKED.add(provider)
    except Exception as e:  # noqa: BLE001
        if type(e).__name__ != "AuthenticationError":
            return
        hint = ""
        try:
            from dotenv import dotenv_values

            file_key = dotenv_values(Path.cwd() / ".env").get("ANTHROPIC_API_KEY")
            if file_key and file_key != key:
                hint = (" Your shell exports a different ANTHROPIC_API_KEY, and the shell's copy overrides .env."
                        " Run `unset ANTHROPIC_API_KEY` (and remove it from ~/.zshrc), or update it.")
        except Exception:  # noqa: BLE001
            pass
        raise ConfigError("Anthropic rejected the API key (401)." + (hint or " Check ANTHROPIC_API_KEY in .env or your shell."))
