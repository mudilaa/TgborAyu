"""Groq API client and lightweight .plugin syntax/metadata validation."""

import ast
import os
import re
from dataclasses import dataclass, field

import httpx

API_BASE = "https://api.groq.com/openai/v1"
MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
TIMEOUT = float(os.getenv("GROQ_TIMEOUT", "120"))


class GroqError(Exception):
    pass


@dataclass
class CheckResult:
    ok: bool
    meta: dict
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class GenerationResult:
    code: str
    check: CheckResult
    notes: str = ""


SYSTEM_PROMPT = """Ты опытный разработчик плагинов для exteraGram/AyuGram.
Создавай Python-файлы формата .plugin, совместимые с документацией SDK exteraGram.
Метаданные должны быть обычными top-level присваиваниями:
__id__, __name__, __description__, __author__, __version__.
__id__ — 2-32 символа, латиница, цифры, дефис или подчёркивание; начинается с буквы.
Используй только реально существующие API, хуки и классы SDK. Не выдумывай методы.
Если запрос невозможно реализовать на доступном API или не хватает данных, прямо укажи это в комментарии и не имитируй рабочую функциональность.
Не добавляй сетевые запросы, сбор данных, скрытое наблюдение, кражу учётных данных,
обход ограничений безопасности или скрытые действия. Запрашивай минимум разрешений.
Не используй eval/exec, subprocess, os.system или динамическое выполнение кода.
Пиши понятный код с обработкой ошибок и комментариями.
Ответ: только полный исходный код плагина, без Markdown-ограждений и пояснений вне кода.
"""


def _extract_code(content: str) -> str:
    text = content.strip()
    match = re.search(r"```(?:python)?\s*(.*?)```", text, flags=re.IGNORECASE | re.DOTALL)
    if match:
        text = match.group(1).strip()
    if text.startswith("`") and text.endswith("`"):
        text = text.strip("`").strip()
    return text


def validate_plugin(code: str) -> CheckResult:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return CheckResult(False, {}, [f"Синтаксическая ошибка Python: строка {exc.lineno}: {exc.msg}"])

    meta = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value_node = node.value
            for target in targets:
                if isinstance(target, ast.Name) and target.id.startswith("__") and target.id.endswith("__"):
                    try:
                        meta[target.id] = ast.literal_eval(value_node)
                    except Exception:
                        warnings.append(f"Метаданные {target.id} заданы не константой.")

    plugin_id = meta.get("__id__")
    if not isinstance(plugin_id, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,31}", plugin_id):
        errors.append("__id__ отсутствует или не соответствует формату (2–32 символа, латиница/цифры/_/-).")
    if not isinstance(meta.get("__name__"), str) or not meta.get("__name__", "").strip():
        errors.append("__name__ отсутствует или пуст.")
    if not isinstance(meta.get("__version__", "1.0"), (str, int, float)):
        errors.append("__version__ должен быть строкой или числом.")

    forbidden = {"eval", "exec"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden:
                errors.append(f"Обнаружен запрещённый вызов {node.func.id}().")
            if isinstance(node.func, ast.Attribute):
                if node.func.attr == "system":
                    errors.append("Обнаружен вызов .system(); он не допускается.")
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"subprocess", "ctypes"}:
                    errors.append(f"Подозрительный импорт: {alias.name}.")
        if isinstance(node, ast.ImportFrom) and node.module in {"subprocess", "ctypes"}:
            errors.append(f"Подозрительный импорт: {node.module}.")

    # Remove duplicate validation messages while preserving order.
    errors = list(dict.fromkeys(errors))
    warnings.append(
        "Это базовая проверка синтаксиса и метаданных, а не полноценный аудит безопасности. "
        "Перед установкой просматривай исходный код."
    )
    return CheckResult(not errors, meta, errors, warnings)


async def check_key(api_key: str) -> list[str]:
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(f"{API_BASE}/models", headers=headers)
    except httpx.RequestError as exc:
        raise GroqError(f"Не удалось связаться с Groq: {exc.__class__.__name__}") from exc

    if response.status_code == 401:
        raise GroqError("Groq отклонил ключ (401 Unauthorized).")
    if response.status_code == 403:
        raise GroqError("Доступ запрещён (403). Проверь состояние аккаунта и ключа.")
    if response.status_code == 429:
        raise GroqError("Слишком много запросов или достигнут лимит (429).")
    if response.status_code >= 400:
        raise GroqError(f"Groq вернул HTTP {response.status_code}.")
    try:
        payload = response.json()
        return [item.get("id", "") for item in payload.get("data", []) if item.get("id")]
    except (ValueError, AttributeError):
        raise GroqError("Groq вернул неожиданный ответ при проверке ключа.")


async def generate(
    request: str,
    api_key: str,
    author: str = "Plugin Generator user",
    current_code: str | None = None,
) -> GenerationResult:
    user_prompt = (
        f"Автор плагина: {author}\n"
        f"Запрос пользователя:\n{request}\n\n"
        "Сгенерируй один полный .plugin файл."
    )
    if current_code:
        user_prompt += (
            "\n\nТекущий исходный код плагина для доработки. "
            "Сохрани существующие рабочие функции, если пользователь не просит их менять:\n"
            f"```python\n{current_code[:24000]}\n```"
        )

    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "max_completion_tokens": 12000,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.post(
                f"{API_BASE}/chat/completions",
                headers=headers,
                json=payload,
            )
    except httpx.TimeoutException as exc:
        raise GroqError("Время ожидания ответа Groq истекло.") from exc
    except httpx.RequestError as exc:
        raise GroqError(f"Сетевая ошибка: {exc.__class__.__name__}") from exc

    if response.status_code == 401:
        raise GroqError("Ключ недействителен или отозван (401).")
    if response.status_code == 429:
        raise GroqError("Достигнут лимит Groq. Подожди и попробуй снова.")
    if response.status_code >= 400:
        try:
            detail = response.json().get("error", {}).get("message", "")
        except Exception:
            detail = ""
        raise GroqError(f"Groq HTTP {response.status_code}: {detail[:300]}")

    try:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise GroqError("Не удалось разобрать ответ модели.") from exc

    code = _extract_code(content)
    if not code:
        raise GroqError("Модель вернула пустой ответ.")
    check = validate_plugin(code)
    notes = ""
    if not check.ok:
        notes = "Модель вернула код, который не прошёл базовую проверку. Не устанавливай его без исправления."
    return GenerationResult(code=code, check=check, notes=notes)
