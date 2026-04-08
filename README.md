# 🔄 Retrospective Agent

AI-powered sprint retrospective agent built with LangGraph + Claude. Loads sprint data from Jira and Linear, analyzes root causes, writes a structured retrospective document, and generates planning insights for the next sprint.

## What it does

1. **Load sprint data** — pulls completed and incomplete tasks from Jira and Linear, calculates completion rate and avg cycle time
2. **Collect team feedback** — asks what went well, what didn't, what to improve
3. **Analyze sprint** — finds root causes (not excuses), identifies recurring patterns, scores team health
4. **Write retrospective** — structured document with went well / went wrong / action items with owners
5. **Generate planning insights** — velocity adjustment factor, risks for pre-mortem, process changes for next sprint
6. **Human checkpoint** — shows full retrospective, you approve or revise

## How it works

```
Load tasks from Jira + Linear
        ↓
Collect team feedback (CLI)
        ↓
Analyze → root causes, patterns, health score
        ↓
Write retrospective document
        ↓
Generate planning insights for next sprint
        ↓
Human checkpoint → approve or revise
        ↓
Save report + planning insights JSON
```

## Quick start

```bash
# 1. Clone
git clone https://github.com/artemsanisimow-ux/retro-agent.git
cd retro-agent

# 2. Virtual environment
python3 -m venv venv
source venv/bin/activate

# 3. Dependencies
pip install langgraph langchain-anthropic langgraph-checkpoint-sqlite python-dotenv requests

# 4. Create .env
touch .env
```

Add to `.env`:

```
ANTHROPIC_API_KEY=sk-ant-...
JIRA_URL=yourcompany.atlassian.net
JIRA_EMAIL=your@email.com
JIRA_API_TOKEN=...
LINEAR_API_KEY=lin_api_...
LANGUAGE=en
```

```bash
# 5. Run
python3 retro_agent.py --lang en
```

## Language support

```bash
python3 retro_agent.py --lang en  # English
python3 retro_agent.py --lang ru  # Russian
```

Priority: `--lang` flag → `LANGUAGE` in `.env` → default `ru`

## Output

Three files saved after each session:

- `retro_report_SESSION_TIMESTAMP.md` — full retrospective with summary, went well, went wrong, action items, key insight
- `retro_planning_insights_SESSION_TIMESTAMP.json` — velocity adjustment, pre-mortem risks, process changes, carryover tasks — ready to feed into next sprint planning
- `retro_audit_SESSION_TIMESTAMP.json` — step-by-step log with timestamps

## Part of a larger system

| Agent | Repo | Description |
|-------|------|-------------|
| Discovery | [discovery-agent](https://github.com/artemsanisimow-ux/discovery-agent) | Raw data → insights → hypotheses |
| Grooming | [grooming-agent](https://github.com/artemsanisimow-ux/grooming-agent) | Jira + Linear → estimate → acceptance criteria |
| Planning | [planning-agent](https://github.com/artemsanisimow-ux/planning-agent) | Monte Carlo → sprint plan → publish to Jira + Linear |
| Retrospective | this repo | Sprint analysis → action items → planning insights |
