"""Versioned local registry. Discovery and registration grant no execution authority."""
from __future__ import annotations

from dataclasses import dataclass
from inspect import signature
from types import MappingProxyType
from typing import Callable

from .batching import plan_batches, resolve_impact
from .coverage import verify_coverage
from .planned import execute_unit
from .evidence import verify_outcome, verify_test
from .final_review import finalize
from .inventory import freeze
from .journal import commit, restore, inspect_checkpoint
from .provider_errors import classify_provider_error


@dataclass(frozen=True)
class Capability:
    name: str
    handler: Callable
    output: str
    effect: str
    requires: tuple[str, ...] = ()
    version: str = "1.0.0"

    def describe(self):
        return {"id": self.name, "version": self.version,
                "inputs": list(signature(self.handler).parameters), "output": self.output,
                "effect": self.effect, "requires": list(self.requires)}


_SPECS = (
    Capability("review.scope.freeze", freeze, "Scope", "read"),
    Capability("review.batch.plan", plan_batches, "packets", "pure", ("review.scope.freeze",)),
    Capability("review.impact.resolve", resolve_impact, "actions", "pure", ("review.batch.plan",)),
    Capability("review.failure.classify", classify_provider_error, "kind,reason", "pure"),
    Capability("review.outcome.verify", verify_outcome, "completion", "pure"),
    Capability("review.test.verify", verify_test, "test_status", "pure"),
    Capability("review.checkpoint.inspect", inspect_checkpoint, "audit", "read", ("review.outcome.verify",)),
    Capability("review.checkpoint.commit", commit, "call_receipt", "journal"),
    Capability("review.checkpoint.restore", restore, "response_or_none", "journal",
               ("review.checkpoint.commit",)),
    Capability("review.unit.execute", execute_unit, "unit_result", "bound_operation_and_journal",
               ("review.failure.classify", "review.checkpoint.restore", "review.checkpoint.commit",
                "review.scope.freeze", "review.batch.plan", "review.test.verify", "review.outcome.verify")),
    Capability("review.coverage.verify", verify_coverage, "coverage", "pure", ("review.scope.freeze", "review.test.verify")),
    Capability("review.finalize", finalize, "ReviewResult", "pure", ("review.coverage.verify",)),
)
REGISTRY = MappingProxyType({spec.name: spec for spec in _SPECS})


def register(sink):
    """Export descriptors and the same callables used by the controller, in dependency order."""
    for spec in _SPECS:
        sink(spec.describe(), spec.handler)


def invoke(name, *args, version="1.0.0", **kwargs):
    spec = REGISTRY[name]
    if version != spec.version:
        raise ValueError("unknown capability version")
    return spec.handler(*args, **kwargs)
