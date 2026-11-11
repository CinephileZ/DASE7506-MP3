"""SQL repair agent entry point.

Import note: the grading runner puts *this export directory* on ``PYTHONPATH``,
which makes ``agent`` a top-level module. When the repository root is on the
path instead (for example when running the local harness without ``PYTHONPATH``)
the ``submission.agent`` form is the one that resolves. Support both so the
entry point is reproducible under either invocation.
"""
try:  # repository-root layout
    from submission.agent import SQLRepairAgent, create_agent  # noqa: F401
except ImportError:  # export layout (PYTHONPATH points at this directory)
    from agent import SQLRepairAgent, create_agent  # noqa: F401

__all__ = ["create_agent", "SQLRepairAgent"]
