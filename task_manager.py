"""TaskManager — неблокуюча багатозадачність для J.A.R.V.I.S.

Ізольований модуль: не імпортує жодного іншого файлу проєкту, тому його
 можна підключити до windows_agent.py / brain.py пізніше без залежностей.

Можливості:
  * ThreadPoolExecutor(max_workers=6) — паралельні фонові задачі;
  * кожна задача має task_id, назву, статус (running/done/cancelled/error),
    threading.Event для скасування та результат;
  * state_lock (RLock) — захист спільного стану (реєстр задач, історія, TTS);
  * gui_input_lock (RLock) — окремий замок для ФІЗИЧНОГО керування
    мишею/клавіатурою, щоб два потоки не конфліктували за курсор;
  * усі оновлення HUD/сфери йдуть через post_ui(...) — тобто root.after(0, ...),
    якщо передати відповідний колбек.

Приклад використання:

    tm = TaskManager(tool_map=TOOLS_MAP, exec_tool=exec_tool,
                     post_ui=lambda fn: root.after(0, fn))
    tm.run_in_background("Опис задачі", "find_files", {"query": "звіт"})
    tm.list_active_tasks()
    tm.cancel_task("all")
"""

from __future__ import annotations

import datetime
import itertools
import threading
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable

__all__ = ["TaskManager", "BackgroundTask", "TaskStatus"]


class TaskStatus:
    """Константи статусів фоновой задачі."""

    RUNNING = "running"
    DONE = "done"
    CANCELLED = "cancelled"
    ERROR = "error"
    PENDING = "pending"


class BackgroundTask:
    """Опис однієї фонової задачі.

    Атрибути:
        task_id     — унікальний ідентифікатор ("task-1", "task-2", ...);
        name        — коротка назва (людське описове ім'я задачі);
        description — повний опис того, що робить задача;
        status      — TaskStatus.*;
        cancel_event— threading.Event: коли його встановити — задача має
                      завершитися як скасована;
        future      — Future від ThreadPoolExecutor (якщо вже запущена);
        result      — результат виконання (dict/list/Anything) або None;
        error       — текст помилки, якщо задача впала;
        created_at / started_at / finished_at — мітки часу (ISO).
    """

    __slots__ = (
        "task_id",
        "name",
        "description",
        "status",
        "cancel_event",
        "future",
        "result",
        "error",
        "created_at",
        "started_at",
        "finished_at",
    )

    def __init__(self, task_id: str, name: str, description: str = "") -> None:
        self.task_id = task_id
        self.name = name
        self.description = description
        self.status = TaskStatus.PENDING
        self.cancel_event = threading.Event()
        self.future: Future[Any] | None = None
        self.result: Any = None
        self.error: str = ""
        self.created_at = datetime.datetime.now().isoformat(timespec="seconds")
        self.started_at: str = ""
        self.finished_at: str = ""

    # ---- зручні перевірки ----

    @property
    def is_running(self) -> bool:
        return self.status == TaskStatus.RUNNING

    @property
    def is_finished(self) -> bool:
        return self.status in (TaskStatus.DONE, TaskStatus.CANCELLED, TaskStatus.ERROR)

    def to_dict(self) -> dict[str, Any]:
        """Словник для журналу/HUD (без несеріалізованих об'єктів)."""
        return {
            "task_id": self.task_id,
            "name": self.name,
            "description": self.description,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "result": self.result if isinstance(self.result, (dict, list, str, int, float, bool, type(None))) else str(self.result),
        }


class TaskManager:
    """Менеджер фонових задач J.A.R.V.I.S.

    Args:
        max_workers:  скільки задач виконувати одночасно (за замовчуванням 6).
        tool_map:     мапа інструментів {назва: callable} — потрібна для
                      run_in_background, якщо action_name є назвою інструмента.
        exec_tool:    виконавець інструмента: fn(name, params) -> dict.
                      Якщо не заданий і є tool_map — використовується
                      tool_map[action_name](**args).
        post_ui:      безпечний спосіб оновити GUI з робочого потоку.
                      Типовий виклик у windows_agent.py:
                          post_ui=lambda fn: root.after(0, fn)
                      Якщо None — оновлення просто не робляться.
        on_task_done: fn(task) — викликається після завершення задачі
                      (у робочому потоці); зручно для логу/озвучення.
        on_task_error: fn(task, error_str) — викликається при помилці.
        tts_lock:     окремий замок для черги озвучення (можна передати свій).
    """

    def __init__(
        self,
        max_workers: int = 6,
        *,
        tool_map: dict[str, Any] | None = None,
        exec_tool: Callable[[str, dict[str, Any]], Any] | None = None,
        post_ui: Callable[[Callable[[], Any]], Any] | None = None,
        on_task_done: Callable[[BackgroundTask], Any] | None = None,
        on_task_error: Callable[[BackgroundTask, str], Any] | None = None,
        on_task_cancelled: Callable[[BackgroundTask], Any] | None = None,
        tts_lock: threading.RLock | threading.Lock | None = None,
    ) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)),
            thread_name_prefix="jarvis-task",
        )
        self.tool_map = dict(tool_map or {})
        self._exec_tool = exec_tool
        self._post_ui = post_ui
        self._on_task_done = on_task_done
        self._on_task_error = on_task_error
        self._on_task_cancelled = on_task_cancelled

        # --- Замки ---
        # state_lock: реєстр задач, історія діалогу, черга TTS — спільний стан.
        self.state_lock = threading.RLock()
        # gui_input_lock: ТІЛЬКИ фізичне керування мишею/клавіатурою.
        self.gui_input_lock = threading.RLock()
        # tts_lock — озвучення (за замовчуванням частина state_lock).
        self.tts_lock: Any = tts_lock if tts_lock is not None else self.state_lock

        self._tasks: dict[str, BackgroundTask] = {}
        self._counter = itertools.count(1)

    # ==========================================
    # Внутрішні помічники
    # ==========================================

    def _next_id(self) -> str:
        with self.state_lock:
            return f"task-{next(self._counter)}"

    def _ui(self, fn: Callable[[], Any]) -> None:
        """Оновлення GUI — виключно через post_ui (root.after(0, ...))."""
        if self._post_ui is None:
            return
        try:
            self._post_ui(fn)
        except Exception:
            pass

    def _call_tool(self, action_name: str, args: dict[str, Any]) -> Any:
        """Виконує інструмент за назвою."""
        if self._exec_tool is not None:
            return self._exec_tool(action_name, dict(args or {}))
        fn = self.tool_map.get(action_name)
        if fn is None:
            raise KeyError(f"Інструмент '{action_name}' не знайдено у TOOLS_MAP.")
        return fn(**dict(args or {}))

    # ==========================================
    # Основний API
    # ==========================================

    def submit_task(
        self,
        fn: Callable[..., Any],
        *,
        name: str = "",
        description: str = "",
        args: dict[str, Any] | None = None,
        on_done: Callable[[BackgroundTask], Any] | None = None,
        on_error: Callable[[BackgroundTask, str], Any] | None = None,
        task_id: str = "",
    ) -> BackgroundTask:
        """Запускає довільну функцію у фоні й повертає BackgroundTask.

        Функція може приймати keyword-аргумент cancel_event, якщо вона
        підтримує скасування (перевіряється сигнатурою).

        Args:
            fn: виконувана функція.
            name: коротка назва задачі.
            description: опис задачі (показується в HUD і в list_active_tasks).
            args: аргументи виклику fn.
            on_done: fn(task) після успішного завершення.
            on_error: fn(task, error_str) після помилки.
            task_id: бажаний ідентифікатор (якщо порожній — генерується).
        """
        tid = task_id or self._next_id()
        task = BackgroundTask(tid, name or (getattr(fn, "__name__", "task")), description or name)
        with self.state_lock:
            self._tasks[tid] = task

        def _runner() -> Any:
            # Передаємо cancel_event лише якщо функція його приймає.
            call_args = dict(args or {})
            try:
                import inspect

                sig = inspect.signature(fn)
                if "cancel_event" in sig.parameters:
                    call_args["cancel_event"] = task.cancel_event
            except (TypeError, ValueError):
                pass
            if task.cancel_event.is_set():
                raise _Cancelled()
            return fn(**call_args)

        def _wrapper() -> Any:
            task.started_at = datetime.datetime.now().isoformat(timespec="seconds")
            with self.state_lock:
                task.status = TaskStatus.RUNNING
            self._ui(lambda: None)
            try:
                result = _runner()
            except _Cancelled:
                self._finish(task, TaskStatus.CANCELLED, None, "")
                if self._on_task_cancelled:
                    try:
                        self._on_task_cancelled(task)
                    except Exception:
                        pass
                return None
            except BaseException as exc:  # noqa: BLE001 — помилку не маємо губити
                err = f"{type(exc).__name__}: {exc}"
                self._finish(task, TaskStatus.ERROR, None, err)
                try:
                    traceback.print_exc()
                except Exception:
                    pass
                if self._on_task_error:
                    try:
                        self._on_task_error(task, err)
                    except Exception:
                        pass
                return None
            if task.cancel_event.is_set():
                self._finish(task, TaskStatus.CANCELLED, result, "")
                if self._on_task_cancelled:
                    try:
                        self._on_task_cancelled(task)
                    except Exception:
                        pass
                return None
            self._finish(task, TaskStatus.DONE, result, "")
            if self._on_task_done:
                try:
                    self._on_task_done(task)
                except Exception:
                    pass
            if on_done:
                try:
                    on_done(task)
                except Exception:
                    pass
            return result

        try:
            future = self._executor.submit(_wrapper)
        except RuntimeError as exc:
            with self.state_lock:
                task.status = TaskStatus.ERROR
                task.error = str(exc)
                task.finished_at = datetime.datetime.now().isoformat(timespec="seconds")
            return task
        with self.state_lock:
            task.future = future
            if task.status == TaskStatus.PENDING:
                task.status = TaskStatus.RUNNING
                task.started_at = task.started_at or datetime.datetime.now().isoformat(timespec="seconds")
        return task

    def _finish(self, task: BackgroundTask, status: str, result: Any, error: str) -> None:
        with self.state_lock:
            task.status = status
            task.result = result
            task.error = error
            task.finished_at = datetime.datetime.now().isoformat(timespec="seconds")

    def run_in_background(
        self,
        task_description: str,
        action_name: str,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Запускає важку/тривалу дію у фоні й миттєво повертає підтвердження.

        Args:
            task_description: що саме робить задача (для HUD та користувача).
            action_name: назва інструмента з TOOLS_MAP (або довільний опис).
            args: аргументи інструмента.

        Returns:
            {"status": "ok", "task_id": ..., "message": ...} — виконання
            НЕ чекає завершення задачі.
        """
        description = str(task_description or action_name or "фонова задача").strip()
        args = dict(args or {})

        def _work(cancel_event: threading.Event) -> Any:
            if cancel_event.is_set():
                raise _Cancelled()
            return self._call_tool(action_name, args)

        task = self.submit_task(
            _work,
            name=description,
            description=description,
            args={},
        )
        return {
            "status": "ok",
            "task_id": task.task_id,
            "name": description,
            "action": action_name,
            "message": f"Задачу «{description}» прийнято в роботу (ID: {task.task_id}).",
        }

    def list_active_tasks(self, include_finished: bool = False) -> dict[str, Any]:
        """Повертає список поточних (і, за потреби, завершених) фонових задач."""
        with self.state_lock:
            tasks = list(self._tasks.values())
        if not include_finished:
            tasks = [t for t in tasks if not t.is_finished]
        tasks.sort(key=lambda t: t.created_at)
        active = [t.to_dict() for t in tasks]
        return {
            "status": "ok",
            "count": len(active),
            "active_tasks": active,
            "tasks": active,
        }

    def cancel_task(self, task_id: str = "all") -> dict[str, Any]:
        """Скасовує конкретну фонову задачу або всі активні.

        Args:
            task_id: ідентифікатор задачі ("task-1") або "all" для всіх.
        """
        with self.state_lock:
            if str(task_id).strip().lower() == "all":
                targets = [t for t in self._tasks.values() if not t.is_finished]
            else:
                task = self._tasks.get(str(task_id).strip())
                targets = [task] if task is not None and not task.is_finished else []
        cancelled: list[str] = []
        for task in targets:
            task.cancel_event.set()
            cancelled.append(task.task_id)
            future = task.future
            if future is not None and future.cancel():
                # Задача навіть не стартувала — фіксуємо статус одразу.
                self._finish(task, TaskStatus.CANCELLED, None, "")
            elif task.status == TaskStatus.PENDING:
                self._finish(task, TaskStatus.CANCELLED, None, "")
        return {
            "status": "ok",
            "cancelled": cancelled,
            "count": len(cancelled),
            "message": (
                f"Скасовано задач: {len(cancelled)}." if cancelled else "Немає активних задач для скасування."
            ),
        }

    # ==========================================
    # Допоміжне
    # ==========================================

    def get_task(self, task_id: str) -> BackgroundTask | None:
        with self.state_lock:
            return self._tasks.get(str(task_id).strip())

    def wait_for(self, task_id: str, timeout: float | None = None) -> bool:
        """Чекає завершення задачі (блокує викликаючий потік)."""
        task = self.get_task(task_id)
        if task is None or task.future is None:
            return False
        try:
            task.future.result(timeout=timeout)
            return True
        except Exception:
            return False

    def shutdown(self, wait: bool = False) -> None:
        """Зупиняє пул потоків (викликати при виході з програми)."""
        try:
            self._executor.shutdown(wait=wait, cancel_futures=True)
        except Exception:
            pass


class _Cancelled(Exception):
    """Внутрішній маркер скасування задачі."""
