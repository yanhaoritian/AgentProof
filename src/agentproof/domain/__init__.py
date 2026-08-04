"""Stable public API for AgentProof's domain rules."""

from agentproof.domain.enums import (
    EvaluationRunState,
    GateDecision,
    GateReasonCode,
    GoldenSetState,
    JobState,
    RunFailureKind,
)
from agentproof.domain.errors import InvalidStateTransition
from agentproof.domain.gate_policy import GateFacts, GatePolicy, GateResult, evaluate_gate
from agentproof.domain.state_machines import (
    transition_golden_set,
    transition_job,
    transition_run,
)

__all__ = [
    "EvaluationRunState",
    "GateDecision",
    "GateFacts",
    "GatePolicy",
    "GateReasonCode",
    "GateResult",
    "GoldenSetState",
    "InvalidStateTransition",
    "JobState",
    "RunFailureKind",
    "evaluate_gate",
    "transition_golden_set",
    "transition_job",
    "transition_run",
]
