"""
JARVIS MISSION + BUSINESS COMMAND CENTER
Durable goals, business opportunities, and domain learning packs.
"""

from __future__ import annotations

import json
import re
from datetime import datetime

from memory.memory import get_connection


def _ensure_tables() -> None:
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS missions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            objective TEXT,
            category TEXT DEFAULT 'general',
            status TEXT DEFAULT 'active',
            priority INTEGER DEFAULT 3,
            next_action TEXT,
            notes TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS mission_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mission_id INTEGER,
            title TEXT NOT NULL,
            status TEXT DEFAULT 'open',
            due_at TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            completed_at TEXT,
            FOREIGN KEY(mission_id) REFERENCES missions(id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS business_opportunities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            domain TEXT DEFAULT 'general',
            score INTEGER DEFAULT 0,
            status TEXT DEFAULT 'watching',
            next_action TEXT,
            notes TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS domain_packs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain TEXT UNIQUE NOT NULL,
            status TEXT DEFAULT 'learning',
            summary TEXT,
            glossary TEXT,
            playbook TEXT,
            next_actions TEXT,
            source_notes TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS action_proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            rationale TEXT,
            command TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT (datetime('now')),
            decided_at TEXT
        )
    """)
    conn.commit()
    conn.close()


class MissionManager:
    def __init__(self, research=None):
        _ensure_tables()
        self.research = research

    def create_mission(self, title: str, objective: str = "",
                       category: str = "general") -> dict:
        next_action = self._default_next_action(title, objective)
        conn = get_connection()
        cur = conn.execute("""
            INSERT INTO missions (title, objective, category, next_action, updated_at)
            VALUES (?, ?, ?, ?, ?)
        """, (title.strip(), objective.strip(), category, next_action, datetime.now().isoformat()))
        mission_id = cur.lastrowid
        starter_tasks = self._starter_tasks(title, category)
        for task in starter_tasks:
            conn.execute(
                "INSERT INTO mission_tasks (mission_id, title) VALUES (?, ?)",
                (mission_id, task),
            )
        conn.commit()
        conn.close()
        return {
            "id": mission_id,
            "title": title.strip(),
            "objective": objective.strip(),
            "category": category,
            "next_action": next_action,
            "tasks": starter_tasks,
        }

    def learn_domain(self, domain: str) -> dict:
        domain = domain.strip(" .")
        source_notes = ""
        if self.research:
            try:
                source_notes = self.research.search(
                    f"{domain} beginner guide risks playbook business opportunities"
                )[:5000]
            except Exception as e:
                source_notes = f"Research fetch failed: {e}"

        pack = self._build_domain_pack(domain, source_notes)
        summary = pack["summary"]
        glossary = json.dumps(pack["glossary"])
        playbook = json.dumps(pack["playbook"])
        next_actions = json.dumps(pack["next_actions"])

        conn = get_connection()
        conn.execute("""
            INSERT INTO domain_packs
                (domain, status, summary, glossary, playbook, next_actions, source_notes, updated_at)
            VALUES (?, 'learning', ?, ?, ?, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
                status = 'learning',
                summary = excluded.summary,
                glossary = excluded.glossary,
                playbook = excluded.playbook,
                next_actions = excluded.next_actions,
                source_notes = excluded.source_notes,
                updated_at = excluded.updated_at
        """, (
            domain, summary, glossary, playbook, next_actions,
            source_notes, datetime.now().isoformat(),
        ))
        conn.commit()
        conn.close()

        mission = self.create_mission(
            f"Learn {domain}",
            f"Build a working knowledge base and 30-day experiment plan for {domain}.",
            "learning",
        )
        proposal = self.create_proposal(
            f"Build {domain} 30-day experiment",
            (
                f"Jarvis has a first-pass learning pack for {domain}. The next useful "
                "step is to turn it into a concrete experiment with tasks and validation."
            ),
            f"new mission 30-day {domain} experiment",
        )
        return {
            "domain": domain,
            "summary": summary,
            "glossary": pack["glossary"],
            "playbook": pack["playbook"],
            "next_actions": pack["next_actions"],
            "mission": mission,
            "proposal": proposal,
        }

    def add_opportunity(self, title: str, domain: str = "general",
                        score: int = 0, next_action: str = "",
                        notes: str = "") -> dict:
        conn = get_connection()
        cur = conn.execute("""
            INSERT INTO business_opportunities
                (title, domain, score, next_action, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            title.strip(), domain.strip() or "general",
            max(0, min(100, int(score or 0))),
            next_action.strip(), notes.strip(), datetime.now().isoformat(),
        ))
        conn.commit()
        conn.close()
        return {"id": cur.lastrowid, "title": title, "domain": domain, "score": score}

    def dashboard(self) -> dict:
        conn = get_connection()
        missions = [dict(r) for r in conn.execute("""
            SELECT id, title, objective, category, status, priority, next_action, updated_at
            FROM missions
            WHERE status != 'archived'
            ORDER BY status = 'active' DESC, priority ASC, updated_at DESC
            LIMIT 6
        """).fetchall()]
        tasks = [dict(r) for r in conn.execute("""
            SELECT t.id, t.mission_id, t.title, t.status, m.title AS mission
            FROM mission_tasks t
            LEFT JOIN missions m ON m.id = t.mission_id
            WHERE t.status = 'open'
            ORDER BY t.created_at DESC
            LIMIT 8
        """).fetchall()]
        opportunities = [dict(r) for r in conn.execute("""
            SELECT id, title, domain, score, status, next_action
            FROM business_opportunities
            ORDER BY score DESC, updated_at DESC
            LIMIT 5
        """).fetchall()]
        domains = [dict(r) for r in conn.execute("""
            SELECT domain, status, summary, updated_at
            FROM domain_packs
            ORDER BY updated_at DESC
            LIMIT 5
        """).fetchall()]
        proposals = [dict(r) for r in conn.execute("""
            SELECT id, title, rationale, command, status, created_at
            FROM action_proposals
            WHERE status = 'pending'
            ORDER BY created_at DESC
            LIMIT 5
        """).fetchall()]
        conn.close()
        next_move = self._next_move(missions, tasks, opportunities, domains)
        selected_mission = self.mission_detail(missions[0]["id"]) if missions else None
        return {
            "missions": missions,
            "tasks": tasks,
            "opportunities": opportunities,
            "domains": domains,
            "proposals": proposals,
            "selected_mission": selected_mission,
            "next_move": next_move,
        }

    def summary_text(self) -> str:
        d = self.dashboard()
        lines = ["Business command center online."]
        lines.append(f"Active missions: {len(d['missions'])}. Open tasks: {len(d['tasks'])}.")
        if d["next_move"]:
            lines.append(f"Highest-leverage next move: {d['next_move']}")
        if d["missions"]:
            lines.append("Top missions:")
            for m in d["missions"][:3]:
                lines.append(f"- {m['title']}: {m.get('next_action') or 'define next action'}")
        if d["proposals"]:
            lines.append(f"Pending proposal: {d['proposals'][0]['title']}. Say approve proposal {d['proposals'][0]['id']} to run it.")
        return "\n".join(lines)

    def operator_briefing(self) -> str:
        d = self.dashboard()
        lines = ["Operator briefing."]
        lines.append(f"Active missions: {len(d['missions'])}. Open tasks: {len(d['tasks'])}. Pending proposals: {len(d['proposals'])}.")
        lines.append(f"Today’s highest-leverage move: {d['next_move']}")
        if d["selected_mission"]:
            m = d["selected_mission"]["mission"]
            lines.append(f"Primary mission: {m['title']}.")
            if m.get("objective"):
                lines.append(f"Objective: {m['objective']}")
            if d["selected_mission"]["tasks"]:
                lines.append("Next mission tasks:")
                for t in d["selected_mission"]["tasks"][:3]:
                    lines.append(f"- {t['title']}")
        if d["domains"]:
            lines.append("Learning domains active: " + ", ".join(x["domain"] for x in d["domains"][:3]) + ".")
        if not d["missions"]:
            lines.append("Recommended start: create one mission tied to a money-making experiment.")
        return "\n".join(lines)

    def daily_money_move(self) -> str:
        d = self.dashboard()
        if d["opportunities"]:
            opp = d["opportunities"][0]
            return opp.get("next_action") or f"Validate {opp['title']} with one concrete demand signal."
        if d["tasks"]:
            return d["tasks"][0]["title"]
        if d["domains"]:
            return f"Turn {d['domains'][0]['domain']} into one cheap 7-day validation experiment."
        if d["missions"]:
            return d["missions"][0].get("next_action") or f"Define the next action for {d['missions'][0]['title']}."
        return "Create one mission for a small money-making experiment, then define a 7-day validation plan."

    def mission_detail(self, mission_id_or_title) -> dict | None:
        conn = get_connection()
        if isinstance(mission_id_or_title, int) or str(mission_id_or_title).isdigit():
            row = conn.execute(
                "SELECT * FROM missions WHERE id = ?",
                (int(mission_id_or_title),),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM missions WHERE title = ? COLLATE NOCASE",
                (str(mission_id_or_title),),
            ).fetchone()
        if not row:
            conn.close()
            return None
        mission = dict(row)
        tasks = [dict(r) for r in conn.execute("""
            SELECT id, title, status, due_at, created_at, completed_at
            FROM mission_tasks
            WHERE mission_id = ?
            ORDER BY status = 'open' DESC, created_at ASC
        """, (mission["id"],)).fetchall()]
        conn.close()
        return {"mission": mission, "tasks": tasks}

    def create_proposal(self, title: str, rationale: str, command: str) -> dict:
        conn = get_connection()
        cur = conn.execute("""
            INSERT INTO action_proposals (title, rationale, command)
            VALUES (?, ?, ?)
        """, (title.strip(), rationale.strip(), command.strip()))
        conn.commit()
        conn.close()
        return {
            "id": cur.lastrowid,
            "title": title.strip(),
            "rationale": rationale.strip(),
            "command": command.strip(),
            "status": "pending",
        }

    def approve_proposal(self, proposal_id: int) -> str:
        conn = get_connection()
        row = conn.execute(
            "SELECT * FROM action_proposals WHERE id = ? AND status = 'pending'",
            (proposal_id,),
        ).fetchone()
        if not row:
            conn.close()
            return f"No pending proposal {proposal_id}."
        proposal = dict(row)
        conn.execute(
            "UPDATE action_proposals SET status = 'approved', decided_at = ? WHERE id = ?",
            (datetime.now().isoformat(), proposal_id),
        )
        conn.commit()
        conn.close()
        result = route_mission_command(proposal["command"], self)
        return f"Approved proposal {proposal_id}: {proposal['title']}.\n{result or 'Proposal marked approved.'}"

    def reject_proposal(self, proposal_id: int) -> str:
        conn = get_connection()
        cur = conn.execute(
            "UPDATE action_proposals SET status = 'rejected', decided_at = ? WHERE id = ? AND status = 'pending'",
            (datetime.now().isoformat(), proposal_id),
        )
        conn.commit()
        conn.close()
        if cur.rowcount:
            return f"Rejected proposal {proposal_id}."
        return f"No pending proposal {proposal_id}."

    def _build_domain_pack(self, domain: str, source_notes: str) -> dict:
        try:
            from core.api_client import call_model
            from config.config import MODEL_SIMPLE

            prompt = f"""
Build a practical learning pack for this domain: {domain}

Research notes:
{source_notes[:3500]}

Return compact JSON with keys:
summary: string
glossary: array of 8 concise terms
playbook: array of 6 action steps
next_actions: array of 4 concrete next actions
Do not include markdown.
"""
            resp = call_model(
                messages=[{"role": "user", "content": prompt}],
                system="Return only valid JSON. Be practical and business-minded.",
                model=MODEL_SIMPLE,
                max_tokens=900,
            )
            raw = next((b.text for b in resp.content if hasattr(b, "text")), "")
            match = re.search(r'\{[\s\S]*\}', raw)
            if match:
                parsed = json.loads(match.group())
                if all(k in parsed for k in ("summary", "glossary", "playbook", "next_actions")):
                    return parsed
        except Exception as e:
            print(f"[MissionManager] Domain pack fallback for {domain}: {e}")

        return {
            "summary": (
                f"{domain} is now a Jarvis learning domain. First pass: map how "
                "people make money in it, required skills/tools, risks, startup "
                "costs, and the fastest validation path."
            ),
            "glossary": [
                "business model", "customer", "distribution", "margin",
                "validation", "operations", "risk", "time-to-feedback",
            ],
            "playbook": [
                "Map the domain and common ways people make money in it.",
                "Identify beginner traps, legal/compliance risk, and capital needs.",
                "Find 5 possible experiments that can be tested cheaply.",
                "Score each experiment by upside, difficulty, time-to-feedback, and risk.",
                "Choose one small test with a clear success metric.",
                "Turn the test into a 30-day mission with daily next actions.",
            ],
            "next_actions": [
                f"Build a deeper research brief for {domain}.",
                "Create a glossary and checklist.",
                "Find 5 testable opportunities.",
                "Pick one low-risk 30-day experiment.",
            ],
        }

    def _next_move(self, missions: list[dict], tasks: list[dict],
                   opportunities: list[dict], domains: list[dict]) -> str:
        if tasks:
            return tasks[0]["title"]
        if opportunities:
            return opportunities[0].get("next_action") or f"Validate {opportunities[0]['title']}"
        if domains:
            return f"Continue learning {domains[0]['domain']} and produce a 30-day experiment."
        if missions:
            return missions[0].get("next_action") or f"Clarify next step for {missions[0]['title']}"
        return "Create the first mission: pick a money-making experiment to validate."

    def _starter_tasks(self, title: str, category: str) -> list[str]:
        if category == "learning":
            return [
                f"Map the basics of {title.replace('Learn ', '')}",
                "List common beginner traps",
                "Find 5 cheap experiments",
                "Choose one 30-day test",
            ]
        if category == "business":
            return [
                "Define target customer and pain point",
                "Estimate upside, costs, and time-to-feedback",
                "Pick the smallest validation step",
            ]
        return [
            "Clarify desired outcome",
            "Define success metric",
            "Choose next concrete action",
        ]

    def _default_next_action(self, title: str, objective: str) -> str:
        text = f"{title} {objective}".lower()
        if any(p in text for p in ["money", "business", "revenue", "income"]):
            return "Pick one small experiment and define a 7-day validation plan."
        if "learn" in text:
            return "Build the first research brief and glossary."
        return "Define the first measurable milestone."


def _strip_prefix(command: str, prefixes: list[str]) -> str:
    lower = command.lower()
    for prefix in prefixes:
        if lower.startswith(prefix):
            return command[len(prefix):].strip(" :.-")
    return command.strip()


def route_mission_command(command: str, manager: MissionManager) -> str | None:
    lower = command.lower().strip()

    if "operator briefing" in lower or "daily operator" in lower:
        return manager.operator_briefing()

    if "daily money move" in lower or "money move" in lower:
        return "Daily money move: " + manager.daily_money_move()

    proposal_match = re.search(r'\b(approve|reject|decline)\s+proposal\s+(\d+)\b', lower)
    if proposal_match:
        proposal_id = int(proposal_match.group(2))
        if proposal_match.group(1) == "approve":
            return manager.approve_proposal(proposal_id)
        return manager.reject_proposal(proposal_id)

    detail_match = re.search(r'\b(?:mission detail|show mission)\s+(.+)$', command, flags=re.IGNORECASE)
    if detail_match:
        key = detail_match.group(1).strip()
        detail = manager.mission_detail(key)
        if not detail:
            return f"No mission found for {key}."
        mission = detail["mission"]
        lines = [f"Mission: {mission['title']}"]
        if mission.get("objective"):
            lines.append(f"Objective: {mission['objective']}")
        if mission.get("next_action"):
            lines.append(f"Next action: {mission['next_action']}")
        if detail["tasks"]:
            lines.append("Tasks:")
            for t in detail["tasks"][:6]:
                lines.append(f"- [{t['status']}] {t['title']}")
        return "\n".join(lines)

    if any(p in lower for p in [
        "business command center", "business mode", "money mode",
        "mission control", "mission mode",
    ]):
        return manager.summary_text()

    if any(p in lower for p in [
        "what are my missions", "show missions", "list missions",
        "business status", "mission status", "next move", "proposals",
    ]):
        return manager.summary_text()

    learn_match = re.search(
        r'\b(?:learn|study|research and learn)\s+(?:about\s+)?(.+)$',
        command,
        flags=re.IGNORECASE,
    )
    if learn_match and len(learn_match.group(1).strip()) >= 3:
        domain = learn_match.group(1).strip()
        result = manager.learn_domain(domain)
        actions = "\n".join(f"- {a}" for a in result["next_actions"])
        return (
            f"Learning domain created: {result['domain']}.\n"
            f"{result['summary']}\n\nNext actions:\n{actions}\n\n"
            f"Proposal {result['proposal']['id']} queued: {result['proposal']['title']}. "
            f"Say approve proposal {result['proposal']['id']} to let Jarvis create the experiment mission."
        )

    if lower.startswith((
        "new mission", "create mission", "add mission",
        "make me a mission", "make a mission", "build me a mission",
    )):
        title = _strip_prefix(command, [
            "new mission", "create mission", "add mission",
            "make me a mission", "make a mission", "build me a mission",
        ])
        title = re.sub(r'^(?:about|for|to)\s+', '', title, flags=re.IGNORECASE).strip()
        if not title:
            title = "First money-making experiment"
            objective = (
                "Pick one small money-making experiment, define a 7-day validation "
                "plan, and identify the first concrete action."
            )
        else:
            objective = title
        category = "business" if any(p in title.lower() for p in ["money", "business", "revenue", "income"]) else "general"
        mission = manager.create_mission(title, objective, category)
        return (
            f"Mission created: {mission['title']}.\n"
            f"Next action: {mission['next_action']}"
        )

    opp_match = re.search(
        r'\b(?:track|add)\s+(?:opportunity|idea)\s+(.+)$',
        command,
        flags=re.IGNORECASE,
    )
    if opp_match:
        title = opp_match.group(1).strip()
        opp = manager.add_opportunity(
            title,
            domain="business",
            next_action="Validate demand and estimate costs.",
        )
        return f"Opportunity tracked: {opp['title']}. Next action: validate demand and estimate costs."

    return None
