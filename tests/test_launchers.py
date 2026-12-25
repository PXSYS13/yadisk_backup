"""Лаунчеры: то, что пользователь запускает двойным кликом, должно запускаться.

Ломалось на практике: .bat с LF в ZIP с GitHub, webui.sh без бита исполнения.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from utils import IS_WINDOWS

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("name", ["START.bat", "webui.bat", "tools/stats.bat", "tools/watch.bat"])
def test_bat_files_are_crlf(name):
    data = (ROOT / name).read_bytes()
    assert data.count(b"\n") == data.count(b"\r\n"), f"{name}: cmd.exe нужен CRLF"


def test_start_bat_delegates_cleanly_to_webui_bat():
    text = (ROOT / "START.bat").read_text(encoding="ascii")
    assert '\n"%~dp0webui.bat"\n' in text
    assert "powershell" not in text.lower() and "curl" not in text.lower()


def test_launchers_portable_mode_keeps_runtime_in_app_folder():
    """Маркер .portable переключает uv-кэш, Python и venv в папку программы (портативный режим).

    Лаунчеры читают его до uv sync, поэтому в портативном режиме ничего не оседает
    в профиле пользователя, у каждой ОС своё окружение в .uv/venv-*, и папку можно
    переносить между компьютерами с разными ОС (Windows / macOS / Linux).
    """
    bat = (ROOT / "webui.bat").read_text(encoding="ascii")
    sh = (ROOT / "webui.sh").read_text(encoding="utf-8")
    assert 'if exist ".portable" (' in bat
    assert r'set "UV_CACHE_DIR=%~dp0.uv\cache"' in bat
    assert r'set "UV_PYTHON_INSTALL_DIR=%~dp0.uv\python"' in bat
    assert r'set "UV_PYTHON_PREFERENCE=only-managed"' in bat
    assert r'set "UV_PROJECT_ENVIRONMENT=%~dp0.uv\venv-windows"' in bat
    assert '[ -f .portable ]' in sh
    assert 'export UV_CACHE_DIR="$(pwd)/.uv/cache"' in sh
    assert 'export UV_PYTHON_INSTALL_DIR="$(pwd)/.uv/python"' in sh
    assert 'export UV_PYTHON_PREFERENCE="only-managed"' in sh
    assert 'export UV_PROJECT_ENVIRONMENT="$(pwd)/.uv/venv-${os_name}-${arch_name}"' in sh
    assert "pyvenv.cfg" in bat
    assert "pyvenv.cfg" in sh
    assert "bin/python" in sh
    # Вспомогательные лаунчеры (stats/watch) находят тот же uv-кэш, Python и venv
    for name in ("tools/stats.bat", "tools/watch.bat"):
        helper = (ROOT / name).read_text(encoding="ascii")
        assert r'set "UV_CACHE_DIR=%~dp0..\.uv\cache"' in helper
        assert r'set "UV_PYTHON_INSTALL_DIR=%~dp0..\.uv\python"' in helper
        assert r'set "UV_PYTHON_PREFERENCE=only-managed"' in helper
        assert r'set "UV_PROJECT_ENVIRONMENT=%~dp0..\.uv\venv-windows"' in helper


@pytest.mark.parametrize("name", ["webui.sh", "webui.command"])
def test_unix_launchers_are_lf_with_shebang(name):
    data = (ROOT / name).read_bytes()
    assert data.startswith(b"#!"), f"{name}: нет shebang"
    assert b"\r" not in data, f"{name}: CRLF сломает bash"


def test_mac_launcher_delegates_to_webui_sh():
    text = (ROOT / "webui.command").read_text(encoding="utf-8")
    assert 'cd "$(dirname "$0")"' in text and "webui.sh" in text


def test_launchers_pin_and_verify_the_uv_installer():
    """uv закреплённой версии и только после сверки SHA-256, а не «irm | iex».

    Версия та же, что в CI: пользователи получают uv, на котором проходят тесты.
    """
    bat = (ROOT / "webui.bat").read_text(encoding="ascii")
    sh = (ROOT / "webui.sh").read_text(encoding="utf-8")
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    version = re.search(r'set "UV_VERSION=(\d+\.\d+\.\d+)"', bat).group(1)
    assert f'UV_VERSION="{version}"' in sh
    assert f'version: "{version}"' in ci
    for arch in ("X64", "ARM64", "X86"):
        assert re.search(rf'set "UV_ZIP_SHA256_{arch}=[0-9a-f]{{64}}"', bat), arch
    assert re.search(r'UV_INSTALLER_SHA256="[0-9a-f]{64}"', sh)
    for text in (bat, sh):
        assert "| iex" not in text and "| sh" not in text and "astral.sh/uv/install" not in text


def test_windows_launcher_runs_nothing_it_downloads_as_a_script():
    """Kaspersky принял webui.bat 2.8.2 за загрузчик (UDS:Trojan.BAT.Alien.gen): тот скачивал .ps1
    в %TEMP% и запускал его с -ExecutionPolicy Bypass. Теперь из сети приходит только официальный
    zip-архив uv: его сумма сверяется, uv.exe распаковывается в .uv, PATH и реестр не трогаются."""
    bat = (ROOT / "webui.bat").read_text(encoding="ascii")
    for pattern in ("ExecutionPolicy", "-File ", ".ps1", "Invoke-WebRequest", "DownloadFile", "iex",
                    "Invoke-Expression", "WindowStyle", "EncodedCommand", "%TEMP%", "certutil", "bitsadmin",
                    "setx", "reg add"):
        assert pattern.lower() not in bat.lower(), pattern
    assert "-pc-windows-msvc.zip" in bat and "Get-FileHash" in bat
    # Архив и uv.exe — по относительным путям: curl и tar не получают кириллицу из пути к папке
    assert 'cd /d "%~dp0"' in bat and 'tar -xf "%UV_ZIP%" -C .uv uv.exe' in bat


@pytest.mark.parametrize("name", ["tools/stats.bat", "tools/watch.bat"])
def test_helper_bats_find_the_uv_that_webui_bat_downloaded(name):
    """Без uv в PATH webui.bat кладёт uv.exe в .uv — tools/stats.bat и tools/watch.bat ищут его там же,
    а не просят «запустить webui.bat» по кругу. Инструменты для тестов людям не ставятся."""
    text = (ROOT / name).read_text(encoding="ascii")
    assert 'cd /d "%~dp0.."' in text
    assert r'set "UV=.uv\uv.exe"' in text and r'set "UV=%USERPROFILE%\.local\bin\uv.exe"' in text
    assert '"%UV%" run --no-dev ' in text


def test_launchers_never_install_test_tools_for_people():
    """uv run ставит группу dev: pytest, ruff.exe, httpx2.exe — лишние exe у людей и лишние
    поводы для антивируса. Лаунчеры синхронизируют --no-dev (с 3-ступенчатым откатом:
    people -> people-legacy -> базовое ядро) и запускают программу с --no-sync --no-dev."""
    bat = (ROOT / "webui.bat").read_text(encoding="ascii")
    sh = (ROOT / "webui.sh").read_text(encoding="utf-8")
    assert '"%UV%" sync --frozen --no-dev --extra people --python "%PY_VER%"' in bat
    assert '"%UV%" sync --frozen --no-dev --extra people-legacy --python 3.12' in bat
    assert '"%UV%" sync --frozen --no-dev --python "%PY_VER%"' in bat
    assert '"%UV%" run --no-sync --no-dev --python "%RUN_PY%" webui.py' in bat
    assert 'uv sync --frozen --no-dev --extra people --python "$PY_VER"' in sh
    assert "uv sync --frozen --no-dev --extra people-legacy --python 3.12" in sh
    assert 'uv sync --frozen --no-dev --python "$PY_VER"' in sh
    assert 'uv run --no-sync --no-dev --python "$RUN_PY" webui.py' in sh
    # С --locked забытый при выпуске uv lock не дал бы программе запуститься ни у кого.
    # Свежесть uv.lock проверяют CI и release.yml — до того, как версия попадёт к людям
    assert "--locked" not in bat and "--locked" not in sh


def test_launchers_loop_on_selfupdate_restart_code():
    """Автообновление выходит с кодом 75 — лаунчеры переподнимают сервер и пересинхронизируют
    зависимости, а в .bat запуск и проверка errorlevel лежат в одном составном блоке."""
    bat = (ROOT / "webui.bat").read_text(encoding="ascii")
    sh = (ROOT / "webui.sh").read_text(encoding="utf-8")
    assert 'set "YADISK_RESTART_CODE=75"' in bat
    assert ":yadisk_run" in bat and ":yadisk_stopped" in bat
    assert "if errorlevel 75 if not errorlevel 76" in bat
    assert "export YADISK_RESTART_CODE=75" in sh
    assert "while :; do" in sh and '"$code" -eq 75' in sh
    assert "exec uv run" not in sh


# ── Лаунчер этой системы запускается по-настоящему, с подставным uv ──

LAUNCHER = "webui.bat" if IS_WINDOWS else "webui.sh"
VENV_PYTHON = Path(".venv", "Scripts", "python.exe") if IS_WINDOWS else Path(".venv", "bin", "python")
# «uv sync …» и «uv run …» выполняют эти строки из папки программы; дальше дописывается сам случай
FAKE_UV = """
import pathlib, shutil, sys
what = pathlib.Path(sys.argv[0]).name
with open("calls.txt", "a", encoding="utf-8") as f:
    f.write(" ".join([what, *sys.argv[1:]]) + "\\n")
runs = open("calls.txt", encoding="utf-8").read().count("run ")
venv = pathlib.Path(".venv")
"""
SYNC_OK = "venv.mkdir(exist_ok=True)"
# Как настоящий uv: .venv, в которой пропал Python, он сам не чинит
SYNC_NEEDS_WHOLE_VENV = """
if venv.exists() and not (venv / "whole").exists():
    sys.exit(2)
venv.mkdir(exist_ok=True)
(venv / "whole").touch()
"""
RUN_OK = "print('WEBUI RUNS', flush=True)"


def _program(folder: Path, sync: str = SYNC_OK, run: str = RUN_OK) -> tuple[Path, dict]:
    """Папка программы с настоящим лаунчером и подставным uv → (папка, переменные окружения)."""
    folder.mkdir(parents=True)
    for name in ("START.bat", "webui.bat", "webui.sh"):
        shutil.copyfile(ROOT / name, folder / name)
    (folder / "webui.py").write_text("", encoding="utf-8")
    (folder / "sync").write_text(FAKE_UV + sync, encoding="utf-8")
    (folder / "run").write_text(FAKE_UV + run, encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("UV", "PYTHON", "VIRTUAL_ENV", "YADISK"))}
    home = folder.parent / "home"
    env["HOME"] = env["USERPROFILE"] = str(home)
    if IS_WINDOWS:
        # python.exe под именем uv.exe: «uv.exe sync …» — это «python sync …»
        base = Path(sys.base_prefix)
        (folder / ".uv").mkdir()
        shutil.copyfile(base / "python.exe", folder / ".uv" / "uv.exe")
        system = Path(os.environ["SystemRoot"], "System32")
        env["PATH"] = os.pathsep.join(map(str, (base, system, system.parent)))
        env["PYTHONHOME"] = str(base)
    else:
        uv = home / ".local" / "bin" / "uv"
        uv.parent.mkdir(parents=True)
        uv.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        uv.chmod(0o755)
    return folder, env


def _launch(folder: Path | str, env: dict, launcher: str = LAUNCHER, *args: str, enter: str = "") -> tuple[int, str]:
    """Запустить лаунчер, как двойным кликом → (код выхода, что он напечатал)."""
    path = os.path.join(str(folder), launcher)
    cmd = f'cmd.exe /d /c ""{path}" {" ".join(args)}"' if IS_WINDOWS else ["bash", path, *args]
    r = subprocess.run(cmd, cwd=str(Path(folder).anchor if IS_WINDOWS else "/"), env=env, input=enter.encode(),
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=100)
    return r.returncode, r.stdout.decode("utf-8", "replace")


def _calls(folder: Path) -> list[str]:
    return [line.split()[0] for line in (folder / "calls.txt").read_text(encoding="utf-8").splitlines()]


def test_launcher_restarts_the_program_after_an_update(tmp_path):
    folder, env = _program(tmp_path / "Мой бэкап", run="sys.exit(75 if runs == 1 else 0)")
    _launch(folder, env)
    assert _calls(folder) == ["sync", "run", "sync", "run"]


@pytest.mark.parametrize("args,quiet", [((), None), (("--no-browser",), "1")])
def test_launcher_can_start_without_opening_the_browser(tmp_path, args, quiet):
    """Так программу открывает «Запускать вместе с компьютером»."""
    folder, env = _program(tmp_path / "app",
                           run="import os; print('NO BROWSER:', os.environ.get('YADISK_NO_BROWSER'), flush=True)")
    _code, out = _launch(folder, env, LAUNCHER, *args)
    assert f"NO BROWSER: {quiet}" in out, out


def test_launcher_rebuilds_a_damaged_venv(tmp_path):
    """Антивирус убрал python.exe из .venv, пропал свет во время установки — uv такую папку не чинит,
    и программа не запускалась, пока человек не догадается удалить .venv сам."""
    folder, env = _program(tmp_path / "app", sync=SYNC_NEEDS_WHOLE_VENV)
    (folder / VENV_PYTHON).parent.mkdir(parents=True)
    if IS_WINDOWS:  # пустой python.exe остаётся, если свет пропал во время установки
        (folder / VENV_PYTHON).touch()
    (folder / ".env").write_text("YA_DISK_TOKEN=t", encoding="utf-8")
    _code, out = _launch(folder, env)
    assert "WEBUI RUNS" in out, out
    assert (folder / ".venv" / "whole").is_file()
    assert (folder / ".env").read_text(encoding="utf-8") == "YA_DISK_TOKEN=t"


def test_launcher_rebuilds_the_venv_only_once(tmp_path):
    """Не помогло (нет интернета, нет места) — останавливаемся с ошибкой, а не ходим по кругу."""
    folder, env = _program(tmp_path / "app", sync="venv.mkdir(exist_ok=True); sys.exit(2)")
    (folder / ".venv").mkdir()
    _launch(folder, env)
    assert _calls(folder) == ["sync"] * 6  # три набора зависимостей, и ещё раз три после пересборки


def test_launcher_keeps_a_working_venv_when_the_program_fails(tmp_path):
    """Программа остановилась с ошибкой, но Python в .venv запускается — .venv ни при чём."""
    folder, env = _program(tmp_path / "app", run="sys.exit(1)")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(folder / ".venv")], check=True, timeout=60)
    assert (folder / VENV_PYTHON).exists()
    (folder / ".venv" / "mine").touch()
    _launch(folder, env)
    assert (folder / ".venv" / "mine").exists()
    assert _calls(folder) == ["sync", "run"]


def test_windows_launcher_never_starts_an_empty_python():
    """Из-за пустого exe Windows закрывает весь экран окном «Невозможно запустить это приложение
    на вашем ПК» — поэтому размер python.exe проверяется до его запуска."""
    bat = (ROOT / "webui.bat").read_text(encoding="ascii")
    size_check = r'for %%F in (".venv\Scripts\python.exe") do if "%%~zF"=="0" goto :venv_rebuild'
    assert 0 < bat.find(size_check) < bat.find(r'".venv\Scripts\python.exe" -I -c')


@pytest.mark.skipif(not IS_WINDOWS, reason="cmd.exe есть только в Windows")
def test_start_bat_survives_being_replaced_by_an_update(tmp_path):
    """Обновление меняет START.bat, пока программа работает. С «call» cmd возвращался в него
    и продолжал с прежнего места — то есть выполнял случайные строки уже нового файла."""
    folder, env = _program(tmp_path / "app", run="""
new = open("START.bat", "rb").read() + b"\\r\\necho x> leaked.txt" * 9 + b"\\r\\n"
open("START.bat", "wb").write(new)
""")
    _launch(folder, env, "START.bat")
    assert _calls(folder) == ["sync", "run"]
    assert not (folder / "leaked.txt").exists()


@pytest.mark.skipif(not IS_WINDOWS, reason="cmd.exe есть только в Windows")
def test_windows_launcher_works_from_a_network_folder(tmp_path):
    r"""Программа лежит на NAS и открыта как \\NAS\папка: cmd в такой папке работать не умеет,
    оставался в C:\Windows, и uv не находил там ни программы, ни зависимостей."""
    folder, env = _program(tmp_path / "app")
    share = Path(rf"\\localhost\{folder.drive[0]}$", *folder.parts[1:])
    try:
        if not (share / "webui.bat").is_file():
            pytest.skip("на этом компьютере нет доступа к своим дискам по сети")
    except OSError:
        pytest.skip("на этом компьютере нет доступа к своим дискам по сети")
    _code, out = _launch(share, env)
    assert "WEBUI RUNS" in out, out


@pytest.mark.skipif(not IS_WINDOWS, reason="cmd.exe есть только в Windows")
def test_windows_launcher_touches_nothing_outside_its_folder(tmp_path):
    """webui.bat запустили прямо из окна ZIP-архива: рядом нет ни программы, ни её .venv."""
    folder, env = _program(tmp_path / "app", sync=SYNC_NEEDS_WHOLE_VENV)
    (folder / "webui.py").unlink()
    (folder / ".venv").mkdir()
    code, out = _launch(folder, env)
    assert code == 1 and "Unpack the whole archive" in out
    assert (folder / ".venv").exists() and not (folder / "calls.txt").exists()


@pytest.mark.skipif(IS_WINDOWS, reason="webui.sh — для Linux и macOS")
def test_linux_shortcut_window_waits_so_the_error_can_be_read(tmp_path):
    """Ярлык Linux открывает терминал, который закрывается вместе с программой: ошибку было не прочитать."""
    folder, env = _program(tmp_path / "app", run="sys.exit(1)")
    for args in (["--keep-open"], ["--no-browser", "--keep-open"]):
        code, out = _launch(folder, env, "webui.sh", *args, enter="\n")
        assert code == 1 and "нажмите Enter" in out, args
    code, out = _launch(folder, env, "webui.sh")
    assert code == 1 and "нажмите Enter" not in out


@pytest.mark.skipif(IS_WINDOWS, reason="webui.sh — для Linux и macOS")
def test_linux_shortcut_window_closes_after_a_normal_exit(tmp_path):
    folder, env = _program(tmp_path / "app")
    code, out = _launch(folder, env, "webui.sh", "--keep-open")
    assert code == 0 and "нажмите Enter" not in out


@pytest.mark.skipif(not shutil.which("git"), reason="нужен git")
@pytest.mark.parametrize("name", ["webui.sh", "webui.command"])
def test_unix_launchers_are_executable_in_git(name):
    """Бит исполнения попадает в ZIP с GitHub — без него двойной клик на macOS не сработает."""
    out = subprocess.run(["git", "ls-files", "-s", name], cwd=ROOT,
                         capture_output=True, text=True, encoding="utf-8").stdout
    if not out:
        pytest.skip("файл ещё не в индексе git")
    assert out.split()[0] == "100755", out


def _parse_minor(ver: str) -> tuple[int, int]:
    major, minor = ver.strip().split(".")[:2]
    return int(major), int(minor)


def test_python_version_pinned_and_bounded():
    """Без верхней границы requires-python и .python-version uv скачивает свежий CPython (напр. 3.15),
    для которого у onnxruntime ещё нет wheel — программа перестаёт запускаться у пользователей."""
    py_ver_file = ROOT / ".python-version"
    assert py_ver_file.is_file(), "Нет .python-version: uv сам выберет новейший Python без wheel'ов"
    pinned = py_ver_file.read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"3\.\d+", pinned), f"Ожидается 3.X в .python-version, получено {pinned!r}"

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'(?m)^requires-python\s*=\s*"([^"]+)"', pyproject)
    assert m, "В pyproject.toml не найден requires-python"
    spec = m.group(1)

    low_m = re.search(r">=\s*(3\.\d+)", spec)
    high_m = re.search(r"<\s*(3\.\d+)", spec)
    assert low_m and high_m, f"requires-python должен иметь и нижнюю, и верхнюю границу: {spec!r}"
    assert _parse_minor(low_m.group(1)) <= _parse_minor(pinned) < _parse_minor(high_m.group(1)), (
        f".python-version ({pinned}) вне диапазона requires-python ({spec})"
    )

    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert f'"{pinned}"' in ci, f"Закреплённый Python {pinned} должен проверяться в CI"


def test_uv_lock_has_wheels_for_pinned_python_on_all_desktop_platforms():
    """Базовое ядро не тянет тяжёлые ML/видео-пакеты (чтобы бэкап запускался даже на старой
    macOS и 32-битной Windows), а в extra people для закреплённого Python каждый нативный пакет
    имеет готовый wheel на Windows (x64/arm64), macOS (Apple Silicon и Intel) и Linux (x64/arm64)."""
    try:
        import tomllib
    except ModuleNotFoundError:
        pytest.skip("tomllib доступен с Python 3.11+")

    py_ver_file = ROOT / ".python-version"
    assert py_ver_file.is_file(), "Нет .python-version"
    pinned = py_ver_file.read_text(encoding="utf-8").strip()
    py_num = int(pinned.replace(".", ""))
    cp_tag = f"cp{py_num}"

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    root_pkg = next(p for p in lock["package"] if p["name"] == "yadisk-backup")

    core_names = {d["name"] for d in root_pkg.get("dependencies", [])}
    for heavy in ("onnxruntime", "av", "scipy", "numpy", "pillow-heif"):
        assert heavy not in core_names, f"{heavy} должен быть в optional-dependencies.people, не в ядре"

    people_deps = root_pkg.get("optional-dependencies", {}).get("people", [])
    assert people_deps, "В uv.lock должен присутствовать extra people"

    by_name_ver = {(p["name"], p.get("version")): p for p in lock["package"]}
    # Собираем нативные зависимости из extra people, действующие для закреплённого Python
    native_deps: dict[str, list[tuple[str, dict]]] = {}
    for dep in people_deps:
        name = dep["name"]
        ver = dep.get("version")
        marker = dep.get("marker", "")
        if f"python_full_version < '{pinned}'" in marker:
            continue
        if "python_full_version ==" in marker and f"'{pinned}.*'" not in marker:
            continue
        pkg = by_name_ver.get((name, ver))
        if not pkg:
            continue
        wheels = pkg.get("wheels", [])
        if not wheels or any(w["url"].endswith("-none-any.whl") for w in wheels):
            continue
        native_deps.setdefault(name, []).append((marker, pkg))

    assert "onnxruntime" in native_deps, "onnxruntime должен присутствовать в extra people uv.lock"

    platforms = {
        "win_amd64": lambda p: "win_amd64" in p,
        "win_arm64": lambda p: "win_arm64" in p,
        "macos_arm64": lambda p: "macosx" in p and ("arm64" in p or "universal2" in p),
        "macos_x86_64": lambda p: "macosx" in p and ("x86_64" in p or "universal2" in p),
        "linux_x86_64": lambda p: "manylinux" in p and "x86_64" in p,
        "linux_aarch64": lambda p: "manylinux" in p and "aarch64" in p,
    }

    def wheel_matches(pkg: dict, plat_pred) -> bool:
        for w in pkg.get("wheels", []):
            fn = w["url"].rsplit("/", 1)[-1][:-4]
            py_tag, abi_tag, plat_tag = fn.split("-")[-3:]
            if not plat_pred(plat_tag):
                continue
            if py_tag == cp_tag:
                return True
            if abi_tag == "abi3" and py_tag.startswith("cp") and py_num >= int(py_tag[2:]):
                return True
        return False

    missing = []
    for name, entries in sorted(native_deps.items()):
        for plat_name, pred in platforms.items():
            if not any(wheel_matches(pkg, pred) for _, pkg in entries):
                missing.append(f"{name} ({plat_name}, {cp_tag})")
    assert not missing, f"В uv.lock нет готовых wheel'ов для {pinned}: {', '.join(missing)}"

    # Extra people-legacy: проверяем наличие macOS 11+ wheel (Intel и Apple Silicon) для cp312
    legacy_deps = root_pkg.get("optional-dependencies", {}).get("people-legacy", [])
    assert legacy_deps, "В uv.lock должен присутствовать extra people-legacy для старых macOS 11-13"
    legacy_ort = [
        by_name_ver[(d["name"], d.get("version"))]
        for d in legacy_deps
        if d["name"] == "onnxruntime" and (d["name"], d.get("version")) in by_name_ver
    ]
    assert legacy_ort, "onnxruntime должен быть в extra people-legacy"
    ort_mac11 = [
        w["url"]
        for pkg in legacy_ort
        for w in pkg.get("wheels", [])
        if "cp312" in w["url"] and "macosx_11_0_universal2" in w["url"]
    ]
    assert ort_mac11, "people-legacy должен содержать macosx_11_0_universal2 wheel для cp312"

    legacy_av = [
        by_name_ver[(d["name"], d.get("version"))]
        for d in legacy_deps
        if d["name"] == "av" and (d["name"], d.get("version")) in by_name_ver
    ]
    assert legacy_av, "av должен быть в extra people-legacy"
    for arch in ("macosx_11_0_x86_64", "macosx_11_0_arm64"):
        assert any(
            arch in w["url"] and ("cp312" in w["url"] or "abi3" in w["url"])
            for pkg in legacy_av
            for w in pkg.get("wheels", [])
        ), f"people-legacy av должен содержать {arch} wheel для Python 3.12"


def test_launchers_handle_nosymlink_filesystems():
    """На файловых системах без симлинков (exFAT/FAT32 на USB/Ventoy) venv выносится на хост."""
    sh = (ROOT / "webui.sh").read_text(encoding="utf-8")
    bat = (ROOT / "webui.bat").read_text(encoding="ascii")
    assert "CAN_SYMLINK" in sh
    assert 'UV_LINK_MODE="copy"' in sh
    assert "yadisk_backup/venvs" in sh
    assert "rm -rf .venv" in sh
    assert 'if exist ".venv" if not exist ".venv\\Scripts\\python.exe"' in bat
