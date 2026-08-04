#! /bin/bash
# shellcheck source=/dev/null

# Activate the pixi environment
eval "$(pixi shell-hook)"

# Add shell completions
source <(pixi completion --shell bash)
source <(just --completions bash)

# Source .envrc from the repo root if it exists
parent_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")"/.. && pwd)"
if [[ -f "$parent_dir/.envrc" ]]; then
    # shellcheck source=/dev/null
    source "$parent_dir/.envrc"
fi

# Ensure subshells do not unnecessarily source this again.
if [[ "${BASH_ENV:-}" == "$(readlink -f "${BASH_SOURCE[0]:-}")" ]]; then
    unset BASH_ENV
fi
