"""Drive the real MCP server against a throwaway Nextcloud and record a transcript.

Each scene is a plain-language request plus the tool calls a client such as
Claude would make for it. Tool calls go through the real FastMCP server and
CalDAV/Notes code; only the "which tool to call" step is scripted.

    NEXTCLOUD_BASE_URL=http://localhost:8088 NEXTCLOUD_USERNAME=demo \
    NEXTCLOUD_APP_PASSWORD=... PUBLIC_BASE_URL=http://localhost:8000 \
    uv run python scripts/demo/run_demo.py assets/demo/transcript.json
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import date, timedelta
from typing import Any

from fastmcp import Client

from nextcloud_organizer_mcp.config import Settings
from nextcloud_organizer_mcp.server import build_server

TODAY = date.today()
# Both in next week, so nothing is overdue and one screenshot shows everything.
NEXT_MONDAY = TODAY + timedelta(days=7 - TODAY.weekday())
THURSDAY = NEXT_MONDAY + timedelta(days=3)


def scenes() -> list[dict[str, Any]]:
    thu = THURSDAY.isoformat()
    return [
        {
            "prompt": "Set up a Work list and calendar, then add a high-priority task: "
            "finish the Q4 report by Thursday 5pm, remind me 2 hours before.",
            "calls": [
                ("create_task_list", {"name": "Work"}),
                ("create_calendar", {"name": "Work", "color": "#0082c9"}),
                (
                    "create_tasks",
                    {
                        "list_name": "Work",
                        "tasks": [
                            {
                                "title": "Finish Q4 report",
                                "due_date": f"{thu}T17:00:00",
                                "priority": "high",
                                "tags": ["report"],
                                "reminders": ["-PT2H"],
                            }
                        ],
                    },
                ),
            ],
        },
        {
            "prompt": "Add a weekly team sync, Mondays 10:00 for 30 minutes.",
            "calls": [
                (
                    "create_events",
                    {
                        "calendar_name": "Work",
                        "events": [
                            {
                                "title": "Team sync",
                                "start": f"{NEXT_MONDAY.isoformat()}T10:00:00",
                                "end": f"{NEXT_MONDAY.isoformat()}T10:30:00",
                                "recurrence": "FREQ=WEEKLY;BYDAY=MO",
                                "location": "Room 4",
                            }
                        ],
                    },
                ),
            ],
        },
        {
            "prompt": "Block Thursday 9-11 to work on the report.",
            "calls": [
                ("list_tasks", {"list_names": ["Work"], "search_text": "Q4"}),
                (
                    "__timebox__",
                    {
                        "title": "Finish Q4 report",
                        "start": f"{thu}T09:00:00",
                        "end": f"{thu}T11:00:00",
                    },
                ),
            ],
        },
        {
            "prompt": "What does my Thursday look like?",
            "calls": [("get_agenda", {"date": thu})],
        },
        {
            "prompt": "Start a note for the Q4 report with an outline.",
            "calls": [
                (
                    "create_notes",
                    {
                        "notes": [
                            {
                                "title": "Q4 report",
                                "category": "Work",
                                "content": "# Q4 report\n\n## Status\nDraft not started.\n\n"
                                "## Open questions\n- Which revenue figures are final?\n",
                            }
                        ]
                    },
                ),
                (
                    "__note_status__",
                    {
                        "section": "## Status",
                        "content": "## Status\nOutline done, writing Thursday.",
                    },
                ),
            ],
        },
    ]


def _short(value: Any) -> Any:
    """Trim noisy keys so the recorded output stays readable."""
    if isinstance(value, dict):
        return {
            k: _short_uid(k, _short(v))
            for k, v in value.items()
            if k != "nextcloud_link" and v not in (None, [], "")
        }
    if isinstance(value, list):
        return [_short(v) for v in value]
    return value


def _short_uid(key: str, value: Any) -> Any:
    if (key.endswith("uid") or key == "linked_task") and isinstance(value, str) and len(value) > 12:
        return value[:8] + "…"
    return value


async def remove_example_event(client: Client) -> None:
    """Nextcloud gives a new account an example event, on a day that the demo shows."""
    found = await client.call_tool(
        "list_events",
        {
            "start": TODAY.isoformat(),
            "end": THURSDAY.isoformat(),
            "search_text": "Example event",
        },
    )
    for event in found.structured_content["result"]:
        await client.call_tool(
            "delete_events", {"calendar_name": event["calendar"], "event_uids": [event["uid"]]}
        )


async def main(out_path: str) -> None:
    mcp = build_server(Settings.from_env())
    transcript: list[dict[str, Any]] = []
    state: dict[str, Any] = {}
    async with Client(mcp) as client:
        await remove_example_event(client)
        for scene in scenes():
            steps = []
            for name, args in scene["calls"]:
                if name == "__timebox__":
                    name, args = (
                        "create_events",
                        {
                            "calendar_name": "Work",
                            "events": [{**args, "linked_task": state["task_uid"]}],
                        },
                    )
                elif name == "__note_status__":
                    name, args = "update_note_section", {"note_id": state["note_id"], **args}
                result = await client.call_tool(name, args)
                data = result.structured_content
                if isinstance(data, dict) and set(data) == {"result"}:
                    data = data["result"]
                if name == "create_tasks":
                    state["task_uid"] = data["tasks"][0]["uid"]
                if name == "create_notes":
                    state["note_id"] = data["notes"][0]["id"]
                shown = {k: v for k, v in args.items() if k != "note_id"}
                steps.append({"tool": name, "args": _short(shown), "result": _short(data)})
            transcript.append({"prompt": scene["prompt"], "steps": steps})
    with open(out_path, "w") as fh:
        json.dump(transcript, fh, indent=2, ensure_ascii=False, default=str)
    print(f"wrote {out_path}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "transcript.json"))
