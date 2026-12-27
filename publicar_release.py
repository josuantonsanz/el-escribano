#!/usr/bin/env python3
"""Publica una release en GitHub con el instalador ya construido en dist\\.

Uso:
    publicar_release.bat
    .venv\\Scripts\\python.exe publicar_release.py

Requiere tener el repositorio limpio (todo commiteado), la rama `main`, `gh`
autenticado y `dist\\Instalar-El-Escribano.exe` recién generado. Sube el código
y crea la release `v<version>` con el instalador y su SHA-256.
"""

from __future__ import annotations

import hashlib
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent
REPO = "josuantonsanz/el-escribano"
EXE_NAME = "Instalar-El-Escribano.exe"
CHECKSUMS_NAME = "SHA256SUMS.txt"


def run(cmd: list[str], *, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    print("$", " ".join(cmd), flush=True)
    return subprocess.run(
        cmd,
        cwd=ROOT,
        check=check,
        text=True,
        capture_output=capture,
    )


def read_version() -> str:
    pyproject = ROOT / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8")
    match = re.search(r'(?m)^version\s*=\s*["\']([^"\']+)["\']', text)
    if not match:
        raise SystemExit("No se encontro la version en pyproject.toml")
    return match.group(1).strip()


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    if sys.platform != "win32":
        raise SystemExit("Este script publica el instalador de Windows; ejecutalo en Windows.")

    version = read_version()
    tag = f"v{version}"
    exe = ROOT / "dist" / EXE_NAME
    if not exe.is_file():
        raise SystemExit(f"Falta {exe}. Ejecuta antes: hacer_dist.bat")

    run(["gh", "auth", "status"], capture=True)
    run(["git", "rev-parse", "--is-inside-work-tree"], capture=True)

    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture=True).stdout.strip()
    if branch != "main":
        raise SystemExit(f"Estas en la rama '{branch}'; cambia a 'main' antes de publicar.")
    status = run(["git", "status", "--porcelain"], capture=True).stdout.strip()
    if status:
        raise SystemExit(
            "Hay cambios sin commitear; commitealos antes de publicar:\n" + status
        )

    digest = sha256_file(exe)
    checksums = ROOT / "build" / CHECKSUMS_NAME
    checksums.parent.mkdir(parents=True, exist_ok=True)
    checksums.write_text(f"{digest}  {EXE_NAME}\n", encoding="utf-8")
    print(f"SHA256 {EXE_NAME}: {digest}")

    # Asegura que la release apunte al codigo ya subido a main.
    run(["git", "push", "origin", "main"])

    notes = (
        f"El escribano {tag}\n\n"
        "Instalador para Windows (no necesita Python ni Internet).\n"
        "El boton Actualizar del widget descarga esta release, comprueba su "
        "SHA-256 y se actualiza solo.\n\n"
        f"SHA-256 de {EXE_NAME}:\n`{digest}`\n"
    )

    # Se crea como borrador y solo se publica cuando el instalador (1 GB) ya
    # esta subido: si la subida se corta, se puede repetir este script y
    # continua con el mismo borrador.
    existing = run(["gh", "release", "view", tag, "--repo", REPO], capture=True, check=False)
    if existing.returncode == 0:
        state = run(
            ["gh", "release", "view", tag, "--repo", REPO, "--json", "isDraft"],
            capture=True,
        ).stdout
        if '"isDraft":true' not in state.replace(" ", ""):
            raise SystemExit(
                f"La release {tag} ya existe en {REPO}. Sube la version en "
                "pyproject.toml y vuelve a construir."
            )
        print(f"Reanudando el borrador de la release {tag}...")
    else:
        run(
            [
                "gh", "release", "create", tag,
                "--repo", REPO,
                "--target", "main",
                "--title", f"El escribano {tag}",
                "--notes", notes,
                "--draft",
            ]
        )

    run(["gh", "release", "upload", tag, str(exe), str(checksums), "--repo", REPO, "--clobber"])
    run(["gh", "release", "edit", tag, "--repo", REPO, "--draft=false", "--latest"])
    print(f"\nRelease publicada: https://github.com/{REPO}/releases/tag/{tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
