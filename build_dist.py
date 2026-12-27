#!/usr/bin/env python3
"""Construye dist\\Instalar-Cohere-Transcribe.exe, un instalador de un solo archivo.

El instalador contiene un Python 3.13 embebido (sin instalacion previa en el
equipo destino), las dependencias fijadas en requirements.lock, el modelo local
y los archivos del programa. Se genera con herramientas de Windows (uv y el csc
de .NET Framework), sin PyInstaller ni dependencias extra de Python.

Uso:
    .venv\\Scripts\\python.exe build_dist.py
    hacer_dist.bat
"""

from __future__ import annotations

import argparse
import hashlib
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import time
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent
BUILD = ROOT / "build"
CACHE = BUILD / "cache"
STAGE = BUILD / "stage"
DIST = ROOT / "dist"

PYTHON_VERSION = "3.13.9"
PYTHON_EMBED_NAME = f"python-{PYTHON_VERSION}-embed-amd64.zip"
PYTHON_EMBED_URL = (
    f"https://www.python.org/ftp/python/{PYTHON_VERSION}/{PYTHON_EMBED_NAME}"
)
PYTHON_EMBED_SHA256 = "91d828c2da3a029b41699e918674a0cb379c02cf20dab9c501306885f837402a"

APP_NAME = "El escribano"
EXE_NAME = "Instalar-El-Escribano.exe"
MODEL_DIR = "cohere-transcribe-2.0-nano"
ICON_NAME = "ElEscribano.ico"


def human_size(num: float) -> str:
    return f"{num / (1024 * 1024):.1f} MB"


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def run(cmd: list[str], *, cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None) -> None:
    print("$", " ".join(f'"{part}"' if " " in part else part for part in cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def fresh_dir(path: pathlib.Path) -> None:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)


def find_tool(*candidates: str) -> str:
    for candidate in candidates:
        if not candidate:
            continue
        found = shutil.which(candidate)
        if found:
            return found
        path = pathlib.Path(candidate)
        if path.is_file():
            return str(path)
    return ""


def find_uv() -> str:
    uv = find_tool("uv", str(ROOT / ".venv" / "Scripts" / "uv.exe"))
    if not uv:
        raise SystemExit(
            "No se encontro 'uv'. Instalalo o anade su carpeta al PATH y vuelve a intentarlo."
        )
    return uv


def find_csc() -> str:
    csc = find_tool(
        os.environ.get("CSC", ""),
        r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
        r"C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe",
    )
    if not csc:
        raise SystemExit(
            "No se encontro csc.exe de .NET Framework (viene con Windows). "
            "Instala .NET Framework 4.8 o define la variable CSC."
        )
    return csc


def download_python() -> pathlib.Path:
    CACHE.mkdir(parents=True, exist_ok=True)
    target = CACHE / PYTHON_EMBED_NAME
    if target.exists() and sha256_file(target) == PYTHON_EMBED_SHA256:
        print(f"Python embebido en cache: {target}")
        return target
    print(f"Descargando {PYTHON_EMBED_URL} ...")
    temp = target.with_suffix(target.suffix + ".part")
    req = urllib.request.Request(PYTHON_EMBED_URL, headers={"User-Agent": "CohereTranscribe-build"})
    with urllib.request.urlopen(req, timeout=120) as response, temp.open("wb") as out:
        shutil.copyfileobj(response, out)
    digest = sha256_file(temp)
    if digest != PYTHON_EMBED_SHA256:
        temp.unlink(missing_ok=True)
        raise SystemExit(f"SHA256 inesperado para el Python embebido: {digest}")
    temp.replace(target)
    return target


def prepare_runtime() -> None:
    runtime = STAGE / "runtime"
    python_zip = download_python()
    print("Extrayendo Python embebido...")
    with zipfile.ZipFile(python_zip) as zf:
        zf.extractall(runtime)

    # El _pth del zip embebido aísla el entorno; lo abrimos a nuestro site-packages.
    (runtime / "python313._pth").write_text(
        "python313.zip\n.\nLib\\site-packages\nimport site\n", encoding="ascii"
    )
    site = runtime / "Lib" / "site-packages"
    site.mkdir(parents=True, exist_ok=True)

    print("Instalando dependencias fijadas en requirements.lock con uv...")
    run(
        [
            find_uv(), "pip", "install",
            "--target", str(site),
            "--python-version", "3.13",
            "--python-platform", "windows",
            "--only-binary=:all:",
            "--index-strategy", "unsafe-best-match",
            "--index-url", "https://pypi.org/simple",
            "--extra-index-url", "https://download.pytorch.org/whl/cpu",
            "--link-mode", "copy",
            "-r", str(ROOT / "requirements.lock"),
        ],
        cwd=ROOT,
    )

    for cache_dir in list(site.rglob("__pycache__")):
        shutil.rmtree(cache_dir, ignore_errors=True)
    for pyc in site.rglob("*.pyc"):
        try:
            pyc.unlink()
        except OSError:
            pass


def copy_app() -> str:
    print("Copiando programa y modelo...")
    shutil.copy2(ROOT / "dictado.py", STAGE / "dictado.py")
    shutil.copy2(ROOT / "dictado_qt.py", STAGE / "dictado_qt.py")
    shutil.copy2(ROOT / "README.md", STAGE / "README.md")
    shutil.copy2(ROOT / "packaging" / "Dictar.bat", STAGE / "Dictar.bat")
    shutil.copy2(ROOT / "packaging" / "Desinstalar.bat", STAGE / "Desinstalar.bat")
    icon = ROOT / "packaging" / ICON_NAME
    if not icon.is_file():
        raise SystemExit(f"Falta el icono: {icon} (generalo con packaging/make_icon.py)")
    shutil.copy2(icon, STAGE / ICON_NAME)

    model_src = ROOT / "models" / MODEL_DIR
    if not model_src.is_dir():
        raise SystemExit(f"Falta el modelo local: {model_src}")
    shutil.copytree(model_src, STAGE / "models" / MODEL_DIR)

    version = "0.1.0"
    pyproject = ROOT / "pyproject.toml"
    if pyproject.exists():
        for line in pyproject.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("version") and "=" in stripped:
                version = stripped.split("=", 1)[1].strip().strip("\"'")
                break
    (STAGE / "VERSION.txt").write_text(f"{version}\n", encoding="utf-8")
    return version


def clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP"):
        env.pop(key, None)
    env["PYTHONNOUSERSITE"] = "1"
    return env


def smoke_test(app_dir: pathlib.Path) -> None:
    """Arranca el dictado con el Python embebido y carga el modelo de verdad."""
    python_exe = app_dir / "runtime" / "python.exe"
    if not python_exe.is_file():
        raise SystemExit(f"No existe {python_exe}")
    if not (app_dir / "runtime" / "pythonw.exe").is_file():
        raise SystemExit(f"No existe {app_dir / 'runtime' / 'pythonw.exe'}")

    script = r"""
import importlib.util, os, pathlib, sys
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
root = pathlib.Path.cwd()
sys.path.insert(0, str(root))
spec = importlib.util.spec_from_file_location("dictado", root / "dictado.py")
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)
import numpy as np, torch, transformers, sounddevice, soundfile, keyboard
tr = d.Transcriber(str(root / "models" / "cohere-transcribe-2.0-nano"), "es", "verbatim")
out = tr(np.zeros(24000, dtype=np.float32))
import PySide6
from PySide6.QtWidgets import QApplication
import dictado_qt
app = QApplication([])
widget = dictado_qt.FloatingDictationWidget(dictado_qt.parse_args([]))
widget.set_state("listening")
widget.set_state("paused")
widget.set_state("listening")
widget.show()
app.processEvents()
widget.close()
app.processEvents()
print("SMOKE_OK", sys.version.split()[0], torch.__version__, transformers.__version__,
      PySide6.__version__, repr(out[:40]))
"""
    env = clean_env()
    run([str(python_exe), "-c", script], cwd=app_dir, env=env)

    # Prueba el script tal cual lo arranca Dictar.exe (con el _pth aislado del
    # Python embebido y desde otra carpeta): asi se detecta si falla algun
    # import local como dictado.py.
    env_check = clean_env()
    env_check["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run(
        [str(python_exe), str(app_dir / "dictado_qt.py"), "--check"],
        cwd=pathlib.Path(os.environ.get("TEMP", ".")),
        env=env_check,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or "QT_CHECK_OK" not in result.stdout:
        raise SystemExit(
            "dictado_qt.py fallo al arrancarlo como script:\n"
            + result.stdout + "\n" + result.stderr
        )
    print(" ", result.stdout.strip())


def compile_launcher() -> pathlib.Path:
    print("Compilando el lanzador sin consola (Dictar.exe)...")
    out = BUILD / "Dictar.exe"
    csc = find_csc()
    run(
        [
            csc,
            "/nologo",
            "/target:winexe",
            "/optimize+",
            "/platform:anycpu",
            f"/out:{out}",
            f"/win32icon:{ROOT / 'packaging' / ICON_NAME}",
            "/reference:System.dll",
            "/reference:System.Windows.Forms.dll",
            "/reference:System.Drawing.dll",
            str(ROOT / "packaging" / "launcher.cs"),
        ],
        cwd=ROOT,
    )
    return out


def compile_stub() -> pathlib.Path:
    print("Compilando el instalador (csc)...")
    stub = BUILD / "installer_stub.exe"
    csc = find_csc()
    run(
        [
            csc,
            "/nologo",
            "/target:winexe",
            "/optimize+",
            "/platform:anycpu",
            f"/out:{stub}",
            f"/win32icon:{ROOT / 'packaging' / ICON_NAME}",
            "/reference:System.dll",
            "/reference:System.Core.dll",
            "/reference:System.Windows.Forms.dll",
            "/reference:System.Drawing.dll",
            "/reference:System.IO.Compression.dll",
            "/reference:System.IO.Compression.FileSystem.dll",
            str(ROOT / "packaging" / "installer_stub.cs"),
        ],
        cwd=ROOT,
    )
    return stub


def build_payload() -> pathlib.Path:
    payload = BUILD / "payload.zip"
    files = sorted(p for p in STAGE.rglob("*") if p.is_file())
    raw_total = sum(p.stat().st_size for p in files)
    print(f"Comprimiendo {len(files)} archivos ({human_size(raw_total)})...")
    started = time.time()
    with zipfile.ZipFile(payload, "w", allowZip64=False) as zf:
        for index, path in enumerate(files, 1):
            arcname = path.relative_to(STAGE).as_posix()
            size = path.stat().st_size
            # El modelo es grande: nivel 1 comprime casi igual y tarda mucho menos.
            level = 1 if size > 64 * 1024 * 1024 else 6
            zf.write(path, arcname, compress_type=zipfile.ZIP_DEFLATED, compresslevel=level)
            if index % 50 == 0 or index == len(files):
                print(f"  {index}/{len(files)} archivos", flush=True)
    print(
        f"ZIP: {human_size(payload.stat().st_size)} "
        f"({human_size(raw_total)} sin comprimir) en {time.time() - started:.1f}s"
    )
    return payload


def assemble(stub: pathlib.Path, payload: pathlib.Path) -> pathlib.Path:
    DIST.mkdir(parents=True, exist_ok=True)
    for old in DIST.glob("Instalar-*.exe"):
        try:
            old.unlink()
        except OSError:
            pass
    exe = DIST / EXE_NAME
    print(f"Generando {exe} ...")
    with exe.open("wb") as out:
        for part_path in (stub, payload):
            with part_path.open("rb") as part:
                shutil.copyfileobj(part, out, length=1024 * 1024)
        out.write(struct.pack("<Q", payload.stat().st_size))
    return exe


def verify_installer(exe: pathlib.Path) -> None:
    verify_dir = BUILD / "verify-install"
    shortcuts_dir = BUILD / "verify-shortcuts"
    fresh_dir(verify_dir)
    fresh_dir(shortcuts_dir)
    print("Verificando el instalador final en modo silencioso...")
    env = clean_env()
    result = subprocess.run(
        [
            str(exe), "--silent",
            "--dir", str(verify_dir),
            "--shortcut-dir", str(shortcuts_dir),
            "--no-run",
        ],
        cwd=ROOT,
        env=env,
    )
    if result.returncode != 0:
        log = pathlib.Path(os.environ.get("TEMP", ".")) / "ElEscribano-setup-error.log"
        detail = log.read_text(encoding="utf-8", errors="replace") if log.exists() else "(sin log)"
        raise SystemExit(f"El instalador fallo con codigo {result.returncode}:\n{detail}")

    required = [
        verify_dir / "Dictar.exe",
        verify_dir / "Dictar.bat",
        verify_dir / "Desinstalar.bat",
        verify_dir / "dictado.py",
        verify_dir / "dictado_qt.py",
        verify_dir / ICON_NAME,
        verify_dir / "runtime" / "python.exe",
        verify_dir / "runtime" / "pythonw.exe",
        verify_dir / "models" / MODEL_DIR / "model.safetensors",
        shortcuts_dir / f"{APP_NAME}.lnk",
    ]
    missing = [str(p) for p in required if not p.exists()]
    if missing:
        raise SystemExit("Faltan archivos tras extraer:\n" + "\n".join(missing))

    installed_model = verify_dir / "models" / MODEL_DIR / "model.safetensors"
    original_model = ROOT / "models" / MODEL_DIR / "model.safetensors"
    if sha256_file(installed_model) != sha256_file(original_model):
        raise SystemExit("El modelo extraido no coincide con el original.")

    # El acceso directo debe lanzar Dictar.exe (sin ventana de terminal).
    lnk = shortcuts_dir / f"{APP_NAME}.lnk"
    ps = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{str(lnk).replace(chr(39), chr(39) * 2)}'); "
        "[Console]::Out.Write($s.TargetPath)"
    )
    target = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    expected = str((verify_dir / "Dictar.exe").resolve())
    if os.path.normcase(os.path.abspath(target)) != os.path.normcase(expected):
        raise SystemExit(f"El acceso directo apunta a '{target}' en vez de '{expected}'.")

    smoke_test(verify_dir)


def cleanup() -> None:
    for path in (
        STAGE,
        BUILD / "payload.zip",
        BUILD / "verify-install",
        BUILD / "verify-shortcuts",
        BUILD / "installer_stub.exe",
        BUILD / "Dictar.exe",
    ):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            try:
                path.unlink()
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Construye el instalador de un solo archivo en dist\\")
    parser.add_argument("--keep-build", action="store_true",
                        help="conservar build\\stage, payload.zip y la verificacion")
    args = parser.parse_args(argv)

    if sys.platform != "win32":
        raise SystemExit("Este pipeline genera un instalador para Windows y debe ejecutarse en Windows.")
    if not (ROOT / "requirements.lock").is_file():
        raise SystemExit("Falta requirements.lock")

    started = time.time()
    BUILD.mkdir(exist_ok=True)
    print("== 1/6 Preparando Python embebido y dependencias ==")
    fresh_dir(STAGE)
    try:
        prepare_runtime()
        version = copy_app()
        print("== 2/6 Probando el programa con el Python embebido ==")
        smoke_test(STAGE)
        print(f"== 3/6 Compilando Dictar.exe y el instalador (version {version}) ==")
        launcher = compile_launcher()
        shutil.copy2(launcher, STAGE / "Dictar.exe")
        stub = compile_stub()
        print("== 4/6 Comprimiendo el paquete ==")
        payload = build_payload()
        print("== 5/6 Ensamblando el ejecutable unico ==")
        exe = assemble(stub, payload)
        print("== 6/6 Probando el ejecutable final ==")
        verify_installer(exe)
    except BaseException:
        print("\nFallo la construccion. Se conserva build\\ para revisar el error.", file=sys.stderr)
        raise

    size = exe.stat().st_size
    digest = sha256_file(exe)
    print("\nInstalador listo:")
    print(f"  Archivo: {exe}")
    print(f"  Tamano:  {human_size(size)}")
    print(f"  SHA256:  {digest}")
    print(f"  Tiempo:  {time.time() - started:.1f}s")
    print("  Para compartirlo, pasa solo ese archivo .exe.")

    if not args.keep_build:
        cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
