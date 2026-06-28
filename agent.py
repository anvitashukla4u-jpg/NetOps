"""
NetOps Intelligence Agent
=========================
AI decision-support system that analyzes ITSM incident data to generate
explainable infrastructure recommendations under operational constraints.

Architecture (see README.md):
    ITSM Data -> Claude-powered Reasoning (tool orchestration) ->
    Structured Recommendation (reasoning trace + confidence) ->
    Human Approval Layer (audit trail) -> Action / Recommendation

This module is governance-first: the agent NEVER executes anything on its
own. Every recommendation requires explicit human approval, and every
decision (generated, approved, rejected, executed) is written to an audit
log.
"""

import json
import os
import uuid
from datetime import datetime, timezone

import pandas as pd
import anthropic
from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv()

DEFAULT_MODEL = "claude-sonnet-4-6"
DEFAULT_DATA_PATH = "data.xlsx"
AUDIT_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit_log.jsonl")

DEFAULT_CONSTRAINTS = {
    "cost_budget": 10000,        # $/month
    "reliability_sla": 0.9999,   # 99.99%
    "mttr_target": 30,           # max minutes
    "team_capacity": 5,          # engineers
    "compliance": ["SOC2"],
}


# ---------------------------------------------------------------------------
# Data layer
# ---------------------------------------------------------------------------

def _load_tickets(data_path: str) -> pd.DataFrame:
    """Load ITSM ticket data and derive the fields the tools rely on."""
    df = pd.read_excel(data_path)
    df["Time Logged"] = pd.to_datetime(df["Time Logged"], errors="coerce")
    df["Time Closed"] = pd.to_datetime(df["Time Closed"], errors="coerce")

    # One row per ticket (the raw export has one row per memo/update).
    tickets = df.drop_duplicates(subset="Ref#").copy()
    tickets["MTTR_hours"] = (
        tickets["Time Closed"] - tickets["Time Logged"]
    ).dt.total_seconds() / 3600
    tickets["DayOfWeek"] = tickets["Time Logged"].dt.day_name()

    # Keep memo text indexed by ticket so RCA tools can pull qualitative detail.
    memos = (
        df[["Ref#", "Memo", "Memo Author", "Category"]]
        .dropna(subset=["Memo"])
        .copy()
    )
    return tickets, memos


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
# Each tool is a plain Python function over the ticket data. Claude decides
# when and how to call them via the Anthropic tool-use API; the agent never
# pre-decides the analysis path for the model.

class Tools:
    """Pattern Analyzer / Incident Correlator / Constraint Evaluator / RCA."""

    def __init__(self, tickets: pd.DataFrame, memos: pd.DataFrame, constraints: dict):
        self.tickets = tickets
        self.memos = memos
        self.constraints = constraints

    # -- Pattern Analyzer ---------------------------------------------------
    def analyze_patterns(self, dimension: str, category: str = None, queue: str = None) -> dict:
        """Group tickets by a dimension and report volume + MTTR per group."""
        dim_map = {
            "category": "Category",
            "queue": "Queue",
            "day_of_week": "DayOfWeek",
            "priority": "Current Priority",
            "closed_by": "Request Closed By",
        }
        col = dim_map.get(dimension)
        if col is None:
            return {"error": f"Unknown dimension '{dimension}'. Valid: {list(dim_map)}"}

        df = self.tickets
        if category:
            df = df[df["Category"].astype(str).str.lower() == str(category).lower()]
        if queue:
            df = df[df["Queue"].astype(str).str.lower() == str(queue).lower()]

        if df.empty:
            return {"error": "No matching tickets for the given filters."}

        grouped = (
            df.groupby(col)
            .agg(ticket_count=("Ref#", "count"), avg_mttr_hours=("MTTR_hours", "mean"))
            .sort_values("ticket_count", ascending=False)
            .head(10)
        )
        grouped["avg_mttr_hours"] = grouped["avg_mttr_hours"].round(2)
        return {
            "dimension": dimension,
            "filters": {"category": category, "queue": queue},
            "results": grouped.reset_index().to_dict(orient="records"),
        }

    # -- Incident Correlator -------------------------------------------------
    def correlate_incidents(self, category: str = None, queue: str = None) -> dict:
        """Find co-occurring categories (cascade risk) and team MTTR for a slice."""
        df = self.tickets
        focal = df
        if category:
            focal = focal[focal["Category"].astype(str).str.lower() == str(category).lower()]
        if queue:
            focal = focal[focal["Queue"].astype(str).str.lower() == str(queue).lower()]

        if focal.empty:
            return {"error": "No matching tickets for the given filters."}

        # Cascade: other categories logged by the same requester within 24h
        # of a focal-category ticket.
        cascades = []
        requesters = focal["Requester Name"].dropna().unique()[:200]
        related = df[df["Requester Name"].isin(requesters)]
        for _, row in focal.head(50).iterrows():
            window = related[
                (related["Requester Name"] == row["Requester Name"])
                & (related["Ref#"] != row["Ref#"])
                & ((related["Time Logged"] - row["Time Logged"]).abs() <= pd.Timedelta(hours=24))
            ]
            cascades.extend(window["Category"].dropna().tolist())

        cascade_counts = pd.Series(cascades).value_counts().head(5).to_dict() if cascades else {}

        team_perf = (
            focal.groupby("Request Closed By")
            .agg(ticket_count=("Ref#", "count"), avg_mttr_hours=("MTTR_hours", "mean"))
            .sort_values("avg_mttr_hours")
            .head(10)
        )
        team_perf["avg_mttr_hours"] = team_perf["avg_mttr_hours"].round(2)

        return {
            "filters": {"category": category, "queue": queue},
            "co_occurring_categories_within_24h": cascade_counts,
            "team_performance": team_perf.reset_index().to_dict(orient="records"),
        }

    # -- RCA / memo sampler ---------------------------------------------------
    def get_incident_memos(self, category: str, limit: int = 15) -> dict:
        """Return sample memo text for a category for qualitative root-cause reading."""
        subset = self.memos[
            self.memos["Category"].astype(str).str.lower() == str(category).lower()
        ]
        if subset.empty:
            return {"error": f"No memos found for category '{category}'."}
        sample = subset["Memo"].dropna().astype(str).head(limit).tolist()
        return {"category": category, "memo_count_returned": len(sample), "memos": sample}

    # -- Constraint Evaluator -------------------------------------------------
    def evaluate_constraints(
        self,
        estimated_cost: float = None,
        estimated_mttr_minutes: float = None,
        estimated_reliability: float = None,
        team_engineers_required: int = None,
        compliance_requirements: list = None,
    ) -> dict:
        """Check a proposed change against the operational constraints."""
        c = self.constraints
        checks = {}

        if estimated_cost is not None:
            checks["cost_budget"] = {
                "limit": c.get("cost_budget"),
                "estimated": estimated_cost,
                "satisfied": estimated_cost <= c.get("cost_budget", float("inf")),
            }
        if estimated_mttr_minutes is not None:
            checks["mttr_target"] = {
                "limit": c.get("mttr_target"),
                "estimated": estimated_mttr_minutes,
                "satisfied": estimated_mttr_minutes <= c.get("mttr_target", float("inf")),
            }
        if estimated_reliability is not None:
            checks["reliability_sla"] = {
                "limit": c.get("reliability_sla"),
                "estimated": estimated_reliability,
                "satisfied": estimated_reliability >= c.get("reliability_sla", 0),
            }
        if team_engineers_required is not None:
            checks["team_capacity"] = {
                "limit": c.get("team_capacity"),
                "estimated": team_engineers_required,
                "satisfied": team_engineers_required <= c.get("team_capacity", float("inf")),
            }
        if compliance_requirements is not None:
            required = set(c.get("compliance", []))
            provided = set(compliance_requirements)
            checks["compliance"] = {
                "required": list(required),
                "addressed": list(provided),
                "satisfied": required.issubset(provided),
            }

        if not checks:
            return {"error": "No estimates provided to evaluate against constraints."}

        return {
            "checks": checks,
            "all_satisfied": all(v["satisfied"] for v in checks.values()),
        }


TOOL_DEFINITIONS = [
    {
        "name": "analyze_patterns",
        "description": (
            "Pattern Analyzer. Groups historical incidents by a dimension "
            "(category, queue, day_of_week, priority, closed_by) and reports "
            "ticket volume and average MTTR per group. Use this to find "
            "patterns like 'incidents spike on Mondays' or 'this category "
            "dominates volume'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "dimension": {
                    "type": "string",
                    "enum": ["category", "queue", "day_of_week", "priority", "closed_by"],
                },
                "category": {"type": "string", "description": "Optional filter by category"},
                "queue": {"type": "string", "description": "Optional filter by queue"},
            },
            "required": ["dimension"],
        },
    },
    {
        "name": "correlate_incidents",
        "description": (
            "Incident Correlator. Finds categories that co-occur with a focal "
            "category/queue within a 24h window for the same requester "
            "(cascade risk), and compares MTTR across the teams/people who "
            "closed those tickets (capability gaps)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
                "queue": {"type": "string"},
            },
        },
    },
    {
        "name": "get_incident_memos",
        "description": (
            "Returns a sample of raw ticket memo text for a category so the "
            "root cause can be read qualitatively, not just from aggregate stats."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
                "limit": {"type": "integer", "default": 15},
            },
            "required": ["category"],
        },
    },
    {
        "name": "evaluate_constraints",
        "description": (
            "Constraint Evaluator. Checks a proposed recommendation's estimated "
            "cost, MTTR, reliability, team capacity, and compliance coverage "
            "against the operator's configured constraints. Call this before "
            "submitting any recommendation that has a cost or staffing impact."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "estimated_cost": {"type": "number", "description": "Monthly $ cost of the recommendation"},
                "estimated_mttr_minutes": {"type": "number"},
                "estimated_reliability": {"type": "number", "description": "e.g. 0.9995"},
                "team_engineers_required": {"type": "integer"},
                "compliance_requirements": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Compliance regimes the recommendation addresses, e.g. ['SOC2']",
                },
            },
        },
    },
    {
        "name": "submit_recommendation",
        "description": (
            "Submit the final structured recommendation. Call this exactly once, "
            "after you have gathered enough evidence from the other tools. This "
            "ends the analysis and routes the recommendation to human approval."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "recommendation": {
                    "type": "string",
                    "description": "The concrete, actionable recommendation.",
                },
                "reasoning_trace": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Short steps describing how you reached this conclusion, e.g. ['Analyzed patterns', 'Identified root cause', 'Evaluated constraints'].",
                },
                "confidence": {
                    "type": "number",
                    "description": "0.0-1.0 confidence in this recommendation.",
                },
                "constraint_summary": {
                    "type": "string",
                    "description": "One line on which constraints were checked and whether they were satisfied.",
                },
            },
            "required": ["recommendation", "reasoning_trace", "confidence"],
        },
    },
]

SYSTEM_PROMPT_TEMPLATE = """You are the NetOps Intelligence Agent, a decision-support system for \
infrastructure operations. You analyze historical ITSM incident data to explain why incidents \
happen and recommend what to do about it.

Operating rules:
- Reason step by step. Use the analysis tools (analyze_patterns, correlate_incidents, \
get_incident_memos) to gather evidence before concluding anything. Do not guess at numbers \
you can look up.
- Always check operational constraints with evaluate_constraints before finalizing any \
recommendation that has a cost, staffing, or reliability impact.
- You never execute changes yourself. You only produce a recommendation for a human to \
approve. Every recommendation requires human approval - this is non-negotiable governance \
policy, not a suggestion.
- When you are done analyzing, call submit_recommendation exactly once with a concrete \
recommendation, a short reasoning trace, a confidence score (0-1), and a constraint summary.

Current operational constraints:
{constraints}
"""


YES_WORDS = {"y", "yes", "yeah", "yep", "approve", "approved", "ok", "okay"}
NO_WORDS = {"n", "no", "nope", "reject", "rejected", "deny", "denied"}


def _ask_yes_no(prompt: str) -> bool:
    """Robust y/n prompt: accepts y/yes/approve/etc, reprompts on garbage input."""
    while True:
        decision = input(prompt).strip().lower()
        if decision in YES_WORDS or decision.startswith("approve"):
            return True
        if decision in NO_WORDS or decision.startswith("reject") or decision.startswith("deny"):
            return False
        print("Please answer 'y' (approve) or 'n' (reject).")


# ---------------------------------------------------------------------------
# NetOpsAgent
# ---------------------------------------------------------------------------

class NetOpsAgent:
    def __init__(self, model: str = DEFAULT_MODEL, data_path: str = DEFAULT_DATA_PATH, api_key: str = None):
        resolved_key = api_key or os.getenv("ANTHROPIC_API_KEY")
        if not resolved_key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY is not set. Add it to your .env file in this folder, e.g.\n"
                "  ANTHROPIC_API_KEY=sk-ant-...\n"
                "Get a key at https://console.anthropic.com/settings/keys"
            )
        self.model = model
        self.client = Anthropic(api_key=resolved_key, timeout=60.0, max_retries=1)
        self.constraints = dict(DEFAULT_CONSTRAINTS)
        self.tickets, self.memos = _load_tickets(data_path)
        self.tools = Tools(self.tickets, self.memos, self.constraints)
        self._tool_fns = {
            "analyze_patterns": self.tools.analyze_patterns,
            "correlate_incidents": self.tools.correlate_incidents,
            "get_incident_memos": self.tools.get_incident_memos,
            "evaluate_constraints": self.tools.evaluate_constraints,
        }

    def set_constraints(self, constraints: dict) -> None:
        """Update the operational constraints the agent must satisfy."""
        self.constraints.update(constraints)

    def _system_prompt(self) -> str:
        return SYSTEM_PROMPT_TEMPLATE.format(constraints=json.dumps(self.constraints, indent=2))

    def generate_recommendation(self, query: str, max_iterations: int = 6) -> dict:
        """
        Run the reasoning loop: Claude calls tools (pattern analyzer, incident
        correlator, RCA memo sampler, constraint evaluator) as needed, then
        submits a structured recommendation.
        """
        messages = [{"role": "user", "content": query}]
        reasoning_trace_log = []

        for i in range(max_iterations):
            force_final = i == max_iterations - 1
            print(f"  ...thinking (step {i + 1}/{max_iterations})" if i else "  ...analyzing", flush=True)
            try:
                response = self.client.messages.create(
                    model=self.model,
                    max_tokens=2000,
                    system=self._system_prompt(),
                    tools=TOOL_DEFINITIONS,
                    tool_choice={"type": "tool", "name": "submit_recommendation"} if force_final else {"type": "auto"},
                    messages=messages,
                )
            except anthropic.AuthenticationError:
                raise RuntimeError(
                    "Anthropic rejected the API key. Check ANTHROPIC_API_KEY in your .env file."
                )
            except anthropic.PermissionDeniedError:
                raise RuntimeError(
                    "Anthropic API key is valid but lacks permission for this request."
                )
            except anthropic.BadRequestError as exc:
                msg = str(exc)
                if "credit balance" in msg.lower():
                    raise RuntimeError(
                        "Your Anthropic account credit balance is too low. Add credits at "
                        "https://console.anthropic.com/settings/billing and try again."
                    )
                raise RuntimeError(f"Anthropic API rejected the request: {msg}")
            except anthropic.RateLimitError:
                raise RuntimeError(
                    "Anthropic API rate limit hit. Wait a moment and try again."
                )
            except anthropic.APIConnectionError:
                raise RuntimeError(
                    "Could not reach the Anthropic API. Check your network connection."
                )

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if not tool_uses:
                # Claude responded with text only; nudge it to use the tools/finish.
                messages.append({"role": "assistant", "content": response.content})
                messages.append({
                    "role": "user",
                    "content": "Please continue your analysis using the available tools, "
                                "then call submit_recommendation to finish.",
                })
                continue

            messages.append({"role": "assistant", "content": response.content})
            tool_results = []
            final = None

            for tool_use in tool_uses:
                if tool_use.name == "submit_recommendation":
                    final = tool_use.input
                    continue
                fn = self._tool_fns.get(tool_use.name)
                print(f"      -> {tool_use.name}({tool_use.input})", flush=True)
                if fn is None:
                    result = {"error": f"Unknown tool '{tool_use.name}'"}
                else:
                    try:
                        result = fn(**tool_use.input)
                    except Exception as exc:  # tool errors shouldn't crash the agent
                        result = {"error": str(exc)}
                reasoning_trace_log.append(f"Called {tool_use.name}({tool_use.input})")
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tool_use.id,
                    "content": json.dumps(result, default=str),
                })

            if final is not None:
                return self._finalize(query, final, reasoning_trace_log)

            messages.append({"role": "user", "content": tool_results})

        # Exhausted iterations without an explicit submission - degrade gracefully.
        return self._finalize(
            query,
            {
                "recommendation": "Unable to reach a confident recommendation within the "
                                   "analysis budget. Recommend manual review by an ops lead.",
                "reasoning_trace": reasoning_trace_log or ["No tool calls completed"],
                "confidence": 0.0,
                "constraint_summary": "Not evaluated - analysis incomplete.",
            },
            reasoning_trace_log,
        )

    def _finalize(self, query: str, final: dict, tool_call_log: list) -> dict:
        raw_confidence = final.get("confidence")
        if raw_confidence is None:
            confidence = 0.0
            confidence_note = "model did not return a confidence score"
        else:
            try:
                confidence = float(raw_confidence)
            except (TypeError, ValueError):
                confidence = 0.0
                confidence_note = f"could not parse confidence value {raw_confidence!r}"
            else:
                confidence_note = None

        recommendation = {
            "query": query,
            "recommendation": final.get("recommendation", ""),
            "reasoning_trace": tool_call_log + list(final.get("reasoning_trace", [])),
            "confidence": confidence,
            "confidence_note": confidence_note,
            "constraint_summary": final.get("constraint_summary", ""),
            "constraints": dict(self.constraints),
            # Governance: every recommendation requires approval, full stop.
            "requires_approval": True,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "id": str(uuid.uuid4()),
        }
        self._audit("generated", recommendation)
        return recommendation

    # -- Approval layer -------------------------------------------------------
    def request_approval(self, recommendation: dict, approver: str = None, approved: bool = None, reason: str = None) -> dict:
        """
        Human approval gate. If approver/approved/reason aren't supplied, prompts
        interactively on stdin. Logs the decision to the audit trail either way.
        """
        if approved is None:
            print(f"Confidence: {recommendation['confidence']:.2f}")
            approved = _ask_yes_no("Approve this recommendation? (y/n): ")
            if approver is None:
                approver = input("Approver name: ").strip() or "unknown"
            if reason is None:
                reason = input("Reason (optional): ").strip()
        approver = approver or "unknown"
        reason = reason or ""

        approval = {
            "recommendation_id": recommendation["id"],
            "approved": approved,
            "approver": approver,
            "reason": reason,
            "decided_at": datetime.now(timezone.utc).isoformat(),
            "id": str(uuid.uuid4()),
        }
        self._audit("approved" if approved else "rejected", {**recommendation, **approval})
        return approval

    # -- Execution / fallback ---------------------------------------------------
    def execute(self, recommendation: dict, approval: dict) -> dict:
        """
        No autonomous execution: this only logs the action that *would* be
        taken (e.g. trigger a runbook) and is a no-op unless approval was
        granted. On rejection, logs the fallback strategy instead.
        """
        if not approval.get("approved"):
            outcome = {
                "status": "not_executed",
                "fallback": "Recommendation rejected - no action taken. Escalating to manual ops review.",
            }
            self._audit("execution_skipped", {**recommendation, **outcome})
            return outcome

        outcome = {
            "status": "runbook_triggered",
            "detail": f"Action queued for: {recommendation['recommendation']}",
            "executed_by": approval.get("approver"),
            "executed_at": datetime.now(timezone.utc).isoformat(),
        }
        self._audit("executed", {**recommendation, **outcome})
        return outcome

    # -- Audit trail -------------------------------------------------------------
    def _audit(self, event: str, payload: dict) -> None:
        record = {
            "event": event,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        with open(AUDIT_LOG_PATH, "a") as f:
            f.write(json.dumps(record, default=str) + "\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_recommendation(rec: dict) -> None:
    print(f"\nRecommendation: {rec['recommendation']}")
    note = f" ({rec['confidence_note']})" if rec.get("confidence_note") else ""
    print(f"Confidence: {rec['confidence']:.2f}{note}")
    if rec.get("constraint_summary"):
        print(f"Constraints: {rec['constraint_summary']}")
    print("Reasoning trace:")
    for step in rec["reasoning_trace"]:
        print(f"  - {step}")
    print()


def main():
    print("NetOps Intelligence Agent ready. Ask a question about your ticket data.")
    print("Commands: ':constraints' to view constraints, 'exit' to quit.\n")

    try:
        agent = NetOpsAgent()
    except RuntimeError as exc:
        print(f"Startup failed: {exc}")
        return

    while True:
        user_input = input("You: ").strip()
        if not user_input:
            continue
        if user_input.lower() == "exit":
            break
        if user_input == ":constraints":
            print(json.dumps(agent.constraints, indent=2))
            continue

        try:
            recommendation = agent.generate_recommendation(user_input)
        except RuntimeError as exc:
            print(f"\nError: {exc}\n")
            continue
        _print_recommendation(recommendation)

        approval = agent.request_approval(recommendation)
        outcome = agent.execute(recommendation, approval)
        print(f"\n{outcome.get('detail') or outcome.get('fallback')}\n")


if __name__ == "__main__":
    main()
