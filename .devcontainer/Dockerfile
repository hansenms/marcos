FROM mcr.microsoft.com/devcontainers/base:jammy

USER vscode

ARG PIXI_VERSION
RUN mkdir -p /home/vscode/.pixi/bin \
    && curl -L -o /home/vscode/.pixi/bin/pixi -fsSL --compressed "https://github.com/prefix-dev/pixi/releases/download/v${PIXI_VERSION}/pixi-$(uname -m)-unknown-linux-musl" \
    && chmod +x /home/vscode/.pixi/bin/pixi
ENV PATH="/home/vscode/.pixi/bin/:${PATH}"
