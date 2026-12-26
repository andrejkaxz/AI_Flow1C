"""List Designer forms and render one Form.xml through a read-only viewer call."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from flow1c import form_viewer_install as install, storage
from flow1c.errors import WorkflowError


KINDS = {
    "Catalog": ("Справочник", "Catalogs"),
    "Document": ("Документ", "Documents"),
    "Report": ("Отчет", "Reports"),
    "DataProcessor": ("Обработка", "DataProcessors"),
    "InformationRegister": ("РегистрСведений", "InformationRegisters"),
    "AccumulationRegister": ("РегистрНакопления", "AccumulationRegisters"),
    "AccountingRegister": ("РегистрБухгалтерии", "AccountingRegisters"),
    "CalculationRegister": ("РегистрРасчета", "CalculationRegisters"),
    "ChartOfAccounts": ("ПланСчетов", "ChartsOfAccounts"),
    "ChartOfCharacteristicTypes": ("ПланВидовХарактеристик", "ChartsOfCharacteristicTypes"),
    "ChartOfCalculationTypes": ("ПланВидовРасчета", "ChartsOfCalculationTypes"),
    "ExchangePlan": ("ПланОбмена", "ExchangePlans"),
    "BusinessProcess": ("БизнесПроцесс", "BusinessProcesses"),
    "Task": ("Задача", "Tasks"),
    "CommonForm": ("ОбщаяФорма", "CommonForms"),
}
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
MAX_MCP_LINE = 64 * 1024


def designer_root(value: Any) -> Path:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise WorkflowError("Настройте configuration_path на каталог XML-выгрузки 1С.")
    root = Path(value).resolve()
    if not install.checked_path(root, Path("Configuration.xml")).is_file():
        raise WorkflowError("В настроенной выгрузке отсутствует Configuration.xml.")
    return root


def form_paths(root: Path, logical_object: Any) -> tuple[str, dict[str, Path]]:
    if not isinstance(logical_object, str) or len(logical_object) > 200:
        raise WorkflowError("Укажите объект в формате Документ.ЗаказКлиента.")
    kind, separator, name = logical_object.strip().partition(".")
    if not separator or not name.isidentifier():
        raise WorkflowError("Укажите объект в формате Документ.ЗаказКлиента.")
    normalized_kind = kind.casefold().replace("ё", "е")
    for english, (russian, folder) in KINDS.items():
        if normalized_kind in {english.casefold(), russian.casefold()}:
            break
    else:
        raise WorkflowError("Неизвестный вид объекта метаданных для просмотра формы.")
    object_name = f"{russian}.{name}"
    if english == "CommonForm":
        xml = install.checked_path(root, Path(folder, name, "Ext", "Form.xml"))
        return object_name, {name: xml} if xml.is_file() else {}
    forms_root = install.checked_path(root, Path(folder, name, "Forms"))
    if not forms_root.is_dir():
        return object_name, {}
    forms = {}
    for entry in sorted(forms_root.iterdir()):
        if not entry.name.isidentifier() or not entry.is_dir() or storage.is_reparse_or_symlink(entry):
            continue
        xml = install.checked_path(root, entry.relative_to(root) / "Ext/Form.xml")
        if xml.is_file():
            forms[entry.name] = xml
    return object_name, forms


def browser_executable() -> Path:
    for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        directory = os.environ.get(variable)
        if directory:
            for relative in (
                "Microsoft/Edge/Application/msedge.exe",
                "Google/Chrome/Application/chrome.exe",
            ):
                path = Path(directory) / relative
                if path.is_file():
                    return path
    raise WorkflowError("Для визуализации формы установите Microsoft Edge или Google Chrome.")


def preview_url(response: dict, source: Path) -> str:
    result = response.get("result")
    details = result.get("structuredContent") if isinstance(result, dict) else None
    if not isinstance(details, dict) or result.get("isError") or details.get("kind") != "managed-form":
        raise WorkflowError("1C Form Viewer не открыл управляемую форму.")
    url = details.get("previewUrl")
    actual = details.get("resolvedPath")
    if not isinstance(url, str) or not isinstance(actual, str) or Path(actual).resolve() != source.resolve():
        raise WorkflowError("Просмотрщик вернул другую форму.")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or not parsed.port
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise WorkflowError("Просмотрщик вернул адрес вне локального сервера.")
    return url


def receive_preview(proc: subprocess.Popen, source: Path) -> str:
    def read_response() -> None:
        try:
            for _ in range(8):
                line = proc.stdout.readline(MAX_MCP_LINE + 1)
                if not line or len(line) > MAX_MCP_LINE:
                    break
                data = json.loads(line)
                if isinstance(data, dict) and data.get("id") == 2:
                    reply.put(data)
                    return
        except (OSError, ValueError):
            pass
        reply.put({})

    messages = [
        {"id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "Flow1C", "version": "1"},
        }},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/call", "params": {
            "name": "open_preview", "arguments": {"path": str(source), "audience": "agent"},
        }},
    ]
    reply: queue.Queue[dict] = queue.Queue(maxsize=1)
    threading.Thread(target=read_response, daemon=True).start()
    proc.stdin.write("".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages))
    proc.stdin.flush()
    try:
        return preview_url(reply.get(timeout=25), source)
    except queue.Empty as exc:
        raise WorkflowError("1C Form Viewer не ответил за 25 секунд.") from exc


def capture(executable: Path, config_root: Path, source: Path, workspace: Path) -> bytes:
    browser = browser_executable()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with tempfile.TemporaryDirectory(prefix="render-", dir=workspace, ignore_cleanup_errors=True) as scratch:
        base = Path(scratch)
        image = base / "form.png"
        env = {**os.environ, "LOCALAPPDATA": scratch, "TMP": scratch, "TEMP": scratch}
        command = [
            str(executable), "--stdio", "--root", str(config_root), "--no-open-browser",
            "--no-form-edit-tools", "--no-template-edit-tools",
        ]
        with subprocess.Popen(
            command, cwd=base, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", creationflags=flags,
        ) as proc:
            try:
                url = receive_preview(proc, source)
                rendered = subprocess.run(
                    [str(browser), "--headless", "--disable-gpu", "--no-first-run",
                     "--no-default-browser-check", "--disable-background-networking", "--no-proxy-server",
                     f"--user-data-dir={base / 'browser'}", "--window-size=1440,1000",
                     "--virtual-time-budget=8000", "--dump-dom", f"--screenshot={image}", url],
                    cwd=base, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    timeout=35, creationflags=flags,
                )
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        if (
            rendered.returncode != 0
            or b'class="fp-form-title"' not in rendered.stdout
            or not image.is_file()
            or image.stat().st_size > MAX_OUTPUT_BYTES
        ):
            raise WorkflowError("Edge или Chrome не отрисовал форму. Проверьте запуск браузера.")
        data = image.read_bytes()
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise WorkflowError("Просмотрщик не создал корректный PNG.")
        return data


def render(product_root: Path, config_root: Path, source: Path) -> tuple[bytes, str, str]:
    if not install.supported_platform():
        raise WorkflowError("Для просмотра формы требуется Windows x64.")
    entry = install.release(product_root)
    executable = install.installation(product_root, entry)
    if not install.verified_executable(executable, entry):
        raise WorkflowError("Просмотрщик недоступен. Выполните bootstrap.ps1 -Profile analysis или update.")
    workspace = install.checked_path(product_root, Path(".workspace/form-previews"))
    workspace.mkdir(parents=True, exist_ok=True)
    before = storage.sha256(source)
    try:
        png = capture(executable, config_root, source, workspace)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise WorkflowError(f"Локальный просмотр формы не завершился ({type(exc).__name__}).") from exc
    if storage.sha256(source) != before:
        raise WorkflowError("Form.xml изменился во время просмотра. Повторите запрос.")
    return png, before, entry["version"]
