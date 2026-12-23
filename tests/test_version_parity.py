"""Номер версии один и тот же в utils.APP_VERSION, pyproject.toml и uv.lock, а релиз выходит только проверенным."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import utils

ROOT = Path(__file__).resolve().parent.parent


def _pyproject_version() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    try:
        import tomllib
    except ModuleNotFoundError:
        # Python 3.10 не имеет встроенного tomllib — читаем секцию [project] напрямую
        m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        assert m, "В pyproject.toml не найдено поле version"
        return m.group(1)
    return str(tomllib.loads(text)["project"]["version"])


def test_app_version_matches_pyproject():
    assert utils.APP_VERSION == _pyproject_version()


def test_app_version_matches_uv_lock():
    """После смены номера нужен uv lock: иначе обновление откажется ставить такой выпуск."""
    text = (ROOT / "uv.lock").read_text(encoding="utf-8")
    m = re.search(r'name = "yadisk-backup"\nversion = "([^"]+)"', text)
    assert m and m.group(1) == utils.APP_VERSION, "выполните uv lock"


def _workflow(name: str) -> str:
    return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")


def test_release_waits_for_the_checks_of_the_same_commit():
    """Программа у людей обновляется сама, поэтому релиз не должен выйти раньше, чем пройдут проверки."""
    release, ci = _workflow("release.yml"), _workflow("ci.yml")
    assert "\n  workflow_call:" in ci
    # С общей concurrency релиз ждал бы проверок, а проверки — конца релиза
    assert "\nconcurrency:" not in ci
    checks = release.split("\n  checks:\n")[1].split("\n  release:\n")
    assert "uses: ./.github/workflows/ci.yml" in checks[0]
    assert "needs: [version, checks]" in checks[1] and "gh release create" in checks[1]
    assert "gh release create" not in release.split("\n  checks:\n")[0]


@pytest.mark.parametrize("lock_version,ok", [("3.7.1", True), ("3.7.0", False)])
def test_release_refuses_a_stale_uv_lock(tmp_path, lock_version, ok):
    """Проверка версий из release.yml, выполненная по-настоящему."""
    pytest.importorskip("tomllib")
    block = _workflow("release.yml").split("shell: python3 {0}\n        run: |\n")[1]
    script = textwrap.dedent(block.split("\n      - name:")[0])
    (tmp_path / "step.py").write_text(script, encoding="utf-8")
    (tmp_path / "utils.py").write_text('APP_VERSION = "3.7.1"\n', encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "yadisk-backup"\nversion = "3.7.1"\n', encoding="utf-8")
    (tmp_path / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "aiofiles"\nversion = "3.7.1"\n\n'
        f'[[package]]\nname = "yadisk-backup"\nversion = "{lock_version}"\n', encoding="utf-8")
    out = tmp_path / "output.txt"
    r = subprocess.run([sys.executable, "step.py"], cwd=tmp_path, capture_output=True, text=True, encoding="utf-8",
                       env={**os.environ, "GITHUB_OUTPUT": str(out), "GITHUB_REF": "refs/heads/main",
                            "PYTHONIOENCODING": "utf-8"}, timeout=60)
    assert (r.returncode == 0) is ok, r.stderr
    if ok:
        assert out.read_text(encoding="utf-8") == "tag=v3.7.1\n"
    else:
        assert "uv.lock is stale" in r.stderr


def _bash() -> str | None:
    """Оболочка для шагов workflow; на Windows — из Git, а не WSL."""
    if not utils.IS_WINDOWS:
        return shutil.which("bash")
    path = Path(os.environ.get("ProgramFiles", ""), "Git", "bin", "bash.exe")
    return str(path) if path.is_file() else None


@pytest.mark.parametrize("written", [True, False])
def test_release_uses_the_post_written_in_advance(tmp_path, written):
    """Последний шаг release.yml, выполненный по-настоящему; gh и git подменены."""
    bash = _bash()
    if not bash:
        pytest.skip("нет bash")
    block = _workflow("release.yml").split("- name: Publish release if missing")[1].split("run: |\n")[1]
    (tmp_path / "step.sh").write_text(textwrap.dedent(block), encoding="utf-8", newline="\n")
    fake = tmp_path / "bin"
    fake.mkdir()
    for name, body in (("git", "exit 0"),
                       ("gh", '[ "$2" = view ] && exit 1\nprintf "%s\\n" "$@" > args.txt\n'
                              'while [ $# -gt 0 ]; do [ "$1" = --notes-file ] && cp "$2" sent.md; shift; done\nexit 0')):
        (fake / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8", newline="\n")
        (fake / name).chmod(0o755)
    if written:
        (tmp_path / "docs" / "releases").mkdir(parents=True)
        (tmp_path / "docs" / "releases" / "v9.9.9.md").write_text(
            "# v9.9.9 — «Новое» и `код`\n\nТекст $HOME выпуска\n", encoding="utf-8", newline="\n")
    r = subprocess.run([bash, "-c", 'PATH="$PWD/bin:$PATH" exec bash -e step.sh'], cwd=tmp_path, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=60,
                       env={**os.environ, "TAG": "v9.9.9", "RUNNER_TEMP": tmp_path.as_posix()})
    assert r.returncode == 0, r.stderr
    args = (tmp_path / "args.txt").read_text(encoding="utf-8").splitlines()
    assert args[:3] == ["release", "create", "v9.9.9"] and "--latest" in args
    title = args[args.index("--title") + 1]
    if written:
        assert title == "v9.9.9 — «Новое» и `код`" and "--generate-notes" not in args
        assert (tmp_path / "sent.md").read_text(encoding="utf-8").strip() == "Текст $HOME выпуска"
    else:
        assert title == "v9.9.9" and "--generate-notes" in args


def test_post_of_this_version_is_fit_to_publish():
    """Описание выпуска читают люди и сама программа («Что нового»): заголовок с номером, без имён файлов .md."""
    path = ROOT / "docs" / "releases" / f"v{utils.APP_VERSION}.md"
    if not path.exists():
        pytest.skip("для этой версии описание не написано: GitHub составит его сам")
    text = path.read_text(encoding="utf-8")
    assert text.startswith(f"# v{utils.APP_VERSION} — ")
    assert not re.search(r"[A-Z_]+\.md\b", text)
    for name in re.findall(r"/docs/images/([\w-]+\.\w+)", text):
        assert (ROOT / "docs" / "images" / name).is_file(), name
