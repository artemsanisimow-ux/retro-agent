"""
Retrospective Agent
===================
Analyzes a completed sprint and generates structured retrospective:
- What went well / what didn't / what to improve
- Root cause analysis for missed tasks
- Velocity trends and flow metrics
- Action items with owners
- Insights fed back into next planning cycle

Setup:
    pip install langgraph langchain-anthropic langgraph-checkpoint-sqlite python-dotenv requests

Usage:
    python3 retro_agent.py --lang en
    python3 retro_agent.py --lang ru
"""

import os
import json
import sqlite3
import requests
from typing import TypedDict, Literal
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv

from langgraph.graph import StateGraph, END
from langgraph.checkpoint.sqlite import SqliteSaver
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage

load_dotenv()

from i18n import t as tr, get_language, get_language_instruction

model = ChatAnthropic(model="claude-opus-4-5", max_tokens=4096)


# ─────────────────────────────────────────────
# JIRA CLIENT
# ─────────────────────────────────────────────

class JiraClient:
    def __init__(self):
        self.url = os.getenv("JIRA_URL", "").rstrip("/")
        self.email = os.getenv("JIRA_EMAIL", "")
        self.token = os.getenv("JIRA_API_TOKEN", "")
        self.auth = (self.email, self.token)
        self.headers = {"Accept": "application/json", "Content-Type": "application/json"}

    def _get(self, endpoint: str, params: dict = None) -> dict:
        resp = requests.get(
            f"https://{self.url}{endpoint}",
            params=params, auth=self.auth, headers=self.headers, timeout=15
        )
        resp.raise_for_status()
        return resp.json()

    def get_projects(self) -> list[dict]:
        if not all([self.url, self.email, self.token]):
            return []
        try:
            data = self._get("/rest/api/3/project/search")
            projects = data.get("values", data) if isinstance(data, dict) else data
            return [{"key": p["key"], "name": p["name"]} for p in projects]
        except Exception as e:
            print(f"⚠️  Jira projects: {e}")
            return []

    def get_completed_sprint_issues(self, project_key: str) -> list[dict]:
        """Get issues completed in the last sprint."""
        if not all([self.url, self.email, self.token]):
            return []
        try:
            data = self._get("/rest/api/3/search/jql", {
                "jql": f"project={project_key} AND status=Done AND updated>=-14d ORDER BY updated DESC",
                "maxResults": 100,
                "fields": "summary,status,customfield_10016,assignee,priority,created,resolutiondate,labels,comment"
            })
            issues = data.get("issues", [])
            result = []
            for i in issues:
                fields = i["fields"]
                created = fields.get("created", "")
                resolved = fields.get("resolutiondate", "")
                cycle_time = None
                if created and resolved:
                    try:
                        ct = (datetime.fromisoformat(resolved[:19]) -
                              datetime.fromisoformat(created[:19])).days
                        cycle_time = max(0, ct)
                    except Exception:
                        pass
                result.append({
                    "id": i["key"],
                    "title": fields["summary"],
                    "status": (fields.get("status") or {}).get("name", ""),
                    "story_points": fields.get("customfield_10016") or 0,
                    "assignee": (fields.get("assignee") or {}).get("displayName", "Unassigned"),
                    "priority": (fields.get("priority") or {}).get("name", "Medium"),
                    "labels": fields.get("labels") or [],
                    "cycle_time_days": cycle_time,
                })
            return result
        except Exception as e:
            print(f"⚠️  Jira sprint issues: {e}")
            return []

    def get_incomplete_issues(self, project_key: str) -> list[dict]:
        """Get issues that were in progress but not completed."""
        if not all([self.url, self.email, self.token]):
            return []
        try:
            data = self._get("/rest/api/3/search/jql", {
                "jql": f"project={project_key} AND status != Done AND updated>=-14d ORDER BY priority DESC",
                "maxResults": 50,
                "fields": "summary,status,customfield_10016,assignee,priority,labels"
            })
            issues = data.get("issues", [])
            return [
                {
                    "id": i["key"],
                    "title": i["fields"]["summary"],
                    "status": (i["fields"].get("status") or {}).get("name", ""),
                    "story_points": i["fields"].get("customfield_10016") or 0,
                    "assignee": (i["fields"].get("assignee") or {}).get("displayName", "Unassigned"),
                    "priority": (i["fields"].get("priority") or {}).get("name", "Medium"),
                }
                for i in issues
            ]
        except Exception as e:
            print(f"⚠️  Jira incomplete: {e}")
            return []


# ─────────────────────────────────────────────
# LINEAR CLIENT
# ─────────────────────────────────────────────

class LinearClient:
    def __init__(self):
        self.token = os.getenv("LINEAR_API_KEY", "")
        self.endpoint = "https://api.linear.app/graphql"

    def _query(self, query: str, variables: dict = None) -> dict:
        payload = {"query": query}
        if variables:
            payload["variables"] = variables
        resp = requests.post(
            self.endpoint,
            json=payload,
            headers={"Authorization": self.token, "Content-Type": "application/json"},
            timeout=15
        )
        resp.raise_for_status()
        return resp.json()

    def get_completed_cycle_issues(self) -> list[dict]:
        """Get issues from the most recently completed cycle."""
        if not self.token:
            return []
        query = """
        query {
            cycles(filter: {completedAt: {gt: "2024-01-01T00:00:00Z"}}) {
                nodes {
                    id name completedAt
                    issues {
                        nodes {
                            id title estimate
                            state { name type }
                            assignee { name }
                            createdAt completedAt
                            labels { nodes { name } }
                        }
                    }
                }
            }
        }
        """
        try:
            resp = self._query(query)
            cycles = resp.get("data", {}).get("cycles", {}).get("nodes", [])
            if not cycles:
                return []
            # Get most recent completed cycle
            latest = sorted(cycles, key=lambda c: c.get("completedAt", ""), reverse=True)[0]
            issues = latest.get("issues", {}).get("nodes", [])
            result = []
            for i in issues:
                created = i.get("createdAt", "")
                completed = i.get("completedAt", "")
                cycle_time = None
                if created and completed:
                    try:
                        ct = (datetime.fromisoformat(completed[:19]) -
                              datetime.fromisoformat(created[:19])).days
                        cycle_time = max(0, ct)
                    except Exception:
                        pass
                state = i.get("state", {})
                result.append({
                    "id": i["id"],
                    "title": i["title"],
                    "status": state.get("name", ""),
                    "done": state.get("type") == "completed",
                    "story_points": i.get("estimate") or 0,
                    "assignee": (i.get("assignee") or {}).get("name", "Unassigned"),
                    "labels": [l["name"] for l in i.get("labels", {}).get("nodes", [])],
                    "cycle_time_days": cycle_time,
                    "cycle_name": latest.get("name", ""),
                })
            return result
        except Exception as e:
            print(f"⚠️  Linear cycle: {e}")
            return []


# ─────────────────────────────────────────────
# STATE
# ─────────────────────────────────────────────

class RetroState(TypedDict):
    # Input
    project_key: str
    sprint_name: str
    sprint_goal: str
    team_size: int

    # Sprint data
    completed_tasks: list
    incomplete_tasks: list
    total_committed_sp: int
    total_completed_sp: int
    completion_rate: float
    avg_cycle_time: float

    # Team input
    team_went_well: list
    team_went_wrong: list
    team_suggestions: list

    # Analysis
    velocity_trend: str
    root_causes: list
    patterns: list
    retro_document: str
    action_items: list

    # Planning feed-forward
    planning_insights: dict

    # Control
    needs_human: bool
    human_approved: bool
    iteration: int
    session_id: str
    audit: list


# ─────────────────────────────────────────────
# PROMPTS
# ─────────────────────────────────────────────

ANALYZE_PROMPT = """{lang_instruction}You are an experienced product manager running a sprint retrospective.

Sprint data:
- Sprint goal: {sprint_goal}
- Committed: {committed_sp} SP
- Completed: {completed_sp} SP
- Completion rate: {completion_rate}%
- Avg cycle time: {avg_cycle_time} days
- Team size: {team_size}

Completed tasks:
{completed_tasks}

Incomplete tasks:
{incomplete_tasks}

Team feedback:
- Went well: {went_well}
- Went wrong: {went_wrong}
- Suggestions: {suggestions}

Analyze the sprint and identify:
1. Velocity trend (improving/stable/declining) with reasoning
2. Root causes for incomplete tasks (not excuses — real systemic issues)
3. Patterns (what keeps happening sprint after sprint)
4. Risks for next sprint

Return JSON:
{{"velocity_trend": "stable", "velocity_reasoning": "...", "root_causes": [{{"issue": "...", "evidence": "...", "category": "process/people/technical/external"}}], "patterns": ["pattern 1", "pattern 2"], "risks_next_sprint": ["risk 1", "risk 2"], "health_score": 72}}

JSON only, no markdown."""

RETRO_DOCUMENT_PROMPT = """{lang_instruction}Write a structured sprint retrospective document.

Sprint: {sprint_name}
Goal: {sprint_goal}
Completion: {completed_sp}/{committed_sp} SP ({completion_rate}%)

Analysis results:
- Velocity trend: {velocity_trend}
- Root causes: {root_causes}
- Patterns: {patterns}

Team feedback:
- Went well: {went_well}
- Went wrong: {went_wrong}
- Suggestions: {suggestions}

Write a clear, actionable retrospective document with these sections:
1. Sprint summary (3-4 sentences, factual)
2. What went well (group similar items, add observation)
3. What didn't go well (root causes, not blame)
4. Action items (specific, with owner role and deadline "next sprint" or "this week")
5. Key insight for next planning

Return JSON:
{{"summary": "...", "went_well": [{{"item": "...", "observation": "..."}}], "went_wrong": [{{"item": "...", "root_cause": "...", "category": "process/people/technical"}}], "action_items": [{{"action": "...", "owner_role": "PM/Dev/Team", "deadline": "next sprint", "priority": "high/medium"}}], "key_insight": "..."}}

JSON only, no markdown."""

PLANNING_INSIGHTS_PROMPT = """{lang_instruction}Extract planning-relevant insights from this retrospective for the next sprint planning session.

Retrospective data:
- Sprint goal achieved: {goal_achieved}
- Completion rate: {completion_rate}%
- Root causes: {root_causes}
- Action items: {action_items}
- Key insight: {key_insight}
- Velocity trend: {velocity_trend}

Generate specific inputs for next sprint planning:
1. Velocity adjustment (should we plan for more/less SP?)
2. Process changes to reflect in planning
3. Risks to add to pre-mortem
4. Tasks that must carry over with context
5. Team capacity notes

Return JSON:
{{"velocity_adjustment": {{"factor": 0.9, "reasoning": "..."}}, "process_changes": ["change 1"], "premortem_risks": ["risk 1"], "carryover_tasks": [{{"id": "...", "context": "..."}}], "capacity_notes": "...", "confidence_level": "high/medium/low"}}

JSON only, no markdown."""


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────

def parse_json(text: str, fallback: dict) -> dict:
    try:
        raw = text.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        return json.loads(raw.strip())
    except Exception:
        return fallback

def call_model(prompt: str) -> str:
    prompt = prompt.replace("{lang_instruction}", get_language_instruction())
    response = model.invoke([
        SystemMessage(content=prompt),
        HumanMessage(content=tr("prompt_finalize")),
    ])
    return response.content

def log(state: RetroState, step: str, data: dict) -> list:
    entry = {
        "timestamp": datetime.now().isoformat(),
        "step": step,
        "data": {k: str(v)[:300] for k, v in data.items()},
    }
    label = "task" if get_language() == "en" else "шаг"
    print(f"[{step.upper()}] {label}: {step}")
    return state.get("audit", []) + [entry]


# ─────────────────────────────────────────────
# NODES
# ─────────────────────────────────────────────

def load_sprint_data(state: RetroState) -> RetroState:
    """Load completed and incomplete tasks from Jira and Linear."""
    print(f"\n{'=' * 60}")
    print("📥 " + ("Loading sprint data..." if get_language() == "en" else "Загружаю данные спринта..."))

    jira = JiraClient()
    linear = LinearClient()

    # Pick Jira project
    project_key = state.get("project_key", "")
    if not project_key:
        projects = jira.get_projects()
        if projects:
            label = "Jira projects:" if get_language() == "en" else "Проекты Jira:"
            print(f"\n{label}")
            for i, p in enumerate(projects):
                print(f"  {i+1}. {p['name']} ({p['key']})")
            skip_label = "Select number (or Enter to skip): " if get_language() == "en" else "Выбери номер (или Enter чтобы пропустить): "
            choice = input(skip_label).strip()
            if choice.isdigit() and 0 < int(choice) <= len(projects):
                project_key = projects[int(choice)-1]["key"]

    # Sprint name and goal
    sprint_prompt = "Sprint name (e.g. Sprint 2026-W15): " if get_language() == "en" else "Название спринта (например Sprint 2026-W15): "
    sprint_name = state.get("sprint_name") or input(f"\n{sprint_prompt}").strip() or "Sprint"

    goal_prompt = "Sprint goal (or Enter to skip): " if get_language() == "en" else "Цель спринта (или Enter чтобы пропустить): "
    sprint_goal = state.get("sprint_goal") or input(goal_prompt).strip() or ""

    # Load tasks
    jira_completed = jira.get_completed_sprint_issues(project_key) if project_key else []
    jira_incomplete = jira.get_incomplete_issues(project_key) if project_key else []
    linear_issues = linear.get_completed_cycle_issues()

    linear_completed = [i for i in linear_issues if i.get("done")]
    linear_incomplete = [i for i in linear_issues if not i.get("done")]

    all_completed = jira_completed + linear_completed
    all_incomplete = jira_incomplete + linear_incomplete

    if not all_completed and not all_incomplete:
        demo_label = "No tasks found. Using demo data." if get_language() == "en" else "Задач не найдено. Используем демо-данные."
        print(f"⚠️  {demo_label}")
        all_completed = DEMO_COMPLETED
        all_incomplete = DEMO_INCOMPLETE

    # Calculate metrics
    committed_sp = sum(t.get("story_points", 0) or 0 for t in all_completed + all_incomplete)
    completed_sp = sum(t.get("story_points", 0) or 0 for t in all_completed)
    completion_rate = round(completed_sp / committed_sp * 100, 1) if committed_sp > 0 else 0

    cycle_times = [t["cycle_time_days"] for t in all_completed if t.get("cycle_time_days") is not None]
    avg_ct = round(sum(cycle_times) / len(cycle_times), 1) if cycle_times else 0

    loaded_label = "Loaded" if get_language() == "en" else "Загружено"
    print(f"✅ {loaded_label}: {len(all_completed)} completed, {len(all_incomplete)} incomplete")
    print(f"   {completed_sp}/{committed_sp} SP ({completion_rate}%)")

    # Collect team input
    print(f"\n{'─' * 40}")
    feedback_label = "TEAM FEEDBACK (press Enter after each, empty line to finish)" if get_language() == "en" else "ОБРАТНАЯ СВЯЗЬ КОМАНДЫ (Enter после каждого, пустая строка для завершения)"
    print(f"💬 {feedback_label}")

    def collect_items(prompt_text: str) -> list:
        print(f"\n  {prompt_text}")
        items = []
        while True:
            item = input("  → ").strip()
            if not item:
                break
            items.append(item)
        return items

    if get_language() == "en":
        went_well = collect_items("What went well?")
        went_wrong = collect_items("What didn't go well?")
        suggestions = collect_items("What should we improve?")
    else:
        went_well = collect_items("Что прошло хорошо?")
        went_wrong = collect_items("Что пошло не так?")
        suggestions = collect_items("Что улучшить?")

    if not went_well and not went_wrong:
        if get_language() == "en":
            went_well = ["Good team collaboration", "Clear sprint goal"]
            went_wrong = ["Some tasks underestimated", "Late dependency discovered"]
            suggestions = ["Better dependency mapping in planning"]
        else:
            went_well = ["Хорошая командная работа", "Чёткая цель спринта"]
            went_wrong = ["Некоторые задачи недооценены", "Поздно обнаружена зависимость"]
            suggestions = ["Лучше маппить зависимости при планировании"]

    audit = log(state, "load_data", {
        "completed": len(all_completed),
        "incomplete": len(all_incomplete),
        "completion_rate": completion_rate,
    })

    return {
        **state,
        "project_key": project_key,
        "sprint_name": sprint_name,
        "sprint_goal": sprint_goal,
        "completed_tasks": all_completed,
        "incomplete_tasks": all_incomplete,
        "total_committed_sp": committed_sp,
        "total_completed_sp": completed_sp,
        "completion_rate": completion_rate,
        "avg_cycle_time": avg_ct,
        "team_went_well": went_well,
        "team_went_wrong": went_wrong,
        "team_suggestions": suggestions,
        "audit": audit,
    }


def analyze_sprint(state: RetroState) -> RetroState:
    """Analyze sprint data and identify root causes and patterns."""
    analyze_label = "Analyzing sprint..." if get_language() == "en" else "Анализирую спринт..."
    print(f"\n🔍 {analyze_label}")

    completed_str = json.dumps([
        {"id": t["id"], "title": t["title"], "sp": t.get("story_points", 0),
         "cycle_time": t.get("cycle_time_days"), "assignee": t.get("assignee")}
        for t in state["completed_tasks"]
    ], ensure_ascii=False)

    incomplete_str = json.dumps([
        {"id": t["id"], "title": t["title"], "sp": t.get("story_points", 0),
         "status": t.get("status"), "assignee": t.get("assignee")}
        for t in state["incomplete_tasks"]
    ], ensure_ascii=False)

    result = parse_json(
        call_model(ANALYZE_PROMPT.format(
            lang_instruction=get_language_instruction(),
            sprint_goal=state["sprint_goal"] or "Not defined",
            committed_sp=state["total_committed_sp"],
            completed_sp=state["total_completed_sp"],
            completion_rate=state["completion_rate"],
            avg_cycle_time=state["avg_cycle_time"],
            team_size=state.get("team_size", 5),
            completed_tasks=completed_str,
            incomplete_tasks=incomplete_str,
            went_well=state["team_went_well"],
            went_wrong=state["team_went_wrong"],
            suggestions=state["team_suggestions"],
        )),
        {"velocity_trend": "stable", "root_causes": [], "patterns": [], "health_score": 50}
    )

    trend = result.get("velocity_trend", "stable")
    health = result.get("health_score", 50)
    root_causes = result.get("root_causes", [])
    patterns = result.get("patterns", [])

    trend_label = "Velocity trend" if get_language() == "en" else "Тренд velocity"
    health_label = "Health score" if get_language() == "en" else "Здоровье команды"
    causes_label = "Root causes" if get_language() == "en" else "Корневые причины"

    print(f"   📊 {trend_label}: {trend} | {health_label}: {health}/100")
    print(f"   🔍 {causes_label}: {len(root_causes)}")
    for rc in root_causes[:3]:
        print(f"      [{rc.get('category', '?').upper()}] {rc.get('issue', '')}")

    audit = log(state, "analyze", {
        "velocity_trend": trend,
        "health_score": health,
        "root_causes_count": len(root_causes),
    })

    return {
        **state,
        "velocity_trend": trend,
        "root_causes": root_causes,
        "patterns": patterns,
        "audit": audit,
    }


def write_retro_document(state: RetroState) -> RetroState:
    """Write the retrospective document."""
    write_label = "Writing retrospective document..." if get_language() == "en" else "Пишу документ ретроспективы..."
    print(f"\n✍️  {write_label}")

    result = parse_json(
        call_model(RETRO_DOCUMENT_PROMPT.format(
            lang_instruction=get_language_instruction(),
            sprint_name=state["sprint_name"],
            sprint_goal=state["sprint_goal"] or "Not defined",
            committed_sp=state["total_committed_sp"],
            completed_sp=state["total_completed_sp"],
            completion_rate=state["completion_rate"],
            velocity_trend=state["velocity_trend"],
            root_causes=json.dumps(state["root_causes"], ensure_ascii=False),
            patterns=state["patterns"],
            went_well=state["team_went_well"],
            went_wrong=state["team_went_wrong"],
            suggestions=state["team_suggestions"],
        )),
        {"summary": "", "went_well": [], "went_wrong": [], "action_items": [], "key_insight": ""}
    )

    action_items = result.get("action_items", [])
    key_insight = result.get("key_insight", "")

    items_label = "Action items" if get_language() == "en" else "Пунктов действий"
    insight_label = "Key insight" if get_language() == "en" else "Ключевой инсайт"

    print(f"   ✅ {items_label}: {len(action_items)}")
    print(f"   💡 {insight_label}: {key_insight[:80]}")

    audit = log(state, "write_document", {
        "action_items": len(action_items),
        "key_insight": key_insight[:100],
    })

    return {
        **state,
        "retro_document": json.dumps(result, ensure_ascii=False),
        "action_items": action_items,
        "audit": audit,
    }


def generate_planning_insights(state: RetroState) -> RetroState:
    """Generate insights to feed into next sprint planning."""
    insights_label = "Generating planning insights..." if get_language() == "en" else "Генерирую инсайты для следующего планирования..."
    print(f"\n🔮 {insights_label}")

    retro_data = parse_json(state.get("retro_document", "{}"), {})
    goal_achieved = state["completion_rate"] >= 80

    result = parse_json(
        call_model(PLANNING_INSIGHTS_PROMPT.format(
            lang_instruction=get_language_instruction(),
            goal_achieved=goal_achieved,
            completion_rate=state["completion_rate"],
            root_causes=json.dumps(state["root_causes"], ensure_ascii=False),
            action_items=json.dumps(state["action_items"], ensure_ascii=False),
            key_insight=retro_data.get("key_insight", ""),
            velocity_trend=state["velocity_trend"],
        )),
        {"velocity_adjustment": {"factor": 1.0, "reasoning": ""}, "process_changes": [],
         "premortem_risks": [], "carryover_tasks": [], "capacity_notes": "", "confidence_level": "medium"}
    )

    factor = result.get("velocity_adjustment", {}).get("factor", 1.0)
    adj_label = "Velocity adjustment" if get_language() == "en" else "Корректировка velocity"
    print(f"   📊 {adj_label}: ×{factor}")

    audit = log(state, "planning_insights", {
        "velocity_factor": factor,
        "risks_count": len(result.get("premortem_risks", [])),
    })

    return {
        **state,
        "planning_insights": result,
        "needs_human": True,
        "audit": audit,
    }


def human_checkpoint(state: RetroState) -> RetroState:
    """Show the retrospective and ask for approval."""
    retro_data = parse_json(state.get("retro_document", "{}"), {})
    insights = state.get("planning_insights", {})

    print(f"\n{'=' * 60}")
    header = "RETROSPECTIVE — REQUIRES APPROVAL" if get_language() == "en" else "РЕТРОСПЕКТИВА — ТРЕБУЕТ ПОДТВЕРЖДЕНИЯ"
    print(f"✋ {header}")
    print(f"{'=' * 60}")

    # Summary
    summary_label = "SUMMARY" if get_language() == "en" else "ИТОГ"
    print(f"\n📊 {summary_label}:")
    print(f"   {state['sprint_name']} | {state['total_completed_sp']}/{state['total_committed_sp']} SP ({state['completion_rate']}%)")
    trend_label = "Velocity" if get_language() == "en" else "Velocity"
    print(f"   {trend_label}: {state['velocity_trend']} | Avg cycle time: {state['avg_cycle_time']} days")

    # Went well
    well_label = "WENT WELL" if get_language() == "en" else "ХОРОШО"
    print(f"\n✅ {well_label}:")
    for item in retro_data.get("went_well", [])[:4]:
        print(f"   • {item.get('item', '')} — {item.get('observation', '')}")

    # Went wrong
    wrong_label = "DIDN'T GO WELL" if get_language() == "en" else "ПЛОХО"
    print(f"\n❌ {wrong_label}:")
    for item in retro_data.get("went_wrong", [])[:4]:
        print(f"   • {item.get('item', '')} [{item.get('category', '')}]")
        print(f"     → {item.get('root_cause', '')}")

    # Action items
    actions_label = "ACTION ITEMS" if get_language() == "en" else "ДЕЙСТВИЯ"
    print(f"\n🎯 {actions_label}:")
    for action in state["action_items"][:5]:
        priority = action.get("priority", "medium").upper()
        owner = action.get("owner_role", "Team")
        deadline = action.get("deadline", "next sprint")
        print(f"   [{priority}] {action.get('action', '')} — {owner}, {deadline}")

    # Planning feed-forward
    feed_label = "FEED INTO NEXT PLANNING" if get_language() == "en" else "ДЛЯ СЛЕДУЮЩЕГО ПЛАНИРОВАНИЯ"
    print(f"\n🔮 {feed_label}:")
    factor = insights.get("velocity_adjustment", {}).get("factor", 1.0)
    reasoning = insights.get("velocity_adjustment", {}).get("reasoning", "")
    adj_label = "Velocity adjustment" if get_language() == "en" else "Корректировка velocity"
    print(f"   {adj_label}: ×{factor} — {reasoning[:60]}")
    for risk in insights.get("premortem_risks", [])[:3]:
        print(f"   ⚠️  {risk}")
    if retro_data.get("key_insight"):
        insight_label = "Key insight" if get_language() == "en" else "Ключевой инсайт"
        print(f"\n💡 {insight_label}: {retro_data['key_insight']}")

    print(f"\n{'=' * 60}")
    options = "y — approve | n — revise" if get_language() == "en" else "y — утвердить | n — доработать"
    print(options)
    choice = input(f"\n{'Your choice' if get_language() == 'en' else 'Твой выбор'}: ").strip().lower()

    audit = log(state, "human_checkpoint", {"choice": choice})

    if choice == "y":
        return {**state, "human_approved": True, "needs_human": False, "audit": audit}
    else:
        feedback = input(f"{'What to change?' if get_language() == 'en' else 'Что изменить?'} → ").strip()
        return {
            **state,
            "human_approved": False,
            "needs_human": False,
            "iteration": state.get("iteration", 0) + 1,
            "team_suggestions": state["team_suggestions"] + ([feedback] if feedback else []),
            "audit": audit,
        }


def finalize(state: RetroState) -> RetroState:
    """Save retrospective report and planning insights."""
    sid = state["session_id"]
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")

    retro_data = parse_json(state.get("retro_document", "{}"), {})
    insights = state.get("planning_insights", {})

    # Build markdown report
    if get_language() == "en":
        report = f"""# Sprint Retrospective: {state['sprint_name']}
Date: {datetime.now().strftime('%Y-%m-%d %H:%M')}
Session: {sid}

---

## Summary

{retro_data.get('summary', '—')}

| Metric | Value |
|--------|-------|
| Committed | {state['total_committed_sp']} SP |
| Completed | {state['total_completed_sp']} SP |
| Completion rate | {state['completion_rate']}% |
| Avg cycle time | {state['avg_cycle_time']} days |
| Velocity trend | {state['velocity_trend']} |

---

## What went well

"""
        for item in retro_data.get("went_well", []):
            report += f"- **{item.get('item', '')}** — {item.get('observation', '')}\n"

        report += "\n## What didn't go well\n\n"
        for item in retro_data.get("went_wrong", []):
            report += f"- **{item.get('item', '')}** [{item.get('category', '')}]\n"
            report += f"  Root cause: {item.get('root_cause', '')}\n"

        report += "\n## Action items\n\n"
        for action in state["action_items"]:
            report += f"- [{action.get('priority', 'medium').upper()}] {action.get('action', '')} — {action.get('owner_role', 'Team')}, {action.get('deadline', 'next sprint')}\n"

        report += f"\n## Key insight\n\n{retro_data.get('key_insight', '—')}\n"

        report += "\n---\n\n## Feed into next planning\n\n"
        factor = insights.get("velocity_adjustment", {}).get("factor", 1.0)
        reasoning = insights.get("velocity_adjustment", {}).get("reasoning", "")
        report += f"**Velocity adjustment:** ×{factor} — {reasoning}\n\n"
        if insights.get("premortem_risks"):
            report += "**Risks for pre-mortem:**\n"
            for risk in insights["premortem_risks"]:
                report += f"- {risk}\n"
        if insights.get("process_changes"):
            report += "\n**Process changes:**\n"
            for change in insights["process_changes"]:
                report += f"- {change}\n"
        if insights.get("capacity_notes"):
            report += f"\n**Capacity notes:** {insights['capacity_notes']}\n"
    else:
        report = f"""# Ретроспектива спринта: {state['sprint_name']}
Дата: {datetime.now().strftime('%Y-%m-%d %H:%M')}
Сессия: {sid}

---

## Итог

{retro_data.get('summary', '—')}

| Метрика | Значение |
|---------|---------|
| Запланировано | {state['total_committed_sp']} SP |
| Выполнено | {state['total_completed_sp']} SP |
| Процент завершения | {state['completion_rate']}% |
| Среднее время цикла | {state['avg_cycle_time']} дней |
| Тренд velocity | {state['velocity_trend']} |

---

## Что прошло хорошо

"""
        for item in retro_data.get("went_well", []):
            report += f"- **{item.get('item', '')}** — {item.get('observation', '')}\n"

        report += "\n## Что пошло не так\n\n"
        for item in retro_data.get("went_wrong", []):
            report += f"- **{item.get('item', '')}** [{item.get('category', '')}]\n"
            report += f"  Корневая причина: {item.get('root_cause', '')}\n"

        report += "\n## Пункты действий\n\n"
        for action in state["action_items"]:
            report += f"- [{action.get('priority', 'medium').upper()}] {action.get('action', '')} — {action.get('owner_role', 'Team')}, {action.get('deadline', 'следующий спринт')}\n"

        report += f"\n## Ключевой инсайт\n\n{retro_data.get('key_insight', '—')}\n"

        report += "\n---\n\n## Для следующего планирования\n\n"
        factor = insights.get("velocity_adjustment", {}).get("factor", 1.0)
        reasoning = insights.get("velocity_adjustment", {}).get("reasoning", "")
        report += f"**Корректировка velocity:** ×{factor} — {reasoning}\n\n"
        if insights.get("premortem_risks"):
            report += "**Риски для pre-mortem:**\n"
            for risk in insights["premortem_risks"]:
                report += f"- {risk}\n"
        if insights.get("process_changes"):
            report += "\n**Изменения процесса:**\n"
            for change in insights["process_changes"]:
                report += f"- {change}\n"
        if insights.get("capacity_notes"):
            report += f"\n**Заметки по capacity:** {insights['capacity_notes']}\n"

    # Save files
    report_file = f"retro_report_{sid}_{ts}.md"
    audit_file = f"retro_audit_{sid}_{ts}.json"
    insights_file = f"retro_planning_insights_{sid}_{ts}.json"

    Path(report_file).write_text(report, encoding="utf-8")
    Path(audit_file).write_text(
        json.dumps(state.get("audit", []), ensure_ascii=False, indent=2),
        encoding="utf-8"
    )
    Path(insights_file).write_text(
        json.dumps(insights, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    print(f"\n{'=' * 60}")
    if get_language() == "en":
        print(f"✅ Retrospective complete!")
        print(f"   {len(state['action_items'])} action items | {state['completion_rate']}% completion | {state['velocity_trend']} velocity")
        print(f"📄 Report: {report_file}")
        print(f"🔮 Planning insights: {insights_file}")
        print(f"📋 Audit: {audit_file}")
    else:
        print(f"✅ Retrospective complete!" if get_language() == "en" else "✅ Ретроспектива завершена!")
        print(f"   {len(state['action_items'])} action items | {state['completion_rate']}% completion | {state['velocity_trend']} velocity" if get_language() == "en" else f"   {len(state['action_items'])} пунктов действий | {state['completion_rate']}% завершено | {state['velocity_trend']} velocity")
        print(f"📄 {'Report' if get_language() == 'en' else 'Отчёт'}: {report_file}")
        print(f"🔮 {'Planning insights' if get_language() == 'en' else 'Инсайты для планирования'}: {insights_file}")
        print(f"📋 Audit: {audit_file}")

    audit = log(state, "finalize", {"report": report_file})
    return {**state, "human_approved": True, "audit": audit}


# ─────────────────────────────────────────────
# DEMO DATA
# ─────────────────────────────────────────────

DEMO_COMPLETED = [
    {"id": "DEMO-1", "title": "Transaction input screen redesign", "status": "Done",
     "story_points": 8, "assignee": "Alex", "cycle_time_days": 6, "labels": []},
    {"id": "DEMO-2", "title": "Tinkoff bank integration", "status": "Done",
     "story_points": 5, "assignee": "Maria", "cycle_time_days": 4, "labels": []},
    {"id": "DEMO-3", "title": "Custom categories", "status": "Done",
     "story_points": 3, "assignee": "Ivan", "cycle_time_days": 3, "labels": []},
    {"id": "DEMO-4", "title": "Analytics module refactoring", "status": "Done",
     "story_points": 3, "assignee": "Alex", "cycle_time_days": 2, "labels": ["tech-debt"]},
]

DEMO_INCOMPLETE = [
    {"id": "DEMO-5", "title": "Push notifications", "status": "In Progress",
     "story_points": 5, "assignee": "Maria"},
    {"id": "DEMO-6", "title": "OCR receipt scanning", "status": "Todo",
     "story_points": 5, "assignee": "Ivan"},
]


# ─────────────────────────────────────────────
# ROUTERS
# ─────────────────────────────────────────────

def after_human(state: RetroState) -> Literal["finalize", "write_retro_document"]:
    if state.get("human_approved"):
        return "finalize"
    return "write_retro_document"


# ─────────────────────────────────────────────
# GRAPH
# ─────────────────────────────────────────────

def build_graph(db_path: str = "retro.db"):
    graph = StateGraph(RetroState)

    graph.add_node("load_sprint_data", load_sprint_data)
    graph.add_node("analyze_sprint", analyze_sprint)
    graph.add_node("write_retro_document", write_retro_document)
    graph.add_node("generate_planning_insights", generate_planning_insights)
    graph.add_node("human_checkpoint", human_checkpoint)
    graph.add_node("finalize", finalize)

    graph.set_entry_point("load_sprint_data")
    graph.add_edge("load_sprint_data", "analyze_sprint")
    graph.add_edge("analyze_sprint", "write_retro_document")
    graph.add_edge("write_retro_document", "generate_planning_insights")
    graph.add_edge("generate_planning_insights", "human_checkpoint")

    graph.add_conditional_edges("human_checkpoint", after_human, {
        "finalize": "finalize",
        "write_retro_document": "write_retro_document",
    })

    graph.add_edge("finalize", END)

    conn = sqlite3.connect(db_path, check_same_thread=False)
    return graph.compile(checkpointer=SqliteSaver(conn))


# ─────────────────────────────────────────────
# RUN
# ─────────────────────────────────────────────

def run_retro(
    project_key: str = "",
    sprint_name: str = "",
    sprint_goal: str = "",
    team_size: int = 8,
    session_id: str = None,
    resume: bool = False,
):
    sid = session_id or datetime.now().strftime("%Y%m%d_%H%M%S")
    app = build_graph()
    config = {"configurable": {"thread_id": sid}}

    if resume:
        label = "Resuming session" if get_language() == "en" else "Продолжаю сессию"
        print(f"\n▶️  {label} {sid}...")
        final_state = app.invoke(None, config=config)
    else:
        agent_label = "Retrospective Agent" if get_language() == "en" else "Retrospective агент"
        session_label = "Session" if get_language() == "en" else "Сессия"
        print(f"\n🚀 {agent_label} | {session_label}: {sid}")
        initial = RetroState(
            project_key=project_key,
            sprint_name=sprint_name,
            sprint_goal=sprint_goal,
            team_size=team_size,
            completed_tasks=[],
            incomplete_tasks=[],
            total_committed_sp=0,
            total_completed_sp=0,
            completion_rate=0.0,
            avg_cycle_time=0.0,
            team_went_well=[],
            team_went_wrong=[],
            team_suggestions=[],
            velocity_trend="",
            root_causes=[],
            patterns=[],
            retro_document="",
            action_items=[],
            planning_insights={},
            needs_human=False,
            human_approved=False,
            iteration=0,
            session_id=sid,
            audit=[],
        )
        final_state = app.invoke(initial, config=config)

    sid_label = "Session ID" if get_language() == "en" else "Session ID"
    print(f"\n💾 {sid_label}: {sid}")
    return final_state, sid


if __name__ == "__main__":
    run_retro()
