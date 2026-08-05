#!/usr/bin/env python3
"""Runtime configuration for the marcos_client library.

Callers construct a :class:`MarcosConfig` directly and pass it into
:class:`experiment.Experiment` and any other entry point that needs
per-installation settings::

    from marcos_config import MarcosConfig, GradBoard
    config = MarcosConfig(ip_address="192.168.1.189", grad_board=GradBoard.OCRA1)

The dataclass is inert -- consumers are free to build one from a TOML file,
CLI args, hardcoded values, environment variables, or any other source.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class GradBoard(StrEnum):
    """Supported gradient boards."""

    OCRA1 = "ocra1"
    GPA_FHDO = "gpa-fhdo"


@dataclass(frozen=True)
class MarcosConfig:
    """Per-installation configuration for a MaRCoS client session."""

    ip_address: str
    grad_board: GradBoard
    port: int = 11111
    fpga_clk_freq_MHz: float = 122.88
    gpa_fhdo_current_per_volt: float = 2.5

    def __post_init__(self) -> None:
        # Coerce raw strings (e.g. from call sites that use "ocra1" instead
        # of GradBoard.OCRA1) into enum members; raises ValueError for
        # unknown values.
        if not isinstance(self.grad_board, GradBoard):
            object.__setattr__(self, "grad_board", GradBoard(self.grad_board))
