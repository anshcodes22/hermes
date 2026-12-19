"""scripts/ci/release_files.py: only installers, the cask, the SBOM and
SHA256SUMS reach a release, and release.yml checks dist/ before uploading it."""

from __future__ import annotations

import hashlib
import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("release_files", ROOT / "scripts" / "ci" / "release_files.py")
release_files = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_files)


def make(dist: Path, names: list[str], sums: dict[str, str] | None = None) -> Path:
    dist.mkdir()
    for name in names:
        (dist / name).write_bytes(name.encode())
    if sums is None:
        sums = {n: hashlib.sha256(n.encode()).hexdigest() for n in names}
    (dist / "SHA256SUMS").write_text("".join(f"{d}  {n}\n" for n, d in sums.items()))
    return dist


RELEASE = [
    "Hermes-macOS.dmg",
    "Hermes-linux-x86_64.AppImage",
    "Hermes-windows-x64.msi",
    "hermes-sbom.spdx.json",
]


def test_the_expected_release_passes(tmp_path, capsys):
    dist = make(tmp_path / "dist", RELEASE + ["hermes.rb"])
    assert release_files.problems(dist) == []
    assert release_files.main(["x", str(dist)]) == 0
    assert "release files: ok" in capsys.readouterr().out


def test_one_installer_is_enough(tmp_path):
    assert release_files.problems(make(tmp_path / "dist", ["Hermes-macOS.dmg"])) == []


@pytest.mark.parametrize("extra", ["hermes-logo-light.png", "hermes-hook-talk-small.gif", "build.log", "Hermes.dmg"])
def test_any_other_file_fails(tmp_path, extra):
    dist = make(tmp_path / "dist", RELEASE + [extra])
    assert f"not a release file: {extra}" in release_files.problems(dist)
    assert release_files.main(["x", str(dist)]) == 1


def test_a_subfolder_fails(tmp_path):
    dist = make(tmp_path / "dist", RELEASE)
    (dist / "assets").mkdir()
    assert "not a release file: assets" in release_files.problems(dist)


def test_no_installer_fails(tmp_path):
    assert "no installer in the release" in release_files.problems(make(tmp_path / "dist", ["hermes-sbom.spdx.json"]))


def test_sha256sums_must_match_the_files_exactly(tmp_path):
    good = {n: hashlib.sha256(n.encode()).hexdigest() for n in RELEASE}
    missing = dict(good)
    del missing["Hermes-windows-x64.msi"]
    assert "SHA256SUMS does not list Hermes-windows-x64.msi" in release_files.problems(
        make(tmp_path / "a", RELEASE, missing)
    )
    wrong = dict(good, **{"Hermes-macOS.dmg": "0" * 64})
    assert "SHA256SUMS has the wrong SHA-256 for Hermes-macOS.dmg" in release_files.problems(
        make(tmp_path / "b", RELEASE, wrong)
    )
    ghost = dict(good, **{"hermes.rb": "0" * 64})
    assert "SHA256SUMS lists hermes.rb, which is not in the release" in release_files.problems(
        make(tmp_path / "c", RELEASE, ghost)
    )
    dist = make(tmp_path / "d", RELEASE)
    (dist / "SHA256SUMS").unlink()
    assert "SHA256SUMS is missing" in release_files.problems(dist)


def test_binary_mode_lines_are_read(tmp_path):
    dist = make(tmp_path / "dist", RELEASE)
    text = (dist / "SHA256SUMS").read_text().replace("  ", " *")
    (dist / "SHA256SUMS").write_text(text)
    assert release_files.problems(dist) == []


def test_release_yml_releases_dist_only_after_the_check():
    wf = ROOT / ".github" / "workflows" / "release.yml"
    if not wf.is_file():
        pytest.skip("release.yml is not present in this repository")
    job = wf.read_text().split("\n  release:\n", 1)[1]
    assert not re.search(r"(?<![\w/.-])assets/", job.replace("assets/ folder", "")), (
        "the release job must not use assets/"
    )
    check = job.index("python3 scripts/ci/release_files.py dist")
    for use in ("subject-path: dist/*", 'gh release upload "$TAG" dist/*', 'gh release create "$TAG" dist/*'):
        assert check < job.index(use), use
    assert "path: dist" in job
