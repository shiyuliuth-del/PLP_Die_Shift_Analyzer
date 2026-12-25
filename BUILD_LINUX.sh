#!/usr/bin/env bash
set -euo pipefail

# Offline one-click Linux PyInstaller build script for DieShiftAnalyze and RealDataAnalyse.
# - Strictly offline: NEVER runs pip install or downloads packages from the network.
# - Outputs versioned Linux ELF executables matching Windows names (without .exe):
#     dist/Die_Shift_Analyze_<Vxx>
#     dist/RealDataAnalyse_<Vxx>
# - Cleans only older Linux ELF artifacts in dist/; preserves coexisting Windows *.exe files.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

BUILD_DSA=1
BUILD_RDA=1
for arg in "$@"; do
    case "$arg" in
        --all)
            BUILD_DSA=1
            BUILD_RDA=1
            ;;
        --dieshift-only)
            BUILD_DSA=1
            BUILD_RDA=0
            ;;
        --realdata-only)
            BUILD_DSA=0
            BUILD_RDA=1
            ;;
        -h|--help)
            echo "Usage: ./BUILD_LINUX.sh [--all | --dieshift-only | --realdata-only]"
            echo "Env:   DIE_SHIFT_PYTHON=/path/to/python3 (optional)"
            exit 0
            ;;
        *)
            echo "[ERR] Unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

select_python() {
    if [[ -n "${DIE_SHIFT_PYTHON:-}" ]]; then
        echo "$DIE_SHIFT_PYTHON"
        return 0
    fi
    if [[ -n "${VIRTUAL_ENV:-}" ]]; then
        if [[ -x "${VIRTUAL_ENV}/bin/python3" ]]; then
            echo "${VIRTUAL_ENV}/bin/python3"
            return 0
        fi
        if [[ -x "${VIRTUAL_ENV}/bin/python" ]]; then
            echo "${VIRTUAL_ENV}/bin/python"
            return 0
        fi
    fi
    for cand in \
        "$SCRIPT_DIR/.venv/bin/python3" \
        "$SCRIPT_DIR/.venv/bin/python" \
        "$SCRIPT_DIR/venv/bin/python3" \
        "$SCRIPT_DIR/venv/bin/python"; do
        if [[ -x "$cand" ]]; then
            echo "$cand"
            return 0
        fi
    done
    if command -v python3 >/dev/null 2>&1; then
        command -v python3
        return 0
    fi
    if command -v python >/dev/null 2>&1; then
        command -v python
        return 0
    fi
    return 1
}

DSA_PYTHON="$(select_python || true)"
if [[ -z "$DSA_PYTHON" ]] || ! "$DSA_PYTHON" -c "import sys" >/dev/null 2>&1; then
    echo "[ERR] No usable Python interpreter found. Set DIE_SHIFT_PYTHON=/path/to/python3 and retry." >&2
    exit 1
fi
echo "[INFO] Using offline Python environment: $DSA_PYTHON"

DSA_VER="$("$DSA_PYTHON" -m die_shift_studio.dependencies --version | tr -d '\r\n')"
if [[ -z "$DSA_VER" ]]; then
    echo "[ERR] Failed to read software version from die_shift_studio." >&2
    exit 1
fi
echo "[INFO] Target release version: $DSA_VER"

echo "[INFO] Checking offline Python dependencies..."
if ! "$DSA_PYTHON" -m die_shift_studio.dependencies; then
    echo "[ERR] Dependency check failed. Install required wheels into this offline environment first." >&2
    exit 1
fi
if ! "$DSA_PYTHON" -c "import PyInstaller, openpyxl" >/dev/null 2>&1; then
    echo "[ERR] Missing PyInstaller or openpyxl in $DSA_PYTHON (offline build never downloads packages)." >&2
    exit 1
fi
if [[ "$BUILD_DSA" -eq 1 ]] && ! "$DSA_PYTHON" -c "import ezdxf" >/dev/null 2>&1; then
    echo "[ERR] Missing ezdxf in $DSA_PYTHON (required for Die_Shift_Analyze offline build)." >&2
    exit 1
fi

mkdir -p "$SCRIPT_DIR/dist" "$SCRIPT_DIR/build"

clean_old_linux_artifacts() {
    local prefix="$1"
    local current_name="$2"
    shopt -s nullglob
    local entry base
    for entry in "$SCRIPT_DIR/dist/${prefix}" "$SCRIPT_DIR/dist/${prefix}_V"* "$SCRIPT_DIR/dist/${prefix}-V"* "$SCRIPT_DIR/dist/${prefix}_v"* "$SCRIPT_DIR/dist/${prefix}-v"*; do
        [[ -f "$entry" && ! -L "$entry" ]] || continue
        base="$(basename "$entry")"
        [[ "$base" == "$current_name" ]] && continue
        # Match ONLY exact unversioned or V<digits> Linux binary names (never .exe/.tar.gz/.sh/.md/.zip/.json).
        if [[ ! "$base" =~ ^${prefix}([_-][Vv][0-9]+)?$ ]]; then
            continue
        fi
        # Confirm ELF magic bytes before deleting so non-ELF files are never touched.
        if "$DSA_PYTHON" -c 'import sys
with open(sys.argv[1], "rb") as fp:
    raise SystemExit(0 if fp.read(4) == b"\x7fELF" else 1)' "$entry"; then
            echo "[INFO] Removing outdated Linux artifact: dist/$base"
            rm -f "$entry"
        fi
    done
    shopt -u nullglob
}

DSA_OUT="Die_Shift_Analyze_${DSA_VER}"
RDA_OUT="RealDataAnalyse_${DSA_VER}"

if [[ "$BUILD_DSA" -eq 1 ]]; then
    echo "[INFO] Building $DSA_OUT ..."
    "$DSA_PYTHON" -m PyInstaller --clean --noconfirm \
        --distpath "$SCRIPT_DIR/dist" \
        --workpath "$SCRIPT_DIR/build/pyinstaller_linux_dieshift" \
        "$SCRIPT_DIR/Die_Shift_Analyze.spec"
    if [[ ! -f "$SCRIPT_DIR/dist/$DSA_OUT" ]]; then
        echo "[ERR] Build output missing: $SCRIPT_DIR/dist/$DSA_OUT" >&2
        exit 1
    fi
    chmod +x "$SCRIPT_DIR/dist/$DSA_OUT"
    clean_old_linux_artifacts "Die_Shift_Analyze" "$DSA_OUT"
    echo "[OK] Ready: $SCRIPT_DIR/dist/$DSA_OUT"
fi

if [[ "$BUILD_RDA" -eq 1 ]]; then
    echo "[INFO] Building $RDA_OUT ..."
    "$DSA_PYTHON" -m PyInstaller --clean --noconfirm \
        --distpath "$SCRIPT_DIR/dist" \
        --workpath "$SCRIPT_DIR/build/pyinstaller_linux_realdata" \
        "$SCRIPT_DIR/RealDataAnalyse/RealDataAnalyse.spec"
    if [[ ! -f "$SCRIPT_DIR/dist/$RDA_OUT" ]]; then
        echo "[ERR] Build output missing: $SCRIPT_DIR/dist/$RDA_OUT" >&2
        exit 1
    fi
    chmod +x "$SCRIPT_DIR/dist/$RDA_OUT"
    clean_old_linux_artifacts "RealDataAnalyse" "$RDA_OUT"
    echo "[OK] Ready: $SCRIPT_DIR/dist/$RDA_OUT"
fi

echo "[INFO] Syncing bundled sample cases into dist/ ..."
"$DSA_PYTHON" -m RealDataAnalyse.projects --install-case "$SCRIPT_DIR/dist"

echo "[OK] Offline Linux build finished successfully."
