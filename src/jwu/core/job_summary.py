"""Read-only projection of one complete, ordered job journal."""

import hashlib
import re
from datetime import datetime, timezone

from .models import Job, JobRecord


_CREDENTIAL = re.compile(
    r"(?i)\b(?:authorization\s*:|bearer\s+|(?:password|passwd|secret|api[_-]?key|"
    r"(?:access[_-]?|refresh[_-]?)token)\s*['\"]?\s*[:=])|"
    r"https?://[^/\s]+:[^/\s]+@|-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:ghp_|xox[baprs]-|sk-)[\w-]{10,}"
)


def safe_text(text: str) -> str:
    """Omit the entire field: a credential can span several lines."""
    return "[скрыты чувствительные данные]" if _CREDENTIAL.search(text) else text


def bug_ref(record: JobRecord) -> str:
    # Memory import renumbers records but preserves the original timestamp and text.
    return "bug@" + hashlib.sha256(f"{record.ts}\0{record.text}".encode()).hexdigest()


def active_records(records: list[JobRecord]) -> list[JobRecord]:
    """Only backward references in this journal retire a record."""
    live = {}
    bugs = {}
    for i, r in enumerate(records):
        key = r.id or -(i + 1)
        if r.kind in ("todo", "blocker") and r.resolves_id and done(r):
            if r.resolves_id in live and live[r.resolves_id].kind == r.kind:
                del live[r.resolves_id]
            continue
        if r.kind in ("decision", "next") and r.supersedes_id and not done(r):
            if r.supersedes_id in live and live[r.supersedes_id].kind == r.kind:
                del live[r.supersedes_id]
        if r.kind == "bug":
            bugs[key] = r
        elif r.kind == "bug-resolved":
            # Legacy bug links, including the old single-open-bug convention.
            matches = [k for k, b in bugs.items() if not r.status or bug_ref(b) == r.status]
            if len(matches) == 1:
                del bugs[matches[0]]
                del live[matches[0]]
        live[key] = r
    return list(live.values())


def visible_records(records: list[JobRecord]) -> list[JobRecord]:
    from .todo import looks_like_claim

    return [r.model_copy(update={"text": "[назначение скрыто]" if looks_like_claim(r.text) else safe_text(r.text)})
            for r in active_records(records)]


def revision(r: JobRecord, head: str) -> str:
    if not r.commit or not head:
        return "unknown"
    # The journal records the first 12 characters of the verified checkout.
    if r.commit == head or (len(r.commit) == 12 and len(head) in (40, 64) and head.startswith(r.commit)):
        return "current"
    return "previous"


def event_time(record: JobRecord):
    try:
        value = datetime.fromisoformat(record.ts.replace("Z", "+00:00"))
        if value.tzinfo:
            return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    return None


def checks(records: list[JobRecord], head: str) -> list[JobRecord]:
    """Only comparable attempts replace one another. Keep unlabelled runs separate."""
    latest = {}
    for i, r in enumerate(records):
        if r.kind in ("test-pass", "test-fail"):
            ts = event_time(r)
            key = (r.commit, r.suite_id) if r.commit and r.suite_id and ts else i
            rank = (ts, r.kind == "test-fail")
            if key not in latest or rank >= latest[key][0]:
                latest[key] = rank, r
    return sorted((r for _, r in latest.values()), key=lambda r: (
        revision(r, head) != "current", r.kind != "test-fail"))


def done(r: JobRecord) -> bool:
    return (r.status or "").lower() == "done"


def summary(job: Job, *, head: str = "") -> dict:
    """Project a single loaded job. Only pass a verified checkout as head.

    Items are evidence, including historical or unverified observations. Their
    presence alone does not establish the field's current state.
    """
    return project(job, visible_records(job.records), head)


def project(job: Job, rows: list[JobRecord], head: str) -> dict:
    """Share the filtered journal with the full Markdown renderer."""
    tests = checks(rows, head)
    results = [r for r in rows if r.kind == "summary" and r.text.strip()][-1:]
    phases = [r for r in rows if r.kind == "phase" and done(r)]
    pending = [r for r in rows if r.kind in ("phase", "todo") and not done(r)]
    actions = [r for r in rows if r.kind == "next" and not done(r)]
    decisions = [r for r in rows if r.kind == "decision"]
    blockers = [r for r in rows if r.kind == "blocker" and not done(r)]
    guards = [r for r in rows if r.kind in ("bug", "constraint", "warning")]
    interrupted = [r for r in rows if r.kind == "note"][-1:] if not results and not phases else []

    def field(state, records):
        items = []
        for r in records[:6]:
            item = dict(id=r.id, kind=r.kind, text=r.text[:160], revision=revision(r, head))
            if r.event_id:
                item["event_id"] = r.event_id
            if r.commit:
                item["commit"] = r.commit
            if r.status:
                item["status"] = r.status
            if r.kind in ("test-pass", "test-fail"):
                item["suite_id"] = r.suite_id
            if len(r.text) > 160:
                item["truncated"] = True
            items.append(item)
        return dict(state=state, items=items, omitted=len(records) - len(items))

    current = [r for r in tests if revision(r, head) == "current"]
    check_state = "unknown"
    if any(r.kind == "test-fail" for r in current):
        check_state = "failed"
    elif current:
        check_state = "observed"  # no inventory of required suites
    result_state = "unknown"
    if results and revision(results[0], head) == "current":
        result_state = "reported"
    elif any(revision(r, head) == "current" for r in phases):
        result_state = "partial"
    next_state = "unknown"
    if (len(actions) == 1 and actions[0].text.strip() and revision(actions[0], head) == "current"
            and not blockers and len(decisions) <= 1 and job.status == "active"):
        next_state = "recorded"
    fields = dict(
        result=field(result_state, sorted(results + phases[::-1] + interrupted,
                                          key=lambda r: revision(r, head) != "current")),
        checks=field(check_state, tests),
        blocker=field("open" if blockers else "unknown", blockers + guards),
        next_action=field(next_state, actions + pending + decisions),
    )
    truncated = any(f["omitted"] or any(i.get("truncated") for i in f["items"])
                    for f in fields.values())
    return dict(job_id=job.id, head=head, records_count=len(job.records),
                truncated=truncated, **fields)
