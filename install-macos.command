#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

python_path() {
    local name candidate
    for name in python3.12 python3.13 python3.11 python3; do
        candidate=$(command -v "$name") || continue
        if "$candidate" -c 'import sys; sys.exit(not ((3, 11) <= sys.version_info[:2] <= (3, 13)))'; then
            printf '%s\n' "$candidate"
            return
        fi
    done
    return 1
}

for prefix in /usr/local/bin /opt/homebrew/bin; do
    if [[ -x "$prefix/brew" ]]; then
        export PATH="$prefix:$PATH"
    fi
done

if [[ ${1:-install} == install ]]; then
    packages=()
    if ! python_path >/dev/null; then packages+=(python@3.12); fi
    if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then packages+=(ffmpeg); fi
    if [[ ${#packages[@]} != 0 ]]; then
        if ! command -v brew >/dev/null; then
            echo 'Installing Homebrew. macOS may ask for your administrator password.'
            installer=$(mktemp)
            trap 'rm -f "$installer"' EXIT
            /usr/bin/curl --fail --silent --show-error --location \
                https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh -o "$installer"
            /bin/bash "$installer"
            export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
        fi
        HOMEBREW_NO_INSTALL_CLEANUP=1 brew install "${packages[@]}"
    fi
fi
python=$(python_path) || { echo 'Python 3.11–3.13 is required.' >&2; exit 1; }
exec "$python" ./worker_setup.py "$@"
