"""Core SQL Repair Agent with perceive-plan-act loop."""
import json
from typing import Dict, List, Optional, Any
from submission.schema_utils import parse_schema
from submission.repair_strategies import try_repair, get_all_strategies


class SQLRepairAgent:
    """Stateful agent that repairs SQL through a perceive-plan-act loop."""

    def __init__(self, config: Optional[Dict] = None):
        self.config = config or {}
        self.max_tool_calls = self.config.get("max_tool_calls", 8)
        self.max_repair_attempts = self.config.get("max_repair_attempts", 3)

        # Internal state
        self.step_count = 0
        self.phase = "initial"  # initial, schema, retrieve, hint, repair, submit
        self.observation_history = []
        self.schema_info = None
        self.original_sql = None
        self.candidate_sqls = []
        self.current_candidate_idx = 0
        self.best_sql = None
        self.best_matches = False
        self.hints = None
        self.retrieved = None

    def reset(self):
        """Reset agent state for new task."""
        self.step_count = 0
        self.phase = "initial"
        self.observation_history = []
        self.schema_info = None
        self.original_sql = None
        self.candidate_sqls = []
        self.current_candidate_idx = 0
        self.best_sql = None
        self.best_matches = False
        self.hints = None
        self.retrieved = None

    def act(self, observation: Dict) -> Dict:
        """
        Main decision function - returns a tool action based on observation.
        This implements the perceive-plan-act loop.
        """
        self.step_count += 1
        self.observation_history.append(observation)

        # Extract key info from observation
        remaining = observation.get("remaining", self.max_tool_calls)
        issue_sql = observation.get("issue_sql", "")
        task = observation.get("task", {})
        history = observation.get("history", [])

        # Initialize on first call
        if self.original_sql is None:
            self.original_sql = issue_sql
            self.best_sql = issue_sql

        # Update state from history
        self._update_state_from_history(history)

        # Decide next action based on phase and remaining budget
        action = self._decide_action(observation, remaining)

        return action

    def _update_state_from_history(self, history: List[Dict]):
        """Update internal state from tool history."""
        for event in history:
            tool = event.get("tool")
            observation = event.get("observation", {})

            if tool == "schema":
                self.schema_info = parse_schema(observation)
            elif tool == "repair_hint":
                self.hints = observation
            elif tool == "retrieve":
                self.retrieved = observation
            elif tool == "execute" and event.get("sql") == self.original_sql:
                # First execution of original draft
                pass
            elif tool == "check":
                # Track best candidate
                if observation.get("matches_example"):
                    self.best_sql = event.get("sql")
                    self.best_matches = True

    def _decide_action(self, observation: Dict, remaining: int) -> Dict:
        """Decide next tool action based on current phase and budget."""

        # Phase 1: Execute original draft to see error/result (mandatory before hint)
        if self.phase == "initial":
            self.phase = "schema"
            return {"tool": "execute", "sql": self.original_sql}

        # Phase 2: Get schema
        if self.phase == "schema":
            self.phase = "retrieve"
            return {"tool": "schema"}

        # Phase 3: Retrieve similar examples
        if self.phase == "retrieve":
            self.phase = "hint"
            task = observation.get("task", {})
            query = f"{task.get('question', '')} {self.original_sql}"
            return {"tool": "retrieve", "query": query[:2000]}

        # Phase 4: Get repair hints (must have executed original first)
        if self.phase == "hint":
            self.phase = "repair"
            return {"tool": "repair_hint"}

        # Phase 5: Iterative repair with check
        if self.phase == "repair":
            return self._repair_step(observation, remaining)

        # Phase 6: Submit best candidate
        return {"tool": "submit", "sql": self.best_sql}

    def _repair_step(self, observation: Dict, remaining: int) -> Dict:
        """Handle iterative repair phase."""
        # Build observation context for repair strategies
        history = observation.get("history", [])
        last_obs = history[-1].get("observation", {}) if history else {}

        # Handle case where observation is a list (schema, retrieve, repair_hint)
        if isinstance(last_obs, list):
            last_obs = {}

        repair_obs = {
            "error": last_obs.get("error") if isinstance(last_obs, dict) else None,
            "matches_example": last_obs.get("matches_example") if isinstance(last_obs, dict) else None,
            "hints": self.hints,
            "retrieved": self.retrieved,
        }

        # Generate candidates if not done yet
        if not self.candidate_sqls and self.schema_info:
            self.candidate_sqls = try_repair(
                repair_obs,
                self.schema_info,
                self.original_sql,
                self.max_repair_attempts
            )
            self.current_candidate_idx = 0

        # Try next candidate
        while self.current_candidate_idx < len(self.candidate_sqls):
            candidate = self.candidate_sqls[self.current_candidate_idx]
            self.current_candidate_idx += 1

            # Skip if we've already checked this
            already_checked = any(
                e.get("tool") == "check" and e.get("sql") == candidate
                for e in observation.get("history", [])
            )
            if not already_checked:
                # If this is the last candidate or budget is tight, submit
                if self.current_candidate_idx >= len(self.candidate_sqls) or remaining <= 1:
                    self.best_sql = candidate
                    return {"tool": "submit", "sql": candidate}

                # Otherwise check it
                return {"tool": "check", "sql": candidate}

        # No more candidates, submit best so far
        return {"tool": "submit", "sql": self.best_sql}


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