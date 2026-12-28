"""DDL without sqlite3.executescript's implicit commit of the caller's transaction."""

import sqlite3


def execute_schema(conn: sqlite3.Connection, script: str) -> None:
    start = 0
    for end, char in enumerate(script, 1):
        if char == ";" and sqlite3.complete_statement(script[start:end]):
            conn.execute(script[start:end])
            start = end
    if script[start:].strip():
        conn.execute(script[start:])
