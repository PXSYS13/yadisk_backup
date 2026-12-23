#!/usr/bin/env bash
# Yandex.Disk Backup — Linux/macOS launcher. uv manages Python and dependencies.

set -e

# Ярлык на рабочем столе Linux запускает этот файл с --keep-open: такое окно закрывается сразу
# после программы, и прочитать ошибку человек не успел бы. Автозагрузка — ещё и с --no-browser:
# вместе с компьютером программа открывается тихо, без страницы в браузере
KEEP_OPEN=""
for arg in "$@"; do
    case "$arg" in
        --keep-open) KEEP_OPEN=1 ;;
        --no-browser) export YADISK_NO_BROWSER=1 ;;
    esac
done
# shellcheck disable=SC2317,SC2329  # вызывает trap ниже
on_exit() {
    local code=$?
    if [ -n "${installer:-}" ]; then rm -f "$installer"; fi
    # 130 — человек сам остановил программу (Ctrl+C)
    if [ -n "$KEEP_OPEN" ] && [ "$code" -ne 0 ] && [ "$code" -ne 130 ]; then
        echo
        echo "[!] Программа остановилась с ошибкой (код $code) — что случилось, написано выше."
        echo "    Чтобы закрыть это окно, нажмите Enter."
        read -r _ || true
    fi
}
trap on_exit EXIT

cd "$(dirname "$0")"

export PYTHONIOENCODING=utf-8
export PYTHONUTF8=1

# Проверяем поддержку симлинков (на exFAT/FAT32 под Linux/macOS они не поддерживаются файловой системой)
CAN_SYMLINK=1
_test_link=".test_symlink_$$"
if ! ln -s . "$_test_link" 2>/dev/null; then
    CAN_SYMLINK=0
else
    rm -f "$_test_link" 2>/dev/null || true
fi

# Если предыдущая попытка оставила битый каталог .venv (без python), удаляем его,
# иначе uv sync падает с ошибкой «no Python executable was found»
if [ -d .venv ] && [ ! -f .venv/bin/python ] && [ ! -f .venv/Scripts/python.exe ]; then
    rm -rf .venv
fi

os_name="$(uname -s | tr '[:upper:]' '[:lower:]')"
arch_name="$(uname -m)"

# Портативный режим: маркер .portable — хранить uv-кэш, Python и виртуальные окружения в папке
# программы (отдельное venv для каждой ОС/архитектуры), чтобы диск можно было переносить между компьютерами.
if [ -f .portable ]; then
    export UV_CACHE_DIR="$(pwd)/.uv/cache"
    export UV_PYTHON_INSTALL_DIR="$(pwd)/.uv/python"
    export UV_PYTHON_PREFERENCE="only-managed"
    export UV_PROJECT_ENVIRONMENT="$(pwd)/.uv/venv-${os_name}-${arch_name}"

    # При переносе папки на другой компьютер или точку монтирования обновляем путь к Python
    # в pyvenv.cfg и symlink bin/python, чтобы uv не сносил и не пересоздавал venv заново
    venv_dir="$UV_PROJECT_ENVIRONMENT"
    venv_cfg="$venv_dir/pyvenv.cfg"
    if [ -f "$venv_cfg" ] && [ -d "$(pwd)/.uv/python" ]; then
        for cpydir in "$(pwd)"/.uv/python/cpython-*; do
            if [ -f "$cpydir/bin/python3" ]; then
                cur_py_bin="$cpydir/bin"
                if ! grep -q "^home = $cur_py_bin$" "$venv_cfg" 2>/dev/null; then
                    sed "s|^home = .*|home = $cur_py_bin|" "$venv_cfg" > "${venv_cfg}.tmp" && mv "${venv_cfg}.tmp" "$venv_cfg"
                    rm -f "$venv_dir/bin/python"
                    ln -s "$cur_py_bin/python3" "$venv_dir/bin/python" 2>/dev/null || true
                fi
                break
            fi
        done
    fi
fi

# На exFAT/FAT32 (флешки Ventoy, карты памяти, внешние диски) симлинки запрещены файловой системой.
# Сам проект, база, кэш и скачанные файлы работают на внешнем диске, а Python и venv выносятся на хост.
if [ "$CAN_SYMLINK" = "0" ]; then
    export UV_LINK_MODE="copy"
    unset UV_PYTHON_INSTALL_DIR
    rm -rf .uv/python/.temp 2>/dev/null || true
    proj_hash="$(printf '%s' "$PWD" | cksum | cut -d' ' -f1)"
    host_venv="${XDG_CACHE_HOME:-$HOME/.cache}/yadisk_backup/venvs/${proj_hash}-${os_name}-${arch_name}"
    mkdir -p "$(dirname "$host_venv")" 2>/dev/null || host_venv="/tmp/yadisk_backup-${USER:-user}/${proj_hash}-${os_name}-${arch_name}"
    if [ -d "$host_venv" ] && [ ! -f "$host_venv/bin/python" ] && [ ! -f "$host_venv/Scripts/python.exe" ]; then
        rm -rf "$host_venv"
    fi
    export UV_PROJECT_ENVIRONMENT="$host_venv"
fi

echo "============================================================"
echo "  Yandex.Disk Backup"
echo "============================================================"
echo

# Версия uv и SHA-256 его официального установщика (github.com/astral-sh/uv/releases):
# установщик запускается, только если скачанный файл совпал с этой суммой.
UV_VERSION="0.13.4"
UV_INSTALLER_SHA256="1f5390d273b0158bd5eaa3527ae049f3667baa881abb1e7c883dd637d84432f9"

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d' ' -f1
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | cut -d' ' -f1
    else
        echo "[!] Neither sha256sum nor shasum found. Install uv manually:" >&2
        echo "    https://docs.astral.sh/uv/getting-started/installation/" >&2
        return 1
    fi
}

export PATH="$(pwd)/.uv:$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

if ! command -v uv >/dev/null 2>&1; then
    echo "[setup] uv not found. Installing uv $UV_VERSION - runs ONLY ONCE..."
    echo
    url="https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-installer.sh"
    installer="$(mktemp "${TMPDIR:-/tmp}/uv-installer.XXXXXX")"
    if command -v curl >/dev/null 2>&1; then
        curl -LsSf "$url" -o "$installer" || { echo "[!] Could not download the uv installer."; exit 1; }
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$installer" "$url" || { echo "[!] Could not download the uv installer."; exit 1; }
    else
        echo "[!] Neither curl nor wget found. Install uv manually:"
        echo "    https://docs.astral.sh/uv/getting-started/installation/"
        exit 1
    fi
    if [ "$(sha256_of "$installer")" != "$UV_INSTALLER_SHA256" ]; then
        echo "[!] The downloaded uv installer does not match the expected checksum - not running it."
        echo "    Run this file again later, or install uv manually:"
        echo "    https://docs.astral.sh/uv/getting-started/installation/"
        exit 1
    fi
    if [ -f .portable ]; then
        INSTALLER_NO_MODIFY_PATH=1 UV_INSTALL_DIR="$(pwd)/.uv" sh "$installer" || { echo "[!] The uv installer failed."; exit 1; }
    else
        INSTALLER_NO_MODIFY_PATH=1 sh "$installer" || { echo "[!] The uv installer failed."; exit 1; }
    fi
    rm -f "$installer"
    if ! command -v uv >/dev/null 2>&1; then
        echo "[!] Could not install uv automatically. Install it manually:"
        echo "    https://docs.astral.sh/uv/getting-started/installation/"
        exit 1
    fi
    echo
    echo "[OK] uv installed."
    echo
fi

export YADISK_RESTART_CODE=75

# uv чинит не всякую повреждённую .venv. Если её Python не запускается, собираем .venv заново —
# один раз за запуск, поэтому по кругу программа не ходит. Ваших данных в .venv нет
venv_rebuilt=0
rebuild_broken_venv() {
    if [ "$venv_rebuilt" -eq 1 ] || [ ! -e .venv ]; then return 1; fi
    if .venv/bin/python -I -c 'import sys; sys.exit(sys.prefix == sys.base_prefix)' >/dev/null 2>&1; then
        return 1
    fi
    venv_rebuilt=1
    echo
    echo "[!] Папка .venv повреждена — собираю её заново. Ваши файлы и настройки не трогаю..."
    echo
    rm -rf .venv
}

echo "[*] Starting via uv (first run downloads Python and dependencies, 1-2 min)..."
echo

while :; do
    PY_VER="3.13"
    if [ -f .python-version ]; then
        ver_from_file="$(tr -d '[:space:]' < .python-version)"
        if [ -n "$ver_from_file" ]; then
            PY_VER="$ver_from_file"
        fi
    fi

    RUN_PY="$PY_VER"
    if ! uv sync --frozen --no-dev --extra people --python "$PY_VER"; then
        echo
        echo "[!] Пробую совместимый набор сортировки по людям (для macOS 11-13 / старых систем)..."
        echo
        if uv sync --frozen --no-dev --extra people-legacy --python 3.12; then
            RUN_PY="3.12"
        else
            echo
            echo "[!] Модуль сортировки по людям недоступен на этой системе — запускаю бэкап без него..."
            echo
            code=0
            uv sync --frozen --no-dev --python "$PY_VER" || code=$?
            if [ "$code" -ne 0 ]; then
                if rebuild_broken_venv; then continue; fi
                exit "$code"
            fi
        fi
    fi

    code=0
    uv run --no-sync --no-dev --python "$RUN_PY" webui.py || code=$?
    if [ "$code" -eq 75 ]; then
        echo
        echo "[*] Обновление установлено, перезапускаю программу..."
        echo
        continue
    fi
    if [ "$code" -ne 0 ] && rebuild_broken_venv; then continue; fi
    exit "$code"
done
