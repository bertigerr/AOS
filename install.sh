#!/bin/sh
# Install for the current Linux/WSL2 user. No sudo, Git or project checkout required.
set -eu

install_entity() {
    if [ "$(uname -s)" != Linux ]; then
        echo 'Entity currently supports Linux and Windows via WSL2.' >&2
        exit 1
    fi
    uv_cmd=uv
    if ! command -v uv >/dev/null 2>&1; then
        if [ ! -x "$HOME/.local/bin/uv" ]; then
            echo 'Installing uv from astral.sh for the current user...'
            installer=$(mktemp)
            trap 'rm -f "$installer"' EXIT
            curl -fsSL https://astral.sh/uv/install.sh -o "$installer"
            UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 sh "$installer"
        fi
        uv_cmd="$HOME/.local/bin/uv"
    fi
    # Keep the distribution separate from the unrelated PyPI tool named agentos.
    export UV_TOOL_DIR="$HOME/.local/share/entity/tools"
    "$uv_cmd" tool install --no-config --python 3.12 --reinstall \
        'agentos @ https://github.com/bertigerr/AOS/archive/refs/heads/main.zip'
    bin=$("$uv_cmd" tool dir --bin)
    "$bin/entity" --version
    case ":$PATH:" in
        *":$bin:"*) ;;
        *) "$uv_cmd" tool update-shell ;;
    esac
    printf '\nOpen a new terminal and run: entity\nOr start now: "%s/entity"\n' "$bin"
}

install_entity
