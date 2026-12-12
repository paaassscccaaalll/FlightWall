"""Pluggable display screens (see base.py). Import create_all() to get instances."""

from .base import REGISTRY, Screen, create_all, register

__all__ = ["REGISTRY", "Screen", "create_all", "register"]
