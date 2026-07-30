"""Define local paths and settings for the integration agent."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Settings:
    """Hold filesystem and OMP settings for one local installation."""

    project_dir: Path
    support_dir: Path
    vault_dir: Path
    bridge_url: str = "http://127.0.0.1:23119/zotero-integration/v1"
    omp_bin: str = "/Users/KalenJosifovski/.local/bin/omp"
    model: str = "opencode-go/deepseek-v4-flash"

    @property
    def vocabulary_path(self) -> Path:
        """Return path to canonical tag vocabulary."""
        return self.project_dir / "config" / "tag-vocabulary.json"

    @property
    def literature_dir(self) -> Path:
        """Return path to canonical Obsidian literature notes."""
        return self.vault_dir / "01_Literature"

    @property
    def token_path(self) -> Path:
        """Return path to loopback bridge token."""
        return self.support_dir / "bridge-token"

    @property
    def state_path(self) -> Path:
        """Return path to durable, small processing state database."""
        return self.support_dir / "state.sqlite"

    @property
    def log_path(self) -> Path:
        """Return path to rotating worker log."""
        return self.support_dir / "agent.log"


def default_settings() -> Settings:
    """Build settings for Kalen's local Zotero and Obsidian installation.

    :returns: default local settings
    """
    project_dir = Path(__file__).parents[2]
    return Settings(
        project_dir=project_dir,
        support_dir=Path.home()
        / "Library"
        / "Application Support"
        / "zotero-integration-agent",
        vault_dir=Path.home() / "LLM_wiki" / "wiki",
    )
