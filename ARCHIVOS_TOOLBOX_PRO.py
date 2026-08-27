#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ARCHIVOS TOOLBOX PRO
====================

Herramienta de consola para Windows, Linux y macOS que reúne:

1. Compresión ZIP de archivos individuales.
2. Compresión ZIP con borrado seguro del original.
3. Compresión ZIP con contraseña mediante 7-Zip/p7zip.
4. Compresión de carpetas completas.
5. Compresión de carpetas con collage JPG opcional.
6. División de archivos grandes en partes.
7. Reconstrucción y verificación SHA-256 de las partes.
8. Flujo automático: comprimir un archivo y dividir el ZIP.

No usa VENV ni instala paquetes automáticamente.

Requisitos:
- Python 3.10 o posterior.
- Pillow es opcional y solo se usa para crear collages:
      Windows: py -m pip install pillow
      Linux:   python3 -m pip install pillow
- 7-Zip/p7zip es opcional y solo se usa para ZIP con contraseña:
      Windows: https://www.7-zip.org/
      Linux Mint/Ubuntu: sudo apt install p7zip-full

Los archivos divididos incluyen un manifiesto JSON con hashes SHA-256. Esto
permite confirmar que el archivo reconstruido es idéntico al original.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable


# ---------------------------------------------------------------------------
# CONFIGURACIÓN
# ---------------------------------------------------------------------------

APP_NAME = "ARCHIVOS TOOLBOX PRO"
APP_VERSION = "1.0.0"
SCRIPT_PATH = Path(__file__).resolve()
SCRIPT_DIR = SCRIPT_PATH.parent

LOG_NAME = "archivos_toolbox_pro.log"
READ_BUFFER = 8 * 1024 * 1024
DEFAULT_LARGE_FILE_SIZE = int(1.5 * 1024**3)
MAX_WORKERS = min(8, max(1, os.cpu_count() or 2))

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".bmp", ".webp", ".gif", ".tif", ".tiff"
}
IGNORED_DIRECTORIES = {"__pycache__", ".git", ".vscode", ".idea"}
COLLAGE_SLOTS = 6
COLLAGE_CELL = (800, 800)
COLLAGE_QUALITY = 92

PRINT_LOCK = threading.Lock()


try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


# ---------------------------------------------------------------------------
# MODELOS
# ---------------------------------------------------------------------------

@dataclass
class OperationResult:
    source: Path
    ok: bool
    message: str
    output: Path | None = None
    verified: bool = False
    deleted: bool = False


@dataclass
class Summary:
    total: int = 0
    ok: int = 0
    failed: int = 0
    skipped: int = 0
    deleted: int = 0
    previews: int = 0


@dataclass
class PartGroup:
    folder: Path
    base_name: str
    parts: list[tuple[int, Path]]
    manifest: dict | None = None
    issue: str = ""


# ---------------------------------------------------------------------------
# INTERFAZ Y UTILIDADES
# ---------------------------------------------------------------------------

def safe_print(message: str = "") -> None:
    with PRINT_LOCK:
        print(message, flush=True)


def clear_screen() -> None:
    if not sys.stdout.isatty():
        return
    os.system("cls" if os.name == "nt" else "clear")


def pause() -> None:
    try:
        input("\nPresiona ENTER para continuar...")
    except EOFError:
        pass


def print_header(title: str | None = None) -> None:
    clear_screen()
    safe_print("=" * 78)
    safe_print(f" {APP_NAME} v{APP_VERSION}")
    if title:
        safe_print(f" {title}")
    safe_print("=" * 78)


def format_size(number: int) -> str:
    size = float(max(0, number))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes:d}m {secs:02d}s"
    return f"{secs:d}s"


def clean_input_path(raw: str) -> Path:
    value = raw.strip().strip('"').strip("'")
    return Path(value).expanduser().resolve()


def ask_path(prompt: str, default: Path | None = None) -> Path:
    suffix = f" [{default}]" if default is not None else ""
    while True:
        raw = input(f"{prompt}{suffix}: ").strip()
        if not raw and default is not None:
            return default.expanduser().resolve()
        if raw:
            try:
                return clean_input_path(raw)
            except Exception as exc:
                safe_print(f"Ruta inválida: {exc}")
        else:
            safe_print("Debes ingresar una ruta.")


def ask_yes_no(prompt: str, default: bool = True) -> bool:
    marker = "S/n" if default else "s/N"
    while True:
        try:
            raw = input(f"{prompt} ({marker}): ").strip().lower()
        except EOFError:
            return default
        if not raw:
            return default
        if raw in {"s", "si", "sí", "y", "yes", "1"}:
            return True
        if raw in {"n", "no", "0"}:
            return False
        safe_print("Responde S o N.")


def ask_int(prompt: str, default: int, minimum: int = 1, maximum: int = 999) -> int:
    while True:
        raw = input(f"{prompt} [{default}]: ").strip()
        if not raw:
            return default
        try:
            value = int(raw)
            if minimum <= value <= maximum:
                return value
        except ValueError:
            pass
        safe_print(f"Ingresa un número entre {minimum} y {maximum}.")


def safe_available_path(path: Path) -> Path:
    if not path.exists():
        return path
    for number in range(1, 10000):
        candidate = path.with_name(f"{path.stem}_{number:03d}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"No se encontró un nombre libre para {path.name}")


def temporary_path_for(destination: Path) -> Path:
    token = f"{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
    return destination.with_name(f".{destination.name}.{token}.tmp")


def is_hidden(path: Path) -> bool:
    if path.name.startswith("."):
        return True
    if os.name == "nt":
        try:
            import ctypes

            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
            return attrs != -1 and bool(attrs & (0x2 | 0x4))
        except Exception:
            return False
    return False


def has_hidden_component(path: Path, base: Path) -> bool:
    try:
        relative = path.relative_to(base)
    except ValueError:
        relative = path
    return any(part.startswith(".") for part in relative.parts)


def append_log(log_path: Path, text: str, enabled: bool = True) -> None:
    if not enabled:
        return
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{timestamp}] {text}\n")
    except OSError:
        pass


def choose_indexes(count: int, prompt: str, allow_all: bool = True) -> list[int]:
    """Admite: 1,3,5-8 o TODOS."""
    while True:
        raw = input(prompt).strip().lower()
        if allow_all and raw in {"todos", "todo", "all", "*"}:
            return list(range(count))
        if raw in {"0", "cancelar", "c"}:
            return []

        selected: set[int] = set()
        valid = True
        for token in [part.strip() for part in raw.split(",") if part.strip()]:
            if "-" in token:
                pieces = token.split("-", 1)
                if not all(piece.strip().isdigit() for piece in pieces):
                    valid = False
                    break
                start, end = (int(piece.strip()) for piece in pieces)
                if start > end:
                    start, end = end, start
                selected.update(range(start - 1, end))
            elif token.isdigit():
                selected.add(int(token) - 1)
            else:
                valid = False
                break

        if valid and selected and all(0 <= item < count for item in selected):
            return sorted(selected)
        safe_print("Selección inválida. Ejemplo: 1,3,5-8 o TODOS.")


class ByteProgress:
    def __init__(self, total: int, label: str = "") -> None:
        self.total = max(1, total)
        self.label = label
        self.started = time.time()
        self.last_length = 0

    def update(self, current: int) -> None:
        current = min(max(0, current), self.total)
        ratio = current / self.total
        width = 30
        filled = int(width * ratio)
        encoding = (getattr(sys.stdout, "encoding", "") or "").lower()
        full, empty = ("█", "░") if "utf" in encoding else ("#", "-")
        bar = full * filled + empty * (width - filled)
        elapsed = max(0.001, time.time() - self.started)
        speed = current / elapsed
        eta = (self.total - current) / speed if speed else 0
        line = (
            f"[{bar}] {ratio * 100:6.2f}%  "
            f"{format_size(current)}/{format_size(self.total)}  "
            f"ETA {format_duration(eta)}  {self.label[:28]}"
        ).rstrip()
        padding = " " * max(0, self.last_length - len(line))
        with PRINT_LOCK:
            sys.stdout.write("\r" + line + padding)
            sys.stdout.flush()
        self.last_length = len(line)

    def finish(self) -> None:
        self.update(self.total)
        with PRINT_LOCK:
            sys.stdout.write("\n")
            sys.stdout.flush()


# ---------------------------------------------------------------------------
# DEPENDENCIAS OPCIONALES
# ---------------------------------------------------------------------------

def pillow_available() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


def find_7zip() -> str | None:
    candidates = ["7z", "7za", "7zr"]
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found

    if os.name == "nt":
        windows_candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "7-Zip" / "7z.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "7-Zip" / "7z.exe",
        ]
        for candidate in windows_candidates:
            if candidate.is_file():
                return str(candidate)
    return None


def show_dependencies() -> None:
    print_header("DEPENDENCIAS Y COMPATIBILIDAD")
    seven_zip = find_7zip()
    safe_print(f"Python       : {sys.version.split()[0]}")
    safe_print(f"Sistema      : {sys.platform}")
    safe_print(f"Pillow       : {'INSTALADO' if pillow_available() else 'NO INSTALADO (opcional)'}")
    safe_print(f"7-Zip/p7zip  : {seven_zip if seven_zip else 'NO ENCONTRADO (opcional)'}")
    safe_print(f"Carpeta base : {SCRIPT_DIR}")
    safe_print("\nLas funciones normales de ZIP y Split/Join no necesitan paquetes externos.")
    if not pillow_available():
        safe_print("\nPara collages:")
        safe_print("  Windows: py -m pip install pillow")
        safe_print("  Linux:   python3 -m pip install pillow")
    if not seven_zip:
        safe_print("\nPara ZIP con contraseña:")
        safe_print("  Windows: instala 7-Zip desde https://www.7-zip.org/")
        safe_print("  Linux:   sudo apt install p7zip-full")
    pause()


# ---------------------------------------------------------------------------
# ZIP: NÚCLEO Y VERIFICACIÓN
# ---------------------------------------------------------------------------

def verify_zip_python(path: Path) -> tuple[bool, str]:
    try:
        with zipfile.ZipFile(path, "r") as archive:
            bad_member = archive.testzip()
            if bad_member:
                return False, f"Entrada dañada: {bad_member}"
            if not archive.namelist():
                return False, "El ZIP quedó vacío."
        return True, "ZIP verificado correctamente."
    except Exception as exc:
        return False, str(exc)


def create_file_zip_python(
    source: Path,
    destination: Path,
    overwrite: bool = False,
    dry_run: bool = False,
) -> OperationResult:
    if not source.is_file():
        return OperationResult(source, False, "El archivo de origen no existe.")

    destination = destination if overwrite else safe_available_path(destination)
    if dry_run:
        return OperationResult(source, True, "Simulación: no se creó ningún archivo.", destination)

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = temporary_path_for(destination)
    try:
        with zipfile.ZipFile(
            temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True
        ) as archive:
            archive.write(source, arcname=source.name)

        verified, message = verify_zip_python(temporary)
        if not verified:
            temporary.unlink(missing_ok=True)
            return OperationResult(source, False, f"Falló la verificación: {message}")

        os.replace(temporary, destination)
        return OperationResult(source, True, "ZIP creado y verificado.", destination, verified=True)
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        return OperationResult(source, False, str(exc))


def create_file_zip_7zip(
    source: Path,
    destination: Path,
    password: str,
    overwrite: bool = False,
    dry_run: bool = False,
) -> OperationResult:
    executable = find_7zip()
    if not executable:
        return OperationResult(source, False, "No se encontró 7-Zip/p7zip.")
    if not source.is_file():
        return OperationResult(source, False, "El archivo de origen no existe.")
    if not password:
        return OperationResult(source, False, "La contraseña no puede estar vacía.")

    destination = destination if overwrite else safe_available_path(destination)
    if dry_run:
        return OperationResult(source, True, "Simulación con contraseña oculta.", destination)

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = temporary_path_for(destination).with_suffix(".zip")
    command = [
        executable, "a", "-tzip", "-mx=6", f"-p{password}", "-y",
        str(temporary), str(source),
    ]
    test_command = [executable, "t", f"-p{password}", "-y", str(temporary)]
    try:
        process = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
        )
        if process.returncode != 0 or not temporary.exists():
            temporary.unlink(missing_ok=True)
            detail = process.stdout.strip()[-1000:] or f"Código {process.returncode}"
            return OperationResult(source, False, f"7-Zip no pudo comprimir: {detail}")

        test = subprocess.run(
            test_command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
        )
        if test.returncode != 0:
            temporary.unlink(missing_ok=True)
            detail = test.stdout.strip()[-1000:] or f"Código {test.returncode}"
            return OperationResult(source, False, f"El ZIP no pasó la verificación: {detail}")

        os.replace(temporary, destination)
        return OperationResult(source, True, "ZIP protegido y verificado.", destination, verified=True)
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        return OperationResult(source, False, str(exc))


def iter_folder_entries(folder: Path, include_hidden: bool) -> Iterable[Path]:
    for root, directories, files in os.walk(folder):
        root_path = Path(root)
        directories[:] = [
            name for name in directories
            if name not in IGNORED_DIRECTORIES
            and (
                include_hidden
                or not is_hidden(root_path / name)
            )
        ]
        for filename in files:
            path = root_path / filename
            if not include_hidden and (is_hidden(path) or has_hidden_component(path, folder)):
                continue
            yield path


def iter_empty_folders(folder: Path, include_hidden: bool) -> Iterable[Path]:
    """Devuelve carpetas vacías para que no desaparezcan dentro del ZIP."""
    for root, directories, files in os.walk(folder):
        root_path = Path(root)
        directories[:] = [
            name for name in directories
            if name not in IGNORED_DIRECTORIES
            and (
                include_hidden
                or not is_hidden(root_path / name)
            )
        ]
        visible_files = [
            name for name in files
            if include_hidden or not is_hidden(root_path / name)
        ]
        if not directories and not visible_files:
            yield root_path


def create_folder_zip_python(
    folder: Path,
    destination: Path,
    overwrite: bool = False,
    dry_run: bool = False,
    include_hidden: bool = False,
) -> OperationResult:
    if not folder.is_dir():
        return OperationResult(folder, False, "La carpeta de origen no existe.")

    destination = destination if overwrite else safe_available_path(destination)
    if dry_run:
        return OperationResult(folder, True, "Simulación: no se creó ningún archivo.", destination)

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = temporary_path_for(destination)
    try:
        entry_count = 0
        with zipfile.ZipFile(
            temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True
        ) as archive:
            for path in iter_folder_entries(folder, include_hidden):
                if path.resolve() in {destination.resolve(), temporary.resolve()}:
                    continue
                archive.write(path, arcname=path.relative_to(folder.parent))
                entry_count += 1
            for empty_folder in iter_empty_folders(folder, include_hidden):
                archive_name = empty_folder.relative_to(folder.parent).as_posix().rstrip("/") + "/"
                archive.writestr(archive_name, b"")
                entry_count += 1
            if entry_count == 0:
                archive.writestr(folder.name.rstrip("/\\") + "/", b"")

        verified, message = verify_zip_python(temporary)
        if not verified:
            temporary.unlink(missing_ok=True)
            return OperationResult(folder, False, f"Falló la verificación: {message}")
        os.replace(temporary, destination)
        return OperationResult(folder, True, "Carpeta comprimida y verificada.", destination, verified=True)
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        return OperationResult(folder, False, str(exc))


def should_skip_source(
    path: Path,
    base: Path,
    include_hidden: bool,
    include_zips: bool,
    patterns: list[str],
) -> bool:
    if not path.is_file():
        return True
    try:
        if path.resolve() == SCRIPT_PATH:
            return True
    except OSError:
        pass
    if path.name == LOG_NAME:
        return True
    if not include_hidden and (is_hidden(path) or has_hidden_component(path, base)):
        return True
    if not include_zips and path.suffix.lower() == ".zip":
        return True
    return any(
        fnmatch.fnmatch(path.name, pattern) or fnmatch.fnmatch(str(path), pattern)
        for pattern in patterns
    )


def collect_source_files(
    base: Path,
    recursive: bool,
    include_hidden: bool,
    include_zips: bool,
    patterns: list[str],
) -> list[Path]:
    if not base.is_dir():
        return []

    if recursive:
        candidates: list[Path] = []
        for root, directories, files in os.walk(base):
            directories[:] = [
                name for name in directories
                if name not in IGNORED_DIRECTORIES
                and (include_hidden or not name.startswith("."))
            ]
            root_path = Path(root)
            candidates.extend(root_path / filename for filename in files)
    else:
        candidates = list(base.iterdir())

    return sorted(
        (
            path for path in candidates
            if not should_skip_source(path, base, include_hidden, include_zips, patterns)
        ),
        key=lambda item: str(item).lower(),
    )


def print_summary(summary: Summary, log_path: Path | None = None) -> None:
    safe_print("\n" + "=" * 44)
    safe_print("RESUMEN FINAL")
    safe_print("=" * 44)
    safe_print(f"Total      : {summary.total}")
    safe_print(f"Correctos  : {summary.ok}")
    safe_print(f"Fallidos   : {summary.failed}")
    safe_print(f"Omitidos   : {summary.skipped}")
    safe_print(f"Borrados   : {summary.deleted}")
    safe_print(f"Previews   : {summary.previews}")
    if log_path:
        safe_print(f"Log        : {log_path}")
    safe_print("=" * 44)


def common_zip_options() -> tuple[Path, bool, bool, bool, bool, bool, list[str], int]:
    base = ask_path("Carpeta a procesar", SCRIPT_DIR)
    recursive = ask_yes_no("¿Incluir subcarpetas?", False)
    include_hidden = ask_yes_no("¿Incluir archivos ocultos?", False)
    include_zips = ask_yes_no("¿Incluir ZIP existentes?", False)
    overwrite = ask_yes_no("¿Sobrescribir ZIP con el mismo nombre?", False)
    dry_run = ask_yes_no("¿Simular sin crear, borrar ni registrar nada?", False)
    patterns: list[str] = []
    if ask_yes_no("¿Excluir patrones como *.tmp o *.psd?", False):
        raw = input("Patrones separados por coma: ").strip()
        patterns = [item.strip() for item in raw.split(",") if item.strip()]
    workers = ask_int("Cantidad de procesos simultáneos", min(4, MAX_WORKERS), 1, 32)
    return base, recursive, include_hidden, include_zips, overwrite, dry_run, patterns, workers


def run_zip_files(delete_originals: bool = False, password_mode: bool = False) -> None:
    print_header("COMPRIMIR ARCHIVOS INDIVIDUALES")
    if delete_originals:
        safe_print("ADVERTENCIA: los originales solo se borrarán después de verificar cada ZIP.")
        if not ask_yes_no("¿Deseas continuar con el modo de borrado?", False):
            return

    password = ""
    if password_mode:
        if not find_7zip():
            safe_print("No se encontró 7-Zip/p7zip. Revisa la opción 9 del menú.")
            pause()
            return
        password = input("Contraseña del ZIP (no puede quedar vacía): ")
        if not password:
            safe_print("Operación cancelada: no se ingresó contraseña.")
            pause()
            return

    options = common_zip_options()
    base, recursive, include_hidden, include_zips, overwrite, dry_run, patterns, workers = options
    if not base.is_dir():
        safe_print("La carpeta seleccionada no existe.")
        pause()
        return

    files = collect_source_files(base, recursive, include_hidden, include_zips, patterns)
    if not files:
        safe_print("No se encontraron archivos para procesar.")
        pause()
        return

    safe_print(f"\nSe procesarán {len(files)} archivo(s).")
    if not ask_yes_no("¿Confirmar operación?", True):
        return

    log_path = base / LOG_NAME
    summary = Summary(total=len(files))

    def worker(source: Path) -> OperationResult:
        destination = source.with_name(source.name + ".zip")
        if password_mode:
            result = create_file_zip_7zip(source, destination, password, overwrite, dry_run)
        else:
            result = create_file_zip_python(source, destination, overwrite, dry_run)

        if result.ok and result.verified and delete_originals and not dry_run:
            try:
                source.unlink()
                result.deleted = True
                result.message += " Original borrado."
            except OSError as exc:
                result.ok = False
                result.message = f"ZIP correcto, pero no se pudo borrar el original: {exc}"
        return result

    completed = 0
    started = time.time()
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(worker, source): source for source in files}
        for future in as_completed(futures):
            source = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                result = OperationResult(source, False, str(exc))
            completed += 1
            status = "OK" if result.ok else "ERROR"
            safe_print(f"[{completed}/{len(files)}] {status}: {source.name} — {result.message}")
            append_log(
                log_path,
                f"{status} source={source} output={result.output} deleted={result.deleted} message={result.message}",
                enabled=not dry_run,
            )
            if result.ok:
                summary.ok += 1
            else:
                summary.failed += 1
            if result.deleted:
                summary.deleted += 1

    safe_print(f"Tiempo total: {format_duration(time.time() - started)}")
    print_summary(summary, None if dry_run else log_path)
    pause()


# ---------------------------------------------------------------------------
# COLLAGES Y ZIP DE CARPETAS
# ---------------------------------------------------------------------------

def find_images(folder: Path, include_hidden: bool = False) -> list[Path]:
    return [
        path for path in iter_folder_entries(folder, include_hidden)
        if path.suffix.lower() in IMAGE_EXTENSIONS
    ]


def image_information(path: Path) -> dict | None:
    try:
        from PIL import Image

        if path.stat().st_size < 8 * 1024:
            return None
        with Image.open(path) as image:
            width, height = image.size
        if width < 220 or height < 220:
            return None
        score = float(width * height)
        if width >= 1000 and height >= 1000:
            score *= 1.25
        return {
            "path": path,
            "score": score,
            "aspect_bucket": round((width / max(1, height)) * 4) / 4,
        }
    except Exception:
        return None


def select_collage_images(images: list[Path]) -> list[Path]:
    information: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, 8)) as executor:
        for item in executor.map(image_information, images):
            if item:
                information.append(item)
    information.sort(key=lambda item: (-item["score"], str(item["path"]).lower()))

    selected: list[dict] = []
    used_aspects: set[float] = set()
    for item in information:
        if item["aspect_bucket"] not in used_aspects:
            selected.append(item)
            used_aspects.add(item["aspect_bucket"])
        if len(selected) == COLLAGE_SLOTS:
            break
    if len(selected) < COLLAGE_SLOTS:
        used_paths = {item["path"] for item in selected}
        for item in information:
            if item["path"] not in used_paths:
                selected.append(item)
                used_paths.add(item["path"])
            if len(selected) == COLLAGE_SLOTS:
                break
    return [item["path"] for item in selected]


def collage_layout(count: int) -> tuple[int, int, list[tuple[int, int]]]:
    width, height = COLLAGE_CELL
    if count <= 1:
        return 1, 1, [(0, 0)]
    if count == 2:
        return 2, 1, [(0, 0), (width, 0)]
    if count == 3:
        return 3, 1, [(0, 0), (width, 0), (2 * width, 0)]
    if count == 4:
        return 2, 2, [(0, 0), (width, 0), (0, height), (width, height)]
    if count == 5:
        return 3, 2, [
            (0, 0), (width, 0), (2 * width, 0),
            (width // 2, height), (3 * width // 2, height),
        ]
    return 3, 2, [
        (0, 0), (width, 0), (2 * width, 0),
        (0, height), (width, height), (2 * width, height),
    ]


def create_collage(
    images: list[Path], destination: Path, overwrite: bool, dry_run: bool
) -> OperationResult:
    if not pillow_available():
        return OperationResult(destination, False, "Falta Pillow; el ZIP sí puede crearse.")
    if not images:
        return OperationResult(destination, False, "No hay imágenes válidas para el collage.")

    destination = destination if overwrite else safe_available_path(destination)
    if dry_run:
        return OperationResult(destination, True, "Simulación de collage.", destination)

    try:
        from PIL import Image, ImageFile, ImageOps

        ImageFile.LOAD_TRUNCATED_IMAGES = True
        columns, rows, positions = collage_layout(len(images))
        canvas = Image.new(
            "RGB", (columns * COLLAGE_CELL[0], rows * COLLAGE_CELL[1]), "white"
        )
        pasted = 0
        for path, position in zip(images, positions):
            try:
                with Image.open(path) as source_image:
                    corrected = ImageOps.exif_transpose(source_image).convert("RGB")
                    fitted = ImageOps.fit(corrected, COLLAGE_CELL, method=Image.Resampling.LANCZOS)
                    canvas.paste(fitted, position)
                    pasted += 1
            except Exception as exc:
                safe_print(f"Imagen omitida: {path.name} — {exc}")
        if pasted == 0:
            return OperationResult(destination, False, "No se pudo colocar ninguna imagen.")
        canvas.save(destination, "JPEG", quality=COLLAGE_QUALITY, optimize=True)
        return OperationResult(destination, True, "Collage creado.", destination, verified=True)
    except Exception as exc:
        return OperationResult(destination, False, str(exc))


def collect_subfolders(base: Path, include_hidden: bool) -> list[Path]:
    if not base.is_dir():
        return []
    return sorted(
        (
            path for path in base.iterdir()
            if path.is_dir()
            and path.name not in IGNORED_DIRECTORIES
            and (include_hidden or not is_hidden(path))
        ),
        key=lambda path: path.name.lower(),
    )


def run_zip_folders(with_collage: bool = False) -> None:
    print_header("COMPRIMIR CARPETAS" + (" + COLLAGE JPG" if with_collage else ""))
    base = ask_path("Carpeta que contiene las subcarpetas", SCRIPT_DIR)
    if not base.is_dir():
        safe_print("La carpeta seleccionada no existe.")
        pause()
        return
    include_hidden = ask_yes_no("¿Incluir carpetas y archivos ocultos?", False)
    overwrite = ask_yes_no("¿Sobrescribir ZIP/JPG existentes?", False)
    dry_run = ask_yes_no("¿Simular sin crear ni registrar nada?", False)
    folders = collect_subfolders(base, include_hidden)
    if not folders:
        safe_print("No se encontraron subcarpetas para procesar.")
        pause()
        return

    safe_print("\nSubcarpetas encontradas:")
    for index, folder in enumerate(folders, 1):
        safe_print(f"{index:3d}. {folder.name}")
    indexes = choose_indexes(
        len(folders), "Selecciona números, rangos, TODOS o 0 para cancelar: "
    )
    selected = [folders[index] for index in indexes]
    if not selected:
        return

    log_path = base / LOG_NAME
    summary = Summary(total=len(selected))
    for number, folder in enumerate(selected, 1):
        safe_print(f"\n[{number}/{len(selected)}] Procesando: {folder.name}")
        if with_collage:
            images = select_collage_images(find_images(folder, include_hidden))
            preview = create_collage(images, base / f"{folder.name}.jpg", overwrite, dry_run)
            if preview.ok:
                summary.previews += 1
                safe_print(f"  Collage: OK — {preview.output}")
            else:
                safe_print(f"  Collage: OMITIDO — {preview.message}")
            append_log(
                log_path, f"COLLAGE folder={folder} ok={preview.ok} message={preview.message}",
                enabled=not dry_run,
            )

        result = create_folder_zip_python(
            folder, base / f"{folder.name}.zip", overwrite, dry_run, include_hidden
        )
        status = "OK" if result.ok else "ERROR"
        safe_print(f"  ZIP: {status} — {result.message}")
        append_log(
            log_path, f"{status}_FOLDER source={folder} output={result.output} message={result.message}",
            enabled=not dry_run,
        )
        if result.ok:
            summary.ok += 1
        else:
            summary.failed += 1

    print_summary(summary, None if dry_run else log_path)
    pause()


# ---------------------------------------------------------------------------
# SPLIT: DIVIDIR ARCHIVOS CON MANIFIESTO SHA-256
# ---------------------------------------------------------------------------

def select_part_size() -> int:
    safe_print("\nTamaño máximo de cada parte:")
    safe_print("1. 700 MB")
    safe_print("2. 1 GB")
    safe_print("3. 2 GB")
    safe_print("4. 3900 MB — recomendado para memorias FAT32")
    safe_print("5. Personalizado en MB")
    while True:
        choice = input("Opción: ").strip()
        presets = {
            "1": 700 * 1024**2,
            "2": 1 * 1024**3,
            "3": 2 * 1024**3,
            "4": 3900 * 1024**2,
        }
        if choice in presets:
            return presets[choice]
        if choice == "5":
            raw = input("Tamaño personalizado en MB: ").strip().replace(",", ".")
            try:
                value = float(raw)
                if value > 0:
                    return int(value * 1024**2)
            except ValueError:
                pass
        safe_print("Opción inválida.")


def split_output_folder(source: Path) -> Path:
    return source.parent / f"{source.name}_partes"


def manifest_path_for(source: Path, output_folder: Path) -> Path:
    return output_folder / f"{source.name}.parts.json"


def exact_part_files(source: Path, output_folder: Path) -> list[Path]:
    pattern = re.compile(rf"^{re.escape(source.name)}\.part\d{{3,}}$")
    if not output_folder.is_dir():
        return []
    return sorted(
        (path for path in output_folder.iterdir() if path.is_file() and pattern.match(path.name)),
        key=lambda path: path.name.lower(),
    )


def split_file(
    source: Path,
    part_size: int,
    overwrite: bool = False,
    progress_callback: Callable[[int], None] | None = None,
) -> OperationResult:
    if not source.is_file():
        return OperationResult(source, False, "El archivo no existe.")
    file_size = source.stat().st_size
    if file_size == 0:
        return OperationResult(source, False, "El archivo está vacío.")
    if part_size <= 0:
        return OperationResult(source, False, "El tamaño de parte es inválido.")

    output_folder = split_output_folder(source)
    existing = exact_part_files(source, output_folder)
    manifest_path = manifest_path_for(source, output_folder)
    if (existing or manifest_path.exists()) and not overwrite:
        return OperationResult(
            source, False, "Ya existen partes previas; activa sobrescritura para reemplazarlas.",
            output_folder,
        )

    output_folder.mkdir(parents=True, exist_ok=True)
    free_space = shutil.disk_usage(output_folder).free
    if free_space < file_size:
        return OperationResult(
            source, False,
            f"Espacio insuficiente: se necesitan {format_size(file_size)} y hay {format_size(free_space)}.",
            output_folder,
        )

    if overwrite:
        for old_part in existing:
            old_part.unlink(missing_ok=True)
        manifest_path.unlink(missing_ok=True)

    total_parts = math.ceil(file_size / part_size)
    original_hash = hashlib.sha256()
    parts_manifest: list[dict] = []
    processed = 0
    current_temporary: Path | None = None

    try:
        with source.open("rb", buffering=READ_BUFFER) as input_file:
            for number in range(1, total_parts + 1):
                part_name = f"{source.name}.part{number:03d}"
                part_path = output_folder / part_name
                current_temporary = temporary_path_for(part_path)
                bytes_for_part = min(part_size, file_size - processed)
                written = 0
                part_hash = hashlib.sha256()
                with current_temporary.open("wb", buffering=READ_BUFFER) as output_file:
                    while written < bytes_for_part:
                        chunk = input_file.read(min(READ_BUFFER, bytes_for_part - written))
                        if not chunk:
                            raise IOError("El archivo terminó antes del tamaño esperado.")
                        output_file.write(chunk)
                        original_hash.update(chunk)
                        part_hash.update(chunk)
                        written += len(chunk)
                        processed += len(chunk)
                        if progress_callback:
                            progress_callback(processed)
                os.replace(current_temporary, part_path)
                current_temporary = None
                parts_manifest.append({
                    "number": number,
                    "name": part_name,
                    "size": written,
                    "sha256": part_hash.hexdigest(),
                })

        if processed != file_size:
            raise IOError(f"Se procesaron {processed} bytes, pero se esperaban {file_size}.")

        manifest = {
            "format": "ARCHIVOS_TOOLBOX_PRO_PARTS",
            "format_version": 1,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "original_name": source.name,
            "original_size": file_size,
            "original_sha256": original_hash.hexdigest(),
            "part_size": part_size,
            "part_count": total_parts,
            "parts": parts_manifest,
        }
        temporary_manifest = temporary_path_for(manifest_path)
        with temporary_manifest.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary_manifest, manifest_path)
        return OperationResult(
            source, True,
            f"División completada: {total_parts} parte(s) con manifiesto SHA-256.",
            output_folder, verified=True,
        )
    except Exception as exc:
        if current_temporary:
            current_temporary.unlink(missing_ok=True)
        return OperationResult(source, False, str(exc), output_folder)


def find_large_files(folder: Path, minimum_size: int, recursive: bool) -> list[Path]:
    if not folder.is_dir():
        return []
    iterator = folder.rglob("*") if recursive else folder.iterdir()
    found: list[Path] = []
    for path in iterator:
        try:
            if (
                path.is_file()
                and path.resolve() != SCRIPT_PATH
                and path.stat().st_size >= minimum_size
                and ".part" not in path.suffix.lower()
            ):
                found.append(path)
        except OSError:
            continue
    return sorted(found, key=lambda path: (-path.stat().st_size, str(path).lower()))


def run_split() -> None:
    print_header("DIVIDIR ARCHIVOS GRANDES")
    safe_print("1. Elegir un archivo manualmente")
    safe_print("2. Buscar archivos grandes en una carpeta")
    safe_print("0. Volver")
    choice = input("Opción: ").strip()
    selected: list[Path] = []

    if choice == "1":
        source = ask_path("Archivo a dividir")
        if not source.is_file():
            safe_print("El archivo seleccionado no existe.")
            pause()
            return
        selected = [source]
    elif choice == "2":
        folder = ask_path("Carpeta a revisar", SCRIPT_DIR)
        recursive = ask_yes_no("¿Buscar también en subcarpetas?", False)
        default_mb = int(DEFAULT_LARGE_FILE_SIZE / 1024**2)
        minimum_mb = ask_int("Tamaño mínimo en MB", default_mb, 1, 10_000_000)
        found = find_large_files(folder, minimum_mb * 1024**2, recursive)
        if not found:
            safe_print("No se encontraron archivos con ese tamaño mínimo.")
            pause()
            return
        safe_print("\nArchivos encontrados:")
        for index, path in enumerate(found, 1):
            safe_print(f"{index:3d}. {path.name} — {format_size(path.stat().st_size)}")
        indexes = choose_indexes(
            len(found), "Selecciona números, rangos, TODOS o 0 para cancelar: "
        )
        selected = [found[index] for index in indexes]
    else:
        return

    if not selected:
        return
    part_size = select_part_size()
    overwrite = ask_yes_no("¿Reemplazar partes anteriores de estos mismos archivos?", False)
    workers = 1
    if len(selected) > 1:
        workers = ask_int("Archivos procesados simultáneamente", min(2, MAX_WORKERS), 1, 8)

    summary = Summary(total=len(selected))
    if len(selected) == 1:
        source = selected[0]
        progress = ByteProgress(source.stat().st_size, source.name)
        result = split_file(source, part_size, overwrite, progress.update)
        if result.ok:
            progress.finish()
            summary.ok = 1
        else:
            safe_print("")
            summary.failed = 1
        safe_print(f"{'OK' if result.ok else 'ERROR'}: {result.message}")
        if result.output:
            safe_print(f"Salida: {result.output}")
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(split_file, source, part_size, overwrite, None): source
                for source in selected
            }
            for future in as_completed(futures):
                source = futures[future]
                try:
                    result = future.result()
                except Exception as exc:
                    result = OperationResult(source, False, str(exc))
                safe_print(f"{'OK' if result.ok else 'ERROR'}: {source.name} — {result.message}")
                if result.ok:
                    summary.ok += 1
                else:
                    summary.failed += 1
    print_summary(summary)
    pause()


# ---------------------------------------------------------------------------
# JOIN: DETECTAR, UNIR Y VERIFICAR PARTES
# ---------------------------------------------------------------------------

PART_PATTERN = re.compile(r"^(?P<base>.+)\.part(?P<number>\d{3,})$", re.IGNORECASE)


def load_manifest(folder: Path, base_name: str) -> dict | None:
    path = folder / f"{base_name}.parts.json"
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict) and data.get("format") == "ARCHIVOS_TOOLBOX_PRO_PARTS":
            return data
    except (OSError, json.JSONDecodeError):
        return None
    return None


def discover_part_groups(base: Path, recursive: bool) -> list[PartGroup]:
    folders = [base]
    if recursive:
        folders.extend(path for path in base.rglob("*") if path.is_dir())

    groups: list[PartGroup] = []
    for folder in folders:
        grouped: dict[str, list[tuple[int, Path]]] = {}
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for path in entries:
            if not path.is_file():
                continue
            match = PART_PATTERN.match(path.name)
            if not match:
                continue
            grouped.setdefault(match.group("base"), []).append(
                (int(match.group("number")), path)
            )

        for base_name, parts in grouped.items():
            parts.sort(key=lambda item: item[0])
            numbers = [number for number, _ in parts]
            expected = list(range(1, len(parts) + 1))
            issue = "" if numbers == expected else "Faltan partes o la numeración no comienza en 001."
            manifest = load_manifest(folder, base_name)
            if manifest and not issue:
                expected_count = manifest.get("part_count")
                if expected_count != len(parts):
                    issue = f"El manifiesto espera {expected_count} partes y se encontraron {len(parts)}."
            groups.append(PartGroup(folder, base_name, parts, manifest, issue))
    return sorted(groups, key=lambda group: (str(group.folder).lower(), group.base_name.lower()))


def default_join_destination(group: PartGroup) -> Path:
    original_name = (
        str(group.manifest.get("original_name"))
        if group.manifest and group.manifest.get("original_name")
        else group.base_name
    )
    parent = group.folder.parent
    return parent / f"RECONSTRUIDO_{original_name}"


def join_part_group(
    group: PartGroup,
    destination: Path,
    overwrite: bool = False,
    progress_callback: Callable[[int], None] | None = None,
) -> OperationResult:
    if group.issue:
        return OperationResult(group.folder, False, group.issue)
    if destination.exists() and not overwrite:
        destination = safe_available_path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = temporary_path_for(destination)

    expected_parts: dict[str, dict] = {}
    if group.manifest:
        expected_parts = {
            str(item.get("name")): item for item in group.manifest.get("parts", [])
        }

    total_size = sum(path.stat().st_size for _, path in group.parts)
    processed = 0
    output_hash = hashlib.sha256()
    try:
        with temporary.open("wb", buffering=READ_BUFFER) as output_file:
            for _, part_path in group.parts:
                part_hash = hashlib.sha256()
                part_bytes = 0
                with part_path.open("rb", buffering=READ_BUFFER) as input_file:
                    while True:
                        chunk = input_file.read(READ_BUFFER)
                        if not chunk:
                            break
                        output_file.write(chunk)
                        output_hash.update(chunk)
                        part_hash.update(chunk)
                        part_bytes += len(chunk)
                        processed += len(chunk)
                        if progress_callback:
                            progress_callback(processed)

                expected = expected_parts.get(part_path.name)
                if expected:
                    if expected.get("size") != part_bytes:
                        raise IOError(f"Tamaño incorrecto en {part_path.name}.")
                    if expected.get("sha256") != part_hash.hexdigest():
                        raise IOError(f"Hash SHA-256 incorrecto en {part_path.name}.")

        verified = False
        if group.manifest:
            expected_size = group.manifest.get("original_size")
            expected_hash = group.manifest.get("original_sha256")
            if expected_size != processed:
                raise IOError(f"Tamaño final incorrecto: {processed} de {expected_size} bytes.")
            if expected_hash != output_hash.hexdigest():
                raise IOError("El SHA-256 final no coincide con el archivo original.")
            verified = True
        elif processed != total_size:
            raise IOError("El tamaño reconstruido no coincide con la suma de las partes.")

        os.replace(temporary, destination)
        message = (
            "Archivo reconstruido y verificado por SHA-256."
            if verified else
            "Archivo reconstruido; no había manifiesto para verificarlo contra el original."
        )
        return OperationResult(group.folder, True, message, destination, verified=verified)
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        return OperationResult(group.folder, False, str(exc))


def delete_verified_parts(group: PartGroup) -> tuple[bool, str]:
    try:
        for _, path in group.parts:
            path.unlink()
        manifest_path = group.folder / f"{group.base_name}.parts.json"
        manifest_path.unlink(missing_ok=True)
        try:
            group.folder.rmdir()
        except OSError:
            pass
        return True, "Partes verificadas eliminadas."
    except OSError as exc:
        return False, f"No se pudieron eliminar todas las partes: {exc}"


def run_join() -> None:
    print_header("UNIR Y VERIFICAR PARTES")
    folder = ask_path("Carpeta donde buscar partes", SCRIPT_DIR)
    if not folder.is_dir():
        safe_print("La carpeta seleccionada no existe.")
        pause()
        return
    recursive = ask_yes_no("¿Buscar también dentro de subcarpetas?", True)
    groups = discover_part_groups(folder, recursive)
    if not groups:
        safe_print("No se encontraron conjuntos de partes.")
        pause()
        return

    safe_print("\nConjuntos encontrados:")
    for index, group in enumerate(groups, 1):
        size = sum(path.stat().st_size for _, path in group.parts)
        validation = "INVÁLIDO" if group.issue else ("SHA-256" if group.manifest else "SIN MANIFIESTO")
        safe_print(
            f"{index:3d}. {group.base_name} — {len(group.parts)} partes — "
            f"{format_size(size)} — {validation}"
        )
        if group.issue:
            safe_print(f"     {group.issue}")

    indexes = choose_indexes(
        len(groups), "Selecciona números, rangos, TODOS o 0 para cancelar: "
    )
    selected = [groups[index] for index in indexes]
    if not selected:
        return

    overwrite = ask_yes_no("¿Sobrescribir reconstrucciones con el mismo nombre?", False)
    delete_after = ask_yes_no(
        "¿Borrar las partes después de una verificación SHA-256 exitosa?", False
    )
    summary = Summary(total=len(selected))
    for number, group in enumerate(selected, 1):
        destination = default_join_destination(group)
        total_size = sum(path.stat().st_size for _, path in group.parts)
        safe_print(f"\n[{number}/{len(selected)}] Reconstruyendo: {group.base_name}")
        progress = ByteProgress(total_size, group.base_name)
        result = join_part_group(group, destination, overwrite, progress.update)
        if result.ok:
            progress.finish()
            summary.ok += 1
            safe_print(f"OK: {result.message}")
            safe_print(f"Salida: {result.output}")
            if delete_after and result.verified:
                deleted, message = delete_verified_parts(group)
                safe_print(message)
                if deleted:
                    summary.deleted += len(group.parts)
            elif delete_after:
                safe_print("Las partes se conservaron porque no había verificación SHA-256 completa.")
        else:
            safe_print("")
            safe_print(f"ERROR: {result.message}")
            summary.failed += 1
    print_summary(summary)
    pause()


# ---------------------------------------------------------------------------
# FLUJO COMBINADO: COMPRIMIR Y DIVIDIR
# ---------------------------------------------------------------------------

def run_zip_then_split() -> None:
    print_header("COMPRIMIR Y DIVIDIR UN ARCHIVO")
    source = ask_path("Archivo a comprimir")
    if not source.is_file():
        safe_print("El archivo seleccionado no existe.")
        pause()
        return
    overwrite = ask_yes_no("¿Sobrescribir ZIP/partes anteriores?", False)
    part_size = select_part_size()
    destination = source.with_name(source.name + ".zip")

    safe_print("\nPaso 1 de 2: creando y verificando el ZIP...")
    zip_result = create_file_zip_python(source, destination, overwrite, False)
    if not zip_result.ok or not zip_result.output:
        safe_print(f"ERROR: {zip_result.message}")
        pause()
        return
    safe_print(f"OK: {zip_result.output}")

    safe_print("\nPaso 2 de 2: dividiendo el ZIP...")
    zip_size = zip_result.output.stat().st_size
    progress = ByteProgress(zip_size, zip_result.output.name)
    split_result = split_file(zip_result.output, part_size, overwrite, progress.update)
    if split_result.ok:
        progress.finish()
        safe_print(f"OK: {split_result.message}")
        safe_print(f"Partes: {split_result.output}")
        safe_print(f"ZIP completo conservado en: {zip_result.output}")
    else:
        safe_print("")
        safe_print(f"ERROR al dividir: {split_result.message}")
        safe_print(f"El ZIP completo se conservó en: {zip_result.output}")
    pause()


# ---------------------------------------------------------------------------
# MENÚ PRINCIPAL
# ---------------------------------------------------------------------------

def show_main_menu() -> None:
    print_header()
    safe_print("1. Comprimir archivos individuales")
    safe_print("2. Comprimir archivos y BORRAR originales después de verificar")
    safe_print("3. Comprimir archivos con contraseña (7-Zip)")
    safe_print("4. Comprimir carpetas completas")
    safe_print("5. Comprimir carpetas + collage JPG")
    safe_print("6. Dividir archivos grandes (SPLIT + SHA-256)")
    safe_print("7. Unir y verificar partes (JOIN + SHA-256)")
    safe_print("8. Comprimir un archivo y dividir el ZIP")
    safe_print("9. Verificar dependencias y compatibilidad")
    safe_print("0. Salir")
    safe_print("=" * 78)


def main() -> None:
    while True:
        show_main_menu()
        try:
            option = input("Selecciona una opción: ").strip()
        except EOFError:
            break

        if option == "1":
            run_zip_files()
        elif option == "2":
            run_zip_files(delete_originals=True)
        elif option == "3":
            run_zip_files(password_mode=True)
        elif option == "4":
            run_zip_folders()
        elif option == "5":
            run_zip_folders(with_collage=True)
        elif option == "6":
            run_split()
        elif option == "7":
            run_join()
        elif option == "8":
            run_zip_then_split()
        elif option == "9":
            show_dependencies()
        elif option == "0":
            safe_print("\nPrograma cerrado.")
            break
        else:
            safe_print("Opción inválida.")
            pause()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        safe_print("\n\nOperación cancelada por el usuario.")
        raise SystemExit(130)
