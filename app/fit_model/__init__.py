"""Task admission and explainable fit evidence, modules 01–03."""
from ._legacy_imports import register_legacy_imports
from .matching.engine import evaluate

register_legacy_imports()

__all__ = ["evaluate"]
