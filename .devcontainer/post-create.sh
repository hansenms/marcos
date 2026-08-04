#!/usr/bin/env bash
set -euo pipefail

# Ensure the current user owns the .pixi directory, which is a Docker volume.
sudo chown "$USER" .pixi

# Create a user-specific .envrc template if it doesn't exist. This file is
# git-ignored and is a place to set environment variables specific to your
# local setup. It is sourced when running in the devcontainer.
parent_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")"/.. && pwd)"
if [[ ! -f "$parent_dir/.envrc" ]]; then
	cat <<-'EOF' >"$parent_dir/.envrc"
		# shellcheck shell=bash

		# This file is excluded from git and is a place to set environment
		# variables that are specific to your local setup. It is sourced when
		# running in the devcontainer.

		# Host of the Red Pitaya to connect to:
		# export MARCOS_RP_HOST="rp-f0xxxx.local"
	EOF
fi

# Install the pixi environment (toolchain + client runtime dependencies).
pixi install
