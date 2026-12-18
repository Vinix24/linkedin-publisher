"""The .gitignore that `init` writes keeps every secret and every downloaded file out of git, in both modes.

The paths below come from the configuration the tool loads, not from the .gitignore builder, so a default that
moves or a new file the tool writes is caught here. Git itself decides, with no global or system ignore rules."""
import os
import subprocess
from pathlib import Path

import pytest

from linkedin_publisher import cli, dma
from linkedin_publisher.config import SCHEDULE_LOG, TOKEN_WARNED_FILE, load_config

MODES = {"local": [], "github": ["--github", "--timezone", "Europe/Amsterdam"]}


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "HOME": str(root), "XDG_CONFIG_HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=False)


def initialised(tmp_path: Path, mode: str):
    root = tmp_path / mode
    assert cli.main(["init", str(root), *MODES[mode]]) == 0
    with (root / "publisher.toml").open("a", encoding="utf-8") as fh:
        fh.write("\n[community]\n\n[portability]\n")      # both optional apps, with their default token files
    assert git(root, "init", "-q").returncode == 0
    return root, load_config(str(root / "publisher.toml"))


def ignored(root: Path, path: Path) -> bool:
    return git(root, "check-ignore", "-q", str(path.relative_to(root))).returncode == 0


def secret_and_local_files(root: Path, cfg) -> list[Path]:
    return [cfg.env_file, cfg.tokens_file, cfg.community_tokens_file, cfg.portability_tokens_file,
            cfg.lock_file, cfg.log_file, cfg.heartbeat_file, cfg.heartbeat_file.with_name(TOKEN_WARNED_FILE),
            root / SCHEDULE_LOG, cfg.quota_file, cfg.quota_file.with_suffix(".lock"),
            cfg.quota_file.with_name(f"{cfg.quota_file.name}.4242.tmp"),
            root / dma.DEFAULT_OUT / "20260101T000000Z" / "INBOX.jsonl",
            root / dma.DEFAULT_OUT / "20260101T000000Z.partial" / "manifest.json"]


@pytest.mark.parametrize("mode", MODES)
def test_init_ignores_every_secret_and_every_download(tmp_path, capsys, mode):
    root, cfg = initialised(tmp_path, mode)
    missed = [str(path.relative_to(root)) for path in secret_and_local_files(root, cfg) if not ignored(root, path)]
    assert not missed, f"not ignored in {mode} mode: {missed}"


@pytest.mark.parametrize("mode", MODES)
def test_init_never_ignores_the_posts(tmp_path, capsys, mode):
    root, cfg = initialised(tmp_path, mode)
    for path in (cfg.queue_dir / "2026-01-05-example.md", cfg.published_dir / "2026-01-05-example.md",
                 root / "publisher.toml"):
        assert not ignored(root, path), path


def test_receipts_are_ignored_locally_and_committed_in_github_mode(tmp_path, capsys):
    local_root, local = initialised(tmp_path, "local")
    github_root, github = initialised(tmp_path, "github")
    assert ignored(local_root, local.receipts_dir / "2026-12.ndjson")
    assert not ignored(github_root, github.receipts_dir / "2026-12.ndjson")
    assert not ignored(github_root, github.receipts_dir / "claims" / "abc.claim")


def test_the_repository_ignores_what_init_ignores():
    """A clone used as a working folder must not commit a token or a download either."""
    from linkedin_publisher import templates
    own = set((Path(__file__).parents[1] / ".gitignore").read_text(encoding="utf-8").splitlines())
    wanted = {line for line in templates.gitignore().splitlines() if line and not line.startswith("#")}
    assert wanted <= own, sorted(wanted - own)
