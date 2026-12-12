"""Text contract shared by note scans and printed task notebooks."""

import hashlib
import re

GENERATED_TASK_TAG = "un-remarkable:generated-tasks"
MEETING_PENDING_TAG = "un-remarkable:meeting-pending"
MEETING_NOTES_TAG = "un-remarkable:meeting-notes"


def clean_task_text(text: str) -> str:
    text = text.replace("**", "").replace("__", "").strip()
    text = re.sub(r"^(?:(?:[-•]\s+|\*\s*|\[\s*[xX]?\s*\]\s*)\s*)+", "", text)
    return " ".join(text.split()).rstrip(".").strip()


def normalize_task_text(text: str) -> str:
    return clean_task_text(text).lower()


def source_fingerprint(doc_id: str, text: str) -> str:
    return hashlib.sha256(f"{doc_id}:{normalize_task_text(text)}".encode()).hexdigest()


def extract_tasks_from_text(text: str, *, bullet_aware: bool = False) -> list[dict[str, str]]:
    tasks = []
    lines = text.splitlines()
    pasted_list = bullet_aware and sum(raw.lstrip().startswith("*") for raw in lines) > 8
    for raw in lines:
        line = raw.strip().replace("**", "").replace("__", "")
        line = re.sub(r"^(?:[-•]\s+)", "", line).strip()
        checkbox = re.match(r"^(?:\*\s*)?\[([xX ]?)\]\s*(.+)", line)
        todo = re.match(r"^(?:TODO|FIXME)\b\s*:?\s*(.+)", line, re.IGNORECASE)
        if checkbox:
            status = "completed" if checkbox[1].lower() == "x" else "open"
            tasks.append({"text": checkbox[2].strip(), "marker": "checkbox", "status": status})
        elif todo:
            tasks.append({"text": todo[1].strip(), "marker": "todo", "status": "open"})
        elif not (pasted_list or (bullet_aware and raw[:1].isspace() and line.startswith("*"))):
            for segment in line.split("*")[1:]:
                body = re.split(r"(?<!\b[a-zA-Z]\.)(?<=\.)(?:\s|$)", segment.strip(), maxsplit=1)[0]
                if clean_task_text(body):
                    tasks.append({"text": body, "marker": "star", "status": "open"})
    return tasks
