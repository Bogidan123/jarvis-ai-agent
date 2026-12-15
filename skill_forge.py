"""
SkillForge — фабрика динамічних навичок для J.A.R.V.I.S.

Дає змогу агенту самостійно створювати, перевіряти, зберігати та підвантажувати
нові інструменти (навички) під час роботи.

Сховище:
    custom_skills.py  — згенерований Python-модуль з функціями-навичками
    custom_skills.json — мета-реєстр (опис, час створення, хеш коду)

Публічний API:
    forge = SkillForge()
    forge.create_skill(name, description, python_code) -> dict
    forge.get_dynamic_tools() -> dict[str, Callable]
    forge.get_skills_prompt_block() -> str
    forge.list_custom_skills() -> list[dict]
    forge.delete_skill(name) -> dict
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

__all__ = ["SkillForge", "SkillForgeError"]


class SkillForgeError(Exception):
    """Помилка валідації, тестування або збереження навички."""


# --------------------------------------------------------------------------
# Політики безпеки
# --------------------------------------------------------------------------

#: Імена модулів, які заборонено імпортувати всередині навички.
BLOCKED_IMPORTS = frozenset({
    "shutil", "subprocess", "socket", "ctypes", "multiprocessing",
    "http", "urllib", "requests", "ftplib", "telnetlib", "smtplib",
    "paramiko", "psutil", "winreg",
})

#: Виклики, які заборонено (рядкове ім'я ланцюга атрибутів).
BLOCKED_CALLS = frozenset({
    "os.system", "os.remove", "os.unlink", "os.rmdir", "os.removedirs",
    "os.rename", "os.replace", "os.truncate", "os.chmod", "os.chown",
    "os.setxattr", "os.removexattr",
    "shutil.rmtree", "shutil.move", "shutil.copy", "shutil.copytree",
    "subprocess.run", "subprocess.Popen", "subprocess.call",
    "subprocess.check_call", "subprocess.check_output", "subprocess.getoutput",
    "eval", "exec", "compile", "__import__", "globals", "locals", "vars",
    "input", "breakpoint", "memoryview",
})

#: Підрядки, за якими код вважається небезпечним (форматування, знищення дисків).
BLOCKED_PATTERNS = (
    "mkfs", "diskpart", "format-volume", "format.com", "clear-disk",
    "dd if=", "rd /s", "rmdir /s", "rm -rf", "rm -fr",
    "powershell -enc", "invoke-expression", "iex(",
    "del /f /q", "takeown", "icacls /reset",
)

#: Дозволені вбудовані функції для ізольованого виконання.
SAFE_BUILTINS = {
    "abs": abs, "all": all, "any": any, "bool": bool, "bytes": bytes,
    "callable": callable, "chr": chr, "dict": dict, "divmod": divmod,
    "enumerate": enumerate, "filter": filter, "float": float, "format": format,
    "frozenset": frozenset, "hash": hash, "hex": hex, "int": int,
    "isinstance": isinstance, "issubclass": issubclass, "iter": iter,
    "len": len, "list": list, "map": map, "max": max, "min": min,
    "next": next, "oct": oct, "ord": ord, "pow": pow, "print": print,
    "range": range, "repr": repr, "reversed": reversed, "round": round,
    "set": set, "slice": slice, "sorted": sorted, "str": str, "sum": sum,
    "tuple": tuple, "type": type, "zip": zip,
}

#: Скільки секунд максимумо може працювати smoke-тест навички.
TEST_TIMEOUT = 5.0


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _dotted(node: ast.AST) -> str:
    """Перетворює ast-вузол на точкований рядок (напр. ``shutil.rmtree``)."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


class SkillForge:
    """Створює, валідує, зберігає та динамічно підвантажує навички."""

    def __init__(
        self,
        skills_filename: str = "custom_skills.py",
        registry_filename: str = "custom_skills.json",
        base_dir: Optional[str] = None,
    ) -> None:
        base = Path(base_dir).resolve() if base_dir else Path(__file__).resolve().parent
        self.base_dir = base
        self.skills_path = base / skills_filename
        self.registry_path = base / registry_filename
        self.module_name = "jarvis_custom_skills"
        self._lock = threading.RLock()
        self._module = None
        self._registry: Dict[str, Dict[str, Any]] = {}
        self._load_registry()
        self._load_module()

    # ------------------------------------------------------------------
    # Внутрішнє: реєстр і модуль
    # ------------------------------------------------------------------

    def _load_registry(self) -> None:
        self._registry = {}
        if not self.registry_path.exists():
            return
        try:
            raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            entries = raw.get("skills", raw)
        else:
            entries = raw
        if isinstance(entries, dict):
            for name, meta in entries.items():
                if isinstance(meta, dict):
                    self._registry[name] = meta
        elif isinstance(entries, list):
            for meta in entries:
                if isinstance(meta, dict) and meta.get("name"):
                    self._registry[meta["name"]] = meta

    def _save_registry(self) -> None:
        payload = {
            "updated_at": _utc_now(),
            "skills": self._registry,
        }
        self.registry_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _load_module(self) -> None:
        """Імпортує (або переімпортує) модуль custom_skills.py через importlib."""
        if not self.skills_path.exists():
            self._module = None
            return
        spec = importlib.util.spec_from_file_location(self.module_name, self.skills_path)
        if spec is None or spec.loader is None:
            self._module = None
            return
        module = importlib.util.module_from_spec(spec)
        sys.modules[self.module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(self.module_name, None)
            self._module = None
            raise SkillForgeError(
                f"Не вдалося завантажити {self.skills_path.name}: перевірте синтаксис"
            )
        self._module = module

    # ------------------------------------------------------------------
    # Валідація
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_name(name: str) -> str:
        if not isinstance(name, str) or not name.strip():
            raise SkillForgeError("Ім'я навички не може бути порожнім")
        name = name.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name):
            raise SkillForgeError(
                "Некоректне ім'я навички: дозволено лише літери, цифри та '_', "
                "перший символ — літера або '_'"
            )
        if name.startswith("_"):
            raise SkillForgeError("Ім'я навички не може починатися з '_'")
        return name

    @staticmethod
    def _scan_text(code: str) -> None:
        low = code.lower()
        for pattern in BLOCKED_PATTERNS:
            if pattern in low:
                raise SkillForgeError(
                    f"Код навички містить заблоковану операцію: '{pattern}'"
                )

    def _validate_tree(self, tree: ast.Module, name: str) -> ast.FunctionDef:
        """Перевіряє дерево AST: лише одна функція з правильним іменем, без небезпеки."""
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
        others = [
            n for n in tree.body
            if not isinstance(n, (ast.FunctionDef, ast.Import, ast.ImportFrom, ast.Expr))
        ]
        if others:
            raise SkillForgeError(
                "Навичка має містити лише визначення функції (без класів, викликів "
                "та присвоєнь на верхньому рівні)"
            )

        target = None
        for fn in functions:
            if fn.name == name:
                target = fn
            elif fn.name.startswith("_"):
                continue
            else:
                raise SkillForgeError(
                    f"У коді знайдено зайву функцію '{fn.name}' — залиште лише '{name}'"
                )
        if target is None:
            raise SkillForgeError(f"У коді немає функції з іменем '{name}'")

        # Імпорти
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in BLOCKED_IMPORTS:
                        raise SkillForgeError(
                            f"Імпорт модуля '{root}' заблоковано в навичках"
                        )
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".")[0]
                if root in BLOCKED_IMPORTS:
                    raise SkillForgeError(
                        f"Імпорт модуля '{root}' заблоковано в навичках"
                    )

        # Заблоковані виклики
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                dotted = _dotted(node.func)
                if dotted in BLOCKED_CALLS:
                    raise SkillForgeError(
                        f"Виклик '{dotted}()' заблоковано в навичках"
                    )
                if dotted == "open":
                    mode = ""
                    if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                        mode = str(node.args[1].value)
                    for kw in node.keywords:
                        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                            mode = str(kw.value.value)
                    if any(ch in mode for ch in "wax+"):
                        raise SkillForgeError(
                            "Запис у файли через open() заблоковано в навичках"
                        )

        # Атрибути винятків з небезпечними іменами
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in {
                "system", "rmtree", "remove", "rmdir", "unlink", "popen",
                "Popen", "run", "check_output", "fork", "execv",
            }:
                dotted = _dotted(node)
                if dotted in BLOCKED_CALLS:
                    raise SkillForgeError(
                        f"Доступ до '{dotted}' заблоковано в навичках"
                    )

        return target

    # ------------------------------------------------------------------
    # Ізольоване виконання
    # ------------------------------------------------------------------

    def _run_isolated(self, tree: ast.Module, fn: ast.FunctionDef) -> Dict[str, Any]:
        """Компілює та smoke-тестує функцію в ізольованому просторі імен."""
        module = ast.Module(body=tree.body, type_ignores=[])
        ast.fix_missing_locations(module)
        code = compile(module, "<custom_skill>", "exec")

        namespace: Dict[str, Any] = {
            "__builtins__": dict(SAFE_BUILTINS),
            "__name__": "custom_skill_isolated",
        }
        try:
            exec(code, namespace)  # noqa: S102 — ізольований простір імен
        except Exception as exc:
            raise SkillForgeError(
                f"Помилка виконання навички під час завантаження: "
                f"{type(exc).__name__}: {exc}"
            ) from exc

        func = namespace.get(fn.name)
        if not callable(func):
            raise SkillForgeError(f"Об'єкт '{fn.name}' не є функцією")

        # Виклик лише якщо функція не потребує аргументів.
        args = fn.args
        required = len(args.args) - len(args.defaults)
        if args.vararg is not None:
            required = 0
        if required <= 0:
            result: Dict[str, Any] = {}

            def _runner() -> None:
                try:
                    value = func()
                except Exception as exc:  # noqa: BLE001
                    result["error"] = f"{type(exc).__name__}: {exc}"
                else:
                    result["value"] = repr(value)[:400]

            thread = threading.Thread(target=_runner, daemon=True)
            thread.start()
            thread.join(TEST_TIMEOUT)
            if thread.is_alive():
                raise SkillForgeError(
                    f"Smoke-тест навички '{fn.name}' не завершився за "
                    f"{TEST_TIMEOUT:.0f} с — ймовірно, нескінченний цикл"
                )
            if "error" in result:
                raise SkillForgeError(
                    f"Smoke-тест навички '{fn.name}' впав із помилкою: {result['error']}"
                )

        return {"tested": required <= 0, "result": result.get("value")}

    # ------------------------------------------------------------------
    # Збереження
    # ------------------------------------------------------------------

    def _read_skills_source(self) -> str:
        if not self.skills_path.exists():
            return ""
        return self.skills_path.read_text(encoding="utf-8")

    def _function_source(self, source: str, name: str) -> Optional[str]:
        """Повертає вихідний код функції з файлу (або None)."""
        if not source.strip():
            return None
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return None
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == name:
                lines = source.splitlines()
                start = node.lineno - 1
                end = node.end_lineno or node.lineno
                return "\n".join(lines[start:end])
        return None

    def _rewrite_skills_file(self, keep: List[str]) -> None:
        """Переписує custom_skills.py, залишаючи лише функції зі списку keep."""
        source = self._read_skills_source()
        header = (
            "# -*- coding: utf-8 -*-\n"
            '"""Згенерований модуль навичок J.A.R.V.I.S. — редагувати вручну не потрібно."""\n\n'
            "import math\nimport json\nimport datetime\nimport re\nimport statistics\n"
            "from typing import Any, Dict, List, Optional\n\n"
        )
        blocks: List[str] = []
        for name in keep:
            block = self._function_source(source, name)
            if block:
                blocks.append(block.strip("\n"))
        self.skills_path.write_text(header + "\n\n\n".join(blocks) + "\n", encoding="utf-8")

    # ------------------------------------------------------------------
    # Публічний API
    # ------------------------------------------------------------------

    def create_skill(self, name: str, description: str, python_code: str) -> Dict[str, Any]:
        """Створює, перевіряє, тестує, зберігає та підвантажує нову навичку."""
        with self._lock:
            name = self._validate_name(name)
            description = (description or "").strip()
            if not description:
                raise SkillForgeError("Опис навички не може бути порожнім")
            if not isinstance(python_code, str) or not python_code.strip():
                raise SkillForgeError("Код навички не може бути порожнім")
            if name in self._registry:
                raise SkillForgeError(f"Навичка '{name}' вже існує")

            self._scan_text(python_code)
            try:
                tree = ast.parse(python_code)
            except SyntaxError as exc:
                raise SkillForgeError(
                    f"Синтаксична помилка: рядок {exc.lineno}: {exc.msg}"
                ) from exc

            fn = self._validate_tree(tree, name)
            test = self._run_isolated(tree, fn)

            # Збереження у custom_skills.py
            source = self._read_skills_source()
            block = self._function_source(python_code, name)
            if block is None:
                block = python_code.strip()
            if source and source.strip() and "import math" not in source:
                source = source.rstrip("\n") + "\n\n\n" + block + "\n"
            else:
                header = (
                    "# -*- coding: utf-8 -*-\n"
                    '"""Згенерований модуль навичок J.A.R.V.I.S. — редагувати вручну не потрібно."""\n\n'
                    "import math\nimport json\nimport datetime\nimport re\nimport statistics\n"
                    "from typing import Any, Dict, List, Optional\n\n"
                )
                source = header + block + "\n"
            self.skills_path.write_text(source, encoding="utf-8")

            # Реєстрація
            meta = {
                "name": name,
                "description": description,
                "created_at": _utc_now(),
                "code_hash": _sha256(python_code),
                "source_file": self.skills_path.name,
                "signature": str(inspect_signature(fn)),
                "tested": bool(test.get("tested")),
                "test_result": test.get("result"),
            }
            self._registry[name] = meta
            self._save_registry()

            # Динамічне підвантаження
            self._load_module()

            tools = self.get_dynamic_tools()
            if name not in tools:
                raise SkillForgeError(
                    f"Навичку '{name}' збережено, але вона не з'явилася під час підвантаження"
                )

            return {
                "success": True,
                "status": "created",
                "name": name,
                "description": description,
                "message": f"Навичку '{name}' створено та підключено",
                "registry_file": str(self.registry_path),
                "skills_file": str(self.skills_path),
                "tested": meta["tested"],
                "test_result": meta["test_result"],
                "total_skills": len(self._registry),
            }

    def get_dynamic_tools(self) -> Dict[str, Callable]:
        """Повертає словник {skill_name: callable} для миттєвого підключення."""
        with self._lock:
            tools: Dict[str, Callable] = {}
            module = self._module
            if module is None:
                return tools
            for name in list(self._registry.keys()):
                func = getattr(module, name, None)
                if callable(func):
                    tools[name] = func
            return tools

    def get_skills_prompt_block(self) -> str:
        """Компактний опис усіх вивчених навичок для системного промпту."""
        with self._lock:
            if not self._registry:
                return ""
            lines = ["", "[CUSTOM SKILLS] Навички, доступні як інструменти:"]
            for name, meta in self._registry.items():
                desc = str(meta.get("description", "")).replace("\n", " ").strip()
                lines.append(f"- {name}(...): {desc}")
            lines.append(
                "Викликай навичку через TOOLS_MAP['name'] з відповідними аргументами."
            )
            return "\n".join(lines)

    def list_custom_skills(self) -> List[Dict[str, Any]]:
        """Список усіх зареєстрованих навичок."""
        with self._lock:
            result = []
            for name, meta in self._registry.items():
                item = dict(meta)
                item.setdefault("name", name)
                item["loaded"] = bool(
                    self._module is not None and callable(getattr(self._module, name, None))
                )
                result.append(item)
            return sorted(result, key=lambda i: i.get("created_at") or "")

    def delete_skill(self, name: str) -> Dict[str, Any]:
        """Видаляє навичку з модуля та реєстру."""
        with self._lock:
            name = self._validate_name(name)
            if name not in self._registry:
                return {
                    "success": False,
                    "status": "not_found",
                    "name": name,
                    "message": f"Навичку '{name}' не знайдено",
                }
            keep = [n for n in self._registry if n != name]
            self._rewrite_skills_file(keep)
            self._registry.pop(name, None)
            self._save_registry()
            self._load_module()
            return {
                "success": True,
                "status": "deleted",
                "name": name,
                "message": f"Навичку '{name}' видалено",
                "total_skills": len(self._registry),
            }

    def reload(self) -> bool:
        """Перечитує модуль навичок з диска (після ручного редагування)."""
        with self._lock:
            try:
                self._load_module()
            except SkillForgeError:
                self._module = None
                return False
            return True


def inspect_signature(fn: ast.FunctionDef) -> str:
    """Текстовий підпис функції без імпорту модуля (безпечний)."""
    args = fn.args
    parts: List[str] = []
    pos = list(args.args)
    defaults = list(args.defaults)
    first_default = len(pos) - len(defaults)
    for i, arg in enumerate(pos):
        text = arg.arg
        if i >= first_default:
            text += "=" + _safe_repr(defaults[i - first_default])
        parts.append(text)
    if args.vararg:
        parts.append("*" + args.vararg.arg)
    if args.kwonlyargs:
        if not args.vararg:
            parts.append("*")
        for i, arg in enumerate(args.kwonlyargs):
            text = arg.arg
            if args.kw_defaults[i] is not None:
                text += "=" + _safe_repr(args.kw_defaults[i])
            parts.append(text)
    if args.kwarg:
        parts.append("**" + args.kwarg.arg)
    return f"{fn.name}({', '.join(parts)})"


def _safe_repr(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:  # noqa: BLE001
        return "..."
