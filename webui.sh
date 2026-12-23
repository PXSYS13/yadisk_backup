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

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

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
    INSTALLER_NO_MODIFY_PATH=1 sh "$installer" || { echo "[!] The uv installer failed."; exit 1; }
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
