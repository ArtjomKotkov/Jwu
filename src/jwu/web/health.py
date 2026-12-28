"""Local dashboard signals. No service commands, credentials or network probes."""

from datetime import datetime, timezone

from ..core import config, daemon_control, syncstate


def _running():
    # lock_path() creates the data directory, even for a status check.
    path = config.data_root() / "daemon.lock"
    try:
        path.stat()
        return daemon_control.SingleInstance(path).holder_pid() is not None
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return None


def _timestamp(raw):
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw.removesuffix("Z") + ("+00:00" if raw.endswith("Z") else ""))
        if stamp.tzinfo:
            return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    return None


def _history(rows, now):
    """Thirty two-minute intervals, oldest first, covering (now - 1h, now]."""
    buckets = [0] * 30
    last = None
    for (raw,) in rows:
        stamp = _timestamp(raw)
        if stamp is None or stamp > now:
            continue
        if last is None or stamp > last:
            last = stamp
        age = (now - stamp).total_seconds()
        if age < 3600:
            buckets[29 - int(age // 120)] += 1
    return dict(buckets=buckets, last=last.isoformat() if last else "")


def summary(store, workspaces):
    """Sync starts include manual runs. Telegram retains only selected dated events."""
    ids = tuple({ws.id for ws in workspaces})
    now = datetime.now(timezone.utc)
    marks = ",".join("?" for _ in ids) or "NULL"
    query = store.conn.execute
    runs = query(f"""SELECT started_at FROM sync_runs
                     WHERE workspace_id IN ({marks}) AND views != '["point"]'""", ids)
    daemon = _history(runs, now)
    last_pass = _timestamp(syncstate.last_pass(store))
    daemon.update(running=_running(), lastSync=daemon["last"],
                  last=last_pass.isoformat() if last_pass and last_pass <= now else "")

    # Neither the update offset nor the menu message ID has an event time.
    # Only count saved bot notes, confirmed grant sends and Telegram decisions.
    events = query(f"""SELECT ts FROM notes WHERE workspace_id IN ({marks}) AND author='telegram'
                       UNION ALL
                       SELECT ts FROM git_audit WHERE workspace_id IN ({marks}) AND
                         (decision='grant:notified' OR
                          (decision IN ('grant:granted','grant:denied') AND detail LIKE '% через telegram'))""",
                   ids + ids)
    telegram = _history(events, now)
    configured = query(f"""SELECT count(*) FROM workspace_settings WHERE workspace_id IN ({marks})
                           AND key='telegram.chat_id' AND trim(value) != ''""", ids).fetchone()[0]
    telegram.update(configured=configured, running=None, partial=True)
    return dict(daemon=daemon, telegram=telegram)
