"""Replace the zero-tool starter with a state-dependent SQL repair agent."""
import json
from pathlib import Path
from submission.agent import SQLRepairAgent, create_agent as create_agent_impl


def create_agent(checkpoint=None):
    """Factory function required by the evaluation framework."""
    config = {}
    if checkpoint:
        try:
            with open(checkpoint, 'r') as f:
                config = json.load(f)
        except Exception:
            pass

    return SQLRepairAgent(config)