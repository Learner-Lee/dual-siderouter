"""Collectors for Ubuntu Master, OpenWrt Backup, and optional Main Router."""

from .main_router import MainRouterCollector
from .openwrt import OpenWrtCollector
from .runner import CommandResult, CommandRunner, SubprocessRunner
from .ubuntu import UbuntuCollector

__all__ = [
    "CommandResult",
    "CommandRunner",
    "SubprocessRunner",
    "UbuntuCollector",
    "OpenWrtCollector",
    "MainRouterCollector",
]
