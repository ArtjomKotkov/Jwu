"""Claude Remote Control tools, registered on the host's only MCP server."""

import os
from pathlib import Path
from typing import Optional

from . import launch, list_workers, report, stop, stop_preview, summary


def register(mcp, snapshot, write):
    @mcp.tool()
    async def jwu_worker_start(name: str, task: str, cwd: str, jobs: Optional[list[int]] = None,
                               permission_mode: str = "", user_approved: bool = False,
                               workspace: Optional[str] = None) -> dict:
        """Только внешний Claude Remote Control. Запуск по явному поручению владельца.
        cwd — проверенная папка, jobs — номера работ этого контура. Чатами управляет клиент."""
        if not user_approved:
            raise ValueError("Воркер — только по команде пользователя: user_approved=True после его «возьми … воркеру».")
        if not Path(cwd).is_absolute():
            raise ValueError("Нужен абсолютный путь каталога запуска")
        store = write(workspace)
        return launch(store, name, task, cwd=cwd, jobs=jobs or [], workspace=workspace,
                      permission_mode=permission_mode)

    @mcp.tool()
    async def jwu_worker_list(workspace: Optional[str] = None) -> dict:
        """Состояние внешних запусков Claude Remote Control. Не показывает чаты OpenCode."""
        with snapshot(workspace) as (store, ws):
            items = list_workers(store)
            return {"workers": items, "summary": summary(items), "workspace": ws.slug}

    @mcp.tool()
    async def jwu_worker_report(state: str, note: str = "", jobs: Optional[list[int]] = None,
                                name: str = "", workspace: Optional[str] = None) -> dict:
        """Отчёт внешнего процесса Claude о себе: working, waiting, stuck или done."""
        who = name or os.environ.get("JWU_SESSION_NAME", "")
        if not who:
            raise ValueError("Эта сессия не воркер (нет JWU_SESSION_NAME) — передай name.")
        return report(write(workspace), who, state, note, jobs=jobs or [])

    @mcp.tool()
    async def jwu_worker_stop(name: str, force: bool = False, user_approved: bool = False,
                              workspace: Optional[str] = None, preview_token: str = "") -> dict:
        """Остановка внешнего Claude: превью, затем согласие с preview_token.
        force приостанавливает показанные работы. Чаты OpenCode останавливает клиент."""
        store = write(workspace)
        if not user_approved:
            return stop_preview(store, name, force=force)
        return {**stop(store, name, preview_token=preview_token, force=force), "workspace": workspace}

    return (jwu_worker_start, jwu_worker_list, jwu_worker_report, jwu_worker_stop)
