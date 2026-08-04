#!/usr/bin/env bash
set -euo pipefail

# Ensure the user's .bashrc sources the devcontainer.bashrc.
# This is added in the devcontainer's postStartCommand to ensure it runs after
# custom dotfiles have already been applied.

workspace_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

line="source ${workspace_dir}/.devcontainer/devcontainer.bashrc"

if ! grep -Fqx "${line}" ~/.bashrc 2>/dev/null; then
    printf '%s\n' "${line}" >> ~/.bashrc
fi
