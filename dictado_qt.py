#!/usr/bin/env python3
"""Widget flotante de dictado en tiempo real (Cohere Transcribe 2.0 nano).

Sustituye a la ventana de terminal: muestra un widget compacto siempre encima,
se puede arrastrar, minimizar y cerrar. El botón grande pausa/reanuda y el
widget se pone verde mientras graba (con unos puntos que van cambiando mientras
procesa una frase), rojo cuando está en pausa y ámbar mientras carga el modelo.

Atajos globales (funcionan aunque el widget no tenga el foco):
    F7  cerrar la frase ya
    F8  pausar / reanudar
    F9  salir
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import urllib.request

import numpy as np

from PySide6.QtCore import (
    QPoint,
    QPointF,
    QRectF,
    QSettings,
    Qt,
    QTimer,
    Signal,
    QObject,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

# El Python embebido usa un _pth aislado que no añade la carpeta del script a
# sys.path: sin esto, al lanzar dictado_qt.py desde otra carpeta (como hace
# Dictar.exe) falla el import de dictado.py.
APP_DIR = pathlib.Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from dictado import (  # noqa: E402
    SR,
    AudioBuffer,
    StreamTyper,
    Transcriber,
    WindowTyper,
    dictation_loop,
)

APP_NAME = "El escribano"
APP_ID = "ElEscribano.Dictado"
MODEL_DIR = "cohere-transcribe-2.0-nano"

UPDATE_REPO = "josuantonsanz/el-escribano"
UPDATE_API_URL = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
UPDATE_INSTALLER_NAME = "Instalar-El-Escribano.exe"
UPDATE_CHECKSUMS_NAME = "SHA256SUMS.txt"
FALLBACK_VERSION = "0.3.0"

# Tiempo de silencio (s) antes de cerrar la frase. El valor por defecto es el
# de siempre (12 s); las otras opciones se eligen desde el botón de ajustes.
DEFAULT_PAUSE = 12.0
PAUSE_OPTIONS = (
    (4.0, "Rápido", "Rápido: cierra la frase en cuanto pasan 4 s de silencio."),
    (8.0, "Ágil", "Ágil: cierra la frase tras 8 s de silencio."),
    (12.0, "Normal", "Normal (por defecto): cierra la frase tras 12 s de silencio."),
    (20.0, "Lento", "Lento: espera 20 s de silencio antes de cerrar, por si haces pausas largas."),
)

# Marca de "sin cambio pendiente" para el selector de micrófono.
_UNSET = object()

COLOR_LOADING = "#f59e0b"
COLOR_LISTENING = "#22c55e"
COLOR_PAUSED = "#ef4444"
COLOR_ERROR = "#ef4444"

# Fondo oscuro teñido del color del estado para que se vea de un vistazo.
BACKGROUNDS = {
    "loading": QColor(43, 34, 12, 246),
    "listening": QColor(13, 42, 27, 246),
    "paused": QColor(45, 18, 21, 246),
    "error": QColor(45, 18, 21, 246),
}


def app_dir() -> pathlib.Path:
    return APP_DIR


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    here = app_dir()
    local_model = here / "models" / MODEL_DIR
    ap = argparse.ArgumentParser(description="Dictado en tiempo real (widget flotante)")
    ap.add_argument(
        "--model",
        default=str(local_model) if local_model.exists() else "CohereLabs/cohere-transcribe-2.0-nano",
    )
    ap.add_argument("--language", default="es", help="código de idioma, o 'auto'")
    ap.add_argument("--mode", choices=["verbatim", "clean"], default="verbatim")
    ap.add_argument("--window", type=float, default=25.0)
    ap.add_argument("--pause", type=float, default=DEFAULT_PAUSE)
    ap.add_argument("--min-step", type=float, default=0.4)
    ap.add_argument("--min-audio", type=float, default=0.8)
    ap.add_argument("--corregir", action="store_true")
    ap.add_argument("--max-correccion", type=int, default=48)
    ap.add_argument("--key-delay", type=float, default=0.003)
    ap.add_argument("--device", default=None)
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--log", default=None)
    ap.add_argument("--check", action="store_true", help=argparse.SUPPRESS)
    return ap.parse_args(argv)


def _resample_to_sr(block: np.ndarray, rate: int) -> np.ndarray:
    """Pasa un bloque mono de `rate` Hz a los 16 kHz que usa el modelo."""
    block = np.asarray(block, dtype=np.float32)
    if block.size == 0 or rate == SR:
        return block
    ratio = float(rate) / SR
    if ratio > 1.0:
        # Filtro antialias sencillo (media móvil) antes de interpolar.
        width = max(2, int(round(ratio)))
        kernel = np.ones(width, dtype=np.float32) / float(width)
        block = np.convolve(block, kernel, mode="same").astype(np.float32)
    out_len = max(1, int(round(block.size / ratio)))
    src = np.arange(out_len, dtype=np.float64) * ratio
    positions = np.arange(block.size, dtype=np.float64)
    return np.interp(src, positions, block).astype(np.float32)


def _clean_device_name(name: object) -> str:
    text = str(name or "")
    # WDM-KS añade la ruta del driver: "(@System32\...;...;(CMF Buds Pro 2))"
    text = re.sub(r"\(\s*@[^)]*?;\s*\(([^()]+)\)\s*\)", r"(\1)", text)
    text = re.sub(r"\(\s*@[^)]*\)", "", text)
    return re.sub(r"\s+", " ", text).strip()


def list_input_devices() -> list[dict]:
    """Micrófonos de entrada disponibles, sin duplicados entre APIs de Windows."""
    try:
        import sounddevice as sd

        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception:
        return []

    # DirectSound y MME dan nombres completos y el sistema ya remuestrea a
    # 16 kHz; WASAPI solo admite su frecuencia nativa (lo resampleamos nosotros).
    priority = {"directsound": 0, "mme": 1, "wasapi": 2, "wdm-ks": 3}

    def host_name(device: dict) -> str:
        try:
            return str(hostapis[int(device["hostapi"])].get("name") or "")
        except Exception:
            return ""

    def rank(host: str) -> int:
        low = host.casefold()
        for key, value in priority.items():
            if key in low:
                return value
        return 9

    entries = []
    for index, device in enumerate(devices):
        try:
            if int(device.get("max_input_channels", 0)) <= 0:
                continue
        except Exception:
            continue
        name = _clean_device_name(device.get("name"))
        if not name:
            continue
        low = name.casefold()
        # WDM-KS expone también altavoces/auriculares y mezclas virtuales como
        # "entradas"; para el selector solo queremos micrófonos de verdad.
        looks_input = any(part in low for part in ("mic", "micro", "entrada", "input"))
        looks_output = any(
            part in low
            for part in ("altavoz", "speaker", "headphone", "auricular", "output", "salida")
        )
        if looks_output and not looks_input:
            continue
        if any(
            part in low
            for part in (
                "asignador de sonido",
                "sound mapper",
                "controlador primario",
                "mezcla estéreo",
                "stereo mix",
                "what u hear",
                "loopback",
            )
        ):
            continue
        host = host_name(device)
        # WDM-KS falla al abrir con sounddevice en muchos equipos; no lo ofrecemos.
        if "wdm-ks" in host.casefold():
            continue
        check = getattr(sd, "check_input_settings", None)
        if check is not None:
            rates = [int(SR)]
            try:
                native = int(round(float(device.get("default_samplerate", SR))))
                if native > 0 and native not in rates:
                    rates.append(native)
            except Exception:
                pass
            supported = False
            for rate in rates:
                try:
                    check(
                        device=index,
                        samplerate=rate,
                        channels=1,
                        dtype="float32",
                    )
                    supported = True
                    break
                except Exception:
                    pass
            if not supported:
                continue
        entries.append(
            {
                "index": index,
                "name": name,
                "hostapi": host,
                "rank": rank(host),
            }
        )

    # Si el mismo micrófono aparece en varias APIs, nos quedamos con la mejor
    # (WASAPI > DirectSound > MME > WDM-KS).
    best: dict[str, dict] = {}
    for entry in entries:
        key = entry["name"].casefold()
        if key not in best or entry["rank"] < best[key]["rank"]:
            best[key] = entry
    kept = sorted(best.values(), key=lambda e: (e["rank"], e["name"].casefold()))

    # MME recorta los nombres; si es la versión corta de otro, lo omitimos.
    result = []
    for entry in kept:
        low = entry["name"].casefold()
        if "mme" in entry["hostapi"].casefold() and len(low) >= 12 and any(
            other is not entry
            and "mme" not in other["hostapi"].casefold()
            and len(other["name"]) > len(entry["name"])
            and other["name"].casefold().startswith(low)
            for other in kept
        ):
            continue
        result.append(entry)

    return [
        {"index": int(e["index"]), "name": e["name"], "hostapi": e["hostapi"]}
        for e in result
    ]


class UpdateCancelled(Exception):
    pass


def local_version() -> str:
    """Versión instalada (VERSION.txt) o la del proyecto (pyproject.toml)."""
    here = app_dir()
    for name in ("VERSION.txt", "pyproject.toml"):
        path = here / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if name == "pyproject.toml":
            match = re.search(r'(?m)^version\s*=\s*["\']([^"\']+)["\']', text)
        else:
            match = re.search(r"\d+(?:\.\d+)+", text)
        if match:
            return match.group(1) if name == "pyproject.toml" else match.group(0)
    return FALLBACK_VERSION


def parse_version(text: str) -> tuple[int, ...]:
    match = re.search(r"\d+(?:\.\d+)*", text or "")
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(0).split("."))


def fetch_latest_release(current: str | None = None) -> dict | None:
    """Devuelve los datos de la última release si es más nueva que la actual."""
    current = current or local_version()
    req = urllib.request.Request(
        UPDATE_API_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "ElEscribano-Updater",
        },
    )
    with urllib.request.urlopen(req, timeout=8) as response:
        data = json.loads(response.read().decode("utf-8"))
    tag = str(data.get("tag_name") or "")
    version = re.search(r"\d+(?:\.\d+)*", tag)
    version = version.group(0) if version else ""
    if not version or parse_version(version) <= parse_version(current):
        return None
    assets = {
        str(asset.get("name")): asset.get("browser_download_url")
        for asset in data.get("assets", [])
    }
    installer_url = assets.get(UPDATE_INSTALLER_NAME)
    checksums_url = assets.get(UPDATE_CHECKSUMS_NAME)
    if not installer_url or not checksums_url:
        return None
    return {
        "version": version,
        "tag": tag,
        "installer_url": installer_url,
        "checksums_url": checksums_url,
        "html_url": str(data.get("html_url") or ""),
    }


def _expected_sha256(checksums_text: str, filename: str) -> str:
    for line in checksums_text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == filename:
            candidate = parts[0].lower()
            if re.fullmatch(r"[0-9a-f]{64}", candidate):
                return candidate
    raise RuntimeError("La release no incluye la suma SHA-256 del instalador.")


def download_update(info: dict, dest: pathlib.Path, cancel_event: threading.Event,
                    progress=None) -> None:
    """Descarga el instalador, comprueba su SHA-256 y lo guarda en `dest`."""
    req = urllib.request.Request(
        info["checksums_url"], headers={"User-Agent": "ElEscribano-Updater"}
    )
    with urllib.request.urlopen(req, timeout=20) as response:
        checksums = response.read().decode("utf-8", errors="replace")
    expected = _expected_sha256(checksums, UPDATE_INSTALLER_NAME)

    req = urllib.request.Request(
        info["installer_url"], headers={"User-Agent": "ElEscribano-Updater"}
    )
    digest = hashlib.sha256()
    downloaded = 0
    try:
        with urllib.request.urlopen(req, timeout=60) as response, dest.open("wb") as out:
            raw_total = response.headers.get("Content-Length")
            total = int(raw_total) if raw_total and raw_total.isdigit() else 0
            while True:
                if cancel_event.is_set():
                    raise UpdateCancelled()
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                downloaded += len(chunk)
                if progress is not None:
                    progress(downloaded, total)
    except BaseException:
        try:
            dest.unlink()
        except OSError:
            pass
        raise

    if digest.hexdigest().lower() != expected:
        try:
            dest.unlink()
        except OSError:
            pass
        raise RuntimeError("El archivo descargado no coincide con el SHA-256 publicado.")


class DictationController(QObject):
    """Carga el modelo, captura el micrófono y ejecuta el bucle de dictado."""

    state_changed = Signal(str)
    error_occurred = Signal(str)
    hotkey = Signal(str)
    level_changed = Signal(float)
    device_failed = Signal(str)
    processing_changed = Signal(bool)

    def __init__(self, args: argparse.Namespace):
        super().__init__()
        self.args = args
        self.stop_event = threading.Event()
        self.force_close = threading.Event()
        self._paused = False
        self._paused_lock = threading.Lock()
        self._pause_lock = threading.Lock()
        self._device_lock = threading.Lock()
        self._pending_device = _UNSET
        self._stream = None
        self._thread: threading.Thread | None = None
        self._keyboard = None

    # -- estado ------------------------------------------------------------- #
    def is_paused(self) -> bool:
        with self._paused_lock:
            return self._paused

    def toggle_pause(self) -> bool:
        with self._paused_lock:
            self._paused = not self._paused
            return self._paused

    def get_pause(self) -> float:
        with self._pause_lock:
            return float(self.args.pause)

    def set_pause(self, seconds: float) -> None:
        with self._pause_lock:
            self.args.pause = float(seconds)

    def get_device(self):
        return self.args.device

    def request_device(self, device) -> None:
        """Pide cambiar de micrófono; el hilo de dictado abre el nuevo stream."""
        thread = self._thread
        if thread is None or not thread.is_alive():
            # Todavía no ha arrancado: se usará al abrir el micrófono.
            self.args.device = device
            return
        with self._device_lock:
            self._pending_device = device

    def _take_pending_device(self):
        with self._device_lock:
            device = self._pending_device
            self._pending_device = _UNSET
        return device

    def close_sentence(self) -> None:
        self.force_close.set()

    # -- atajos globales ---------------------------------------------------- #
    def register_hotkeys(self) -> None:
        try:
            import keyboard

            self._keyboard = keyboard
            keyboard.add_hotkey("f7", lambda: self.hotkey.emit("f7"), suppress=False)
            keyboard.add_hotkey("f8", lambda: self.hotkey.emit("f8"), suppress=False)
            keyboard.add_hotkey("f9", lambda: self.hotkey.emit("f9"), suppress=False)
        except Exception:
            # El widget y sus botones siguen funcionando aunque el hook falle.
            self._keyboard = None

    def shutdown(self) -> None:
        self.stop_event.set()
        if self._keyboard is not None:
            try:
                self._keyboard.unhook_all_hotkeys()
            except Exception:
                pass
            try:
                listener = getattr(self._keyboard, "_listener", None)
                if listener is not None:
                    listener.stop()
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

    # -- hilo de dictado ---------------------------------------------------- #
    def start(self) -> None:
        self.register_hotkeys()
        self._thread = threading.Thread(target=self._run, name="dictation", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        import sounddevice as sd

        args = self.args
        stream = None
        log_handle = None
        try:
            if args.log:
                log_handle = open(args.log, "a", encoding="utf-8")

                def log(msg: str) -> None:
                    import time

                    log_handle.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
                    log_handle.flush()

            else:
                log = None

            transcriber = Transcriber(
                args.model,
                None if args.language == "auto" else args.language,
                args.mode,
                args.threads,
            )
            if self.stop_event.is_set():
                return

            buffer = AudioBuffer()
            if args.corregir:
                typer = WindowTyper(
                    max_correction=args.max_correccion,
                    key_delay=args.key_delay,
                    log=log,
                )
            else:
                typer = StreamTyper(key_delay=args.key_delay, log=log)

            def make_stream(device, rate):
                def on_audio(indata, frames, time_info, status):  # noqa: ARG001
                    try:
                        block = indata[:, 0]
                        if rate != SR:
                            block = _resample_to_sr(block, rate)
                        buffer.write(block)
                        rms = float((block * block).mean()) ** 0.5
                        peak = float(abs(block).max()) if block.size else 0.0
                        self.level_changed.emit(
                            min(1.0, max(rms * 10.0, peak * 1.6))
                        )
                    except Exception:
                        pass

                stream_args = {
                    "samplerate": rate,
                    "channels": 1,
                    "dtype": "float32",
                    "blocksize": max(1, int(round(0.05 * rate))),
                    "callback": on_audio,
                }
                if device is not None:
                    stream_args["device"] = device
                new_stream = sd.InputStream(**stream_args)
                new_stream.start()
                return new_stream

            def open_stream(device):
                try:
                    return make_stream(device, int(SR))
                except Exception:
                    # WASAPI y algunos micrófonos solo aceptan su frecuencia nativa.
                    info = (
                        sd.query_devices(device, "input")
                        if device is not None
                        else sd.query_devices(kind="input")
                    )
                    native = int(round(float(info.get("default_samplerate", SR))))
                    if native <= 0 or native == SR:
                        raise
                    return make_stream(device, native)

            pending = self._take_pending_device()
            initial_device = args.device if pending is _UNSET else pending
            try:
                stream = open_stream(initial_device)
            except Exception as exc:
                if initial_device is None:
                    raise
                stream = open_stream(None)
                initial_device = None
                args.device = None
                self.device_failed.emit(
                    "No se pudo abrir el micrófono elegido "
                    f"({type(exc).__name__}: {exc}). "
                    "Se usa el micrófono predeterminado."
                )
            args.device = initial_device
            self._stream = stream
            self.state_changed.emit("paused" if self.is_paused() else "listening")

            def before_iteration() -> bool:
                nonlocal stream
                pending_device = self._take_pending_device()
                if pending_device is not _UNSET:
                    try:
                        new_stream = open_stream(pending_device)
                    except Exception as exc:
                        self.device_failed.emit(
                            "No se pudo abrir el micrófono: "
                            f"{type(exc).__name__}: {exc}"
                        )
                    else:
                        old_stream = stream
                        stream = new_stream
                        self._stream = stream
                        args.device = pending_device
                        if old_stream is not None:
                            try:
                                old_stream.stop()
                                old_stream.close()
                            except Exception:
                                pass
                return self.is_paused()

            dictation_loop(
                buffer,
                transcriber,
                typer,
                self.stop_event,
                window=args.window,
                pause=self.get_pause,
                min_step=args.min_step,
                min_audio=args.min_audio,
                paused=before_iteration,
                force_close=self.force_close,
                verbose=False,
                on_processing=self.processing_changed.emit,
            )
        except Exception as exc:  # se muestra en el widget y en un dialogo
            self.error_occurred.emit(f"{type(exc).__name__}: {exc}")
        finally:
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
            self._stream = None
            if log_handle is not None:
                try:
                    log_handle.close()
                except Exception:
                    pass


class StatusDot(QWidget):
    """Pequeño círculo de estado (verde/rojo/ámbar)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._color = QColor(COLOR_LOADING)
        self.setFixedSize(10, 10)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_color(self, color: QColor) -> None:
        self._color = QColor(color)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ARG002
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._color)
        p.drawEllipse(QRectF(1, 1, 8, 8))


class RoundIconButton(QPushButton):
    """Botón redondo grande con icono de play o pausa dibujado."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._color = QColor(COLOR_LOADING)
        self._icon = "pause"
        self.setFixedSize(54, 54)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def set_appearance(self, color: QColor, icon: str, enabled: bool = True) -> None:
        self._color = QColor(color)
        self._icon = icon
        self.setEnabled(enabled)
        self.update()

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ARG002
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(2, 2, self.width() - 4, self.height() - 4)

        fill = QColor(self._color)
        if not self.isEnabled():
            fill = QColor("#52525b")
        elif self.underMouse():
            fill = fill.lighter(115)
        p.setPen(QPen(QColor(255, 255, 255, 35), 1))
        p.setBrush(fill)
        p.drawEllipse(rect)

        icon_color = QColor("#ffffff") if self.isEnabled() else QColor(255, 255, 255, 110)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(icon_color)
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        if self._icon == "pause":
            bar_w, bar_h = 6.0, 20.0
            p.drawRoundedRect(QRectF(cx - 9.0, cy - bar_h / 2.0, bar_w, bar_h), 2.0, 2.0)
            p.drawRoundedRect(QRectF(cx + 3.0, cy - bar_h / 2.0, bar_w, bar_h), 2.0, 2.0)
        else:
            path = QPainterPath()
            path.moveTo(cx - 6.0, cy - 10.0)
            path.lineTo(cx + 10.0, cy)
            path.lineTo(cx - 6.0, cy + 10.0)
            path.closeSubpath()
            p.drawPath(path)


class GearButton(QPushButton):
    """Botón de ajustes con una rueda dentada dibujada."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(24, 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFlat(True)
        self.setToolTip("Ajustes")
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ARG002
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self.underMouse() or self.isDown():
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 32 if self.isDown() else 24))
            p.drawRoundedRect(QRectF(0, 0, self.width(), self.height()), 6, 6)
        color = (
            QColor("#ffffff")
            if (self.underMouse() or self.isDown())
            else QColor("#a1a1aa")
        )
        cx, cy = self.width() / 2.0, self.height() / 2.0
        teeth_pen = QPen(color, 2.2)
        teeth_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(teeth_pen)
        for index in range(8):
            angle = index * math.pi / 4.0
            dx, dy = math.cos(angle), math.sin(angle)
            p.drawLine(
                QPointF(cx + dx * 5.0, cy + dy * 5.0),
                QPointF(cx + dx * 7.2, cy + dy * 7.2),
            )
        p.setPen(QPen(color, 1.7))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(cx, cy), 4.3, 4.3)
        p.drawEllipse(QPointF(cx, cy), 1.5, 1.5)


class LevelBar(QWidget):
    """Barra del nivel de sonido que entra por el micrófono."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._level = 0.0
        self._target = 0.0
        self.setFixedHeight(12)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def set_level(self, level: float) -> None:
        try:
            target = max(0.0, min(1.0, float(level)))
        except (TypeError, ValueError):
            target = 0.0
        self._target = target
        if target > self._level:
            self._level = target
        if self._level > 0.005 and not self._timer.isActive():
            self._timer.start()
        self.update()

    def reset(self) -> None:
        self._timer.stop()
        self._level = 0.0
        self._target = 0.0
        self.update()

    def _tick(self) -> None:
        self._target *= 0.88
        self._level = max(self._target, self._level * 0.80)
        if self._level < 0.01 and self._target < 0.01:
            self._level = 0.0
            self._target = 0.0
            self._timer.stop()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ARG002
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0, 0, self.width(), self.height())
        radius = rect.height() / 2.0
        track = QPainterPath()
        track.addRoundedRect(rect, radius, radius)
        p.fillPath(track, QColor("#27272a"))
        if self._level <= 0.005:
            return
        fill_width = max(2.0, rect.width() * self._level)
        clip = QPainterPath()
        clip_radius = min(radius, fill_width / 2.0)
        clip.addRoundedRect(
            QRectF(0, 0, fill_width, rect.height()), clip_radius, clip_radius
        )
        p.setClipPath(clip)
        gradient = QLinearGradient(0, 0, rect.width(), 0)
        gradient.setColorAt(0.0, QColor("#22c55e"))
        gradient.setColorAt(0.65, QColor("#84cc16"))
        gradient.setColorAt(0.82, QColor("#f59e0b"))
        gradient.setColorAt(0.97, QColor("#ef4444"))
        p.fillRect(rect, gradient)


class MicComboBox(QComboBox):
    """Desplegable de micrófonos con texto recortado y flecha dibujada."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMaxVisibleItems(10)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(28)
        self.setStyleSheet(
            "QComboBox QAbstractItemView { background: #18181b; color: #e4e4e7;"
            " border: 1px solid #52525b; selection-background-color: #2563eb;"
            " selection-color: #ffffff; outline: none; padding: 3px; }"
        )

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ARG002
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor("#71717a" if self.underMouse() else "#3f3f46"), 1.0))
        p.setBrush(QColor("#27272a"))
        p.drawRoundedRect(
            QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), 7, 7
        )
        cx = self.width() - 15.0
        cy = self.height() / 2.0
        chevron = QPainterPath()
        chevron.moveTo(cx - 4.0, cy - 2.0)
        chevron.lineTo(cx, cy + 2.0)
        chevron.lineTo(cx + 4.0, cy - 2.0)
        pen = QPen(QColor("#a1a1aa"), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(chevron)
        font = QFont(self.font())
        font.setPixelSize(11)
        p.setFont(font)
        p.setPen(QColor("#e4e4e7"))
        text_rect = QRectF(9, 0, self.width() - 34, self.height())
        text = p.fontMetrics().elidedText(
            self.currentText(), Qt.TextElideMode.ElideRight, int(text_rect.width())
        )
        p.drawText(
            text_rect,
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            text,
        )


class SettingsPopup(QFrame):
    """Panel desplegable de ajustes: tiempo de espera y micrófono."""

    pause_selected = Signal(float)
    device_selected = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("settingsPopup")
        self.setWindowFlags(
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay, True)
        self.setFixedWidth(304)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(5)

        title = QLabel("Ajustes")
        title.setStyleSheet(
            "color: #f4f4f5; font-size: 13px; font-weight: 700;"
            " background: transparent;"
        )
        layout.addWidget(title)

        section = QLabel("Tiempo de espera")
        section.setStyleSheet(
            "color: #f4f4f5; font-size: 11px; font-weight: 600;"
            " background: transparent; padding-top: 3px;"
        )
        layout.addWidget(section)

        hint = QLabel("Cuánto silencio hace falta para cerrar la frase.")
        hint.setWordWrap(True)
        hint.setStyleSheet(
            "color: #a1a1aa; font-size: 10px; background: transparent;"
        )
        layout.addWidget(hint)

        grid = QGridLayout()
        grid.setContentsMargins(0, 4, 0, 2)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(6)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: dict[float, QPushButton] = {}
        button_style = (
            "QPushButton { background: #27272a; color: #e4e4e7;"
            " border: 1px solid #3f3f46; border-radius: 7px;"
            " padding: 6px 4px; font-size: 11px; font-weight: 600; }"
            "QPushButton:hover { background: #3f3f46; border-color: #71717a; }"
            "QPushButton:checked { background: #2563eb; color: #ffffff;"
            " border: 1px solid #60a5fa; }"
        )
        for index, (seconds, label, _description) in enumerate(PAUSE_OPTIONS):
            button = QPushButton(f"{seconds:g} s · {label}")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setStyleSheet(button_style)
            button.clicked.connect(
                lambda checked=False, value=float(seconds): self._choose(value)
            )
            self._group.addButton(button)
            self._buttons[float(seconds)] = button
            grid.addWidget(button, index // 2, index % 2)
        layout.addLayout(grid)

        self.description = QLabel("")
        self.description.setWordWrap(True)
        self.description.setStyleSheet(
            "color: #d4d4d8; font-size: 10px; background: transparent;"
        )
        layout.addWidget(self.description)

        layout.addSpacing(4)
        mic_title = QLabel("Micrófono")
        mic_title.setStyleSheet(
            "color: #f4f4f5; font-size: 11px; font-weight: 600;"
            " background: transparent; padding-top: 3px;"
        )
        layout.addWidget(mic_title)

        self.device_combo = MicComboBox()
        self.device_combo.currentIndexChanged.connect(self._on_device_changed)
        layout.addWidget(self.device_combo)
        self._devices_by_index: dict[int, dict] = {}
        self._updating_devices = False

        self.level_bar = LevelBar()
        layout.addWidget(self.level_bar)

        self.meter_label = QLabel("Sonido que entra por el micrófono.")
        self.meter_label.setWordWrap(True)
        self.meter_label.setStyleSheet(
            "color: #71717a; font-size: 9px; background: transparent;"
        )
        layout.addWidget(self.meter_label)

        footer = QLabel("Se aplica al momento y se recuerda.")
        footer.setStyleSheet(
            "color: #71717a; font-size: 9px; background: transparent;"
        )
        layout.addWidget(footer)

        self.set_pause(DEFAULT_PAUSE)

    def paintEvent(self, event) -> None:  # noqa: ARG002
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor("#52525b"), 1.0))
        p.setBrush(QColor("#18181b"))
        p.drawRoundedRect(
            QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), 12, 12
        )

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.level_bar.reset()

    def hideEvent(self, event) -> None:
        self.level_bar.reset()
        super().hideEvent(event)

    def _choose(self, seconds: float) -> None:
        self.set_pause(seconds)
        self.pause_selected.emit(float(seconds))

    def refresh_devices(self, devices: list[dict], current) -> None:
        self._updating_devices = True
        self.device_combo.clear()
        self.device_combo.addItem("Micrófono predeterminado del sistema", None)
        self._devices_by_index = {}
        selected = 0
        for device in devices:
            index = int(device["index"])
            self._devices_by_index[index] = device
            self.device_combo.addItem(str(device["name"]), index)
            if current is not None and index == current:
                selected = self.device_combo.count() - 1
        if current is not None and current not in self._devices_by_index:
            self.device_combo.addItem("Micrófono guardado (no disponible)", current)
            selected = self.device_combo.count() - 1
        self.device_combo.setCurrentIndex(selected)
        self._update_combo_tooltip()
        self._updating_devices = False

    def select_device(self, current) -> None:
        self._updating_devices = True
        selected = 0
        for pos in range(self.device_combo.count()):
            data = self.device_combo.itemData(pos)
            if current is None:
                if data is None:
                    selected = pos
                    break
            elif data is not None and int(data) == int(current):
                selected = pos
                break
        self.device_combo.setCurrentIndex(selected)
        self._update_combo_tooltip()
        self._updating_devices = False

    def _update_combo_tooltip(self) -> None:
        self.device_combo.setToolTip(self.device_combo.currentText())

    def _on_device_changed(self, pos: int) -> None:
        if self._updating_devices:
            return
        self._update_combo_tooltip()
        data = self.device_combo.itemData(pos)
        if data is None:
            self.device_selected.emit(None)
            return
        info = self._devices_by_index.get(int(data))
        self.device_selected.emit(dict(info) if info is not None else None)

    def set_level(self, level: float) -> None:
        self.level_bar.set_level(level)

    def reset_meter(self) -> None:
        self.level_bar.reset()

    def set_meter_message(self, text: str | None, error: bool = False) -> None:
        if text:
            self.meter_label.setText(text)
            self.meter_label.setStyleSheet(
                f"color: {'#fca5a5' if error else '#a1a1aa'};"
                " font-size: 9px; background: transparent;"
            )
        else:
            self.meter_label.setText("Sonido que entra por el micrófono.")
            self.meter_label.setStyleSheet(
                "color: #71717a; font-size: 9px; background: transparent;"
            )
        self.adjustSize()

    def set_pause(self, seconds: float) -> None:
        seconds = float(seconds)
        match = next(
            (value for value in self._buttons if abs(value - seconds) < 1e-6),
            None,
        )
        if match is None:
            self._group.setExclusive(False)
            for button in self._buttons.values():
                button.setChecked(False)
            self._group.setExclusive(True)
            self.description.setText(
                f"Ajuste actual: {seconds:g} s de silencio antes de cerrar la frase."
            )
        else:
            self._buttons[match].setChecked(True)
            self.description.setText(
                next(text for value, _label, text in PAUSE_OPTIONS if value == match)
            )
        self.adjustSize()


class FloatingDictationWidget(QWidget):
    """Widget flotante siempre encima, arrastrable, con play/pausa y colores."""

    update_available = Signal(object)
    update_progress = Signal(object, object)
    update_ready = Signal(str)
    update_failed = Signal(str)

    def __init__(self, args: argparse.Namespace):
        super().__init__()
        self.args = args
        self.controller = DictationController(args)
        self._state = "loading"
        self._accent = QColor(COLOR_LOADING)
        self._processing = False
        self._dots_step = 0
        self._drag_offset: QPoint | None = None
        self._settings = QSettings("ElEscribano", "ElEscribano")
        self._update_info: dict | None = None
        self._update_busy = False
        self._update_cancel = threading.Event()
        self._progress_dialog: QProgressDialog | None = None
        self._pause_seconds = float(args.pause)
        self._input_device = args.device if isinstance(args.device, int) else None
        self._settings_popup: SettingsPopup | None = None

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(make_app_icon())
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(344, 104)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._dots_timer = QTimer(self)
        self._dots_timer.setInterval(350)
        self._dots_timer.timeout.connect(self._advance_processing_dots)
        self._build_ui()
        self._settings_popup = SettingsPopup(self)
        self._settings_popup.pause_selected.connect(self.set_pause_seconds)
        self._settings_popup.device_selected.connect(self.set_input_device)
        self._load_pause_setting()
        self._load_device_setting()
        self._restore_position()

        self.controller.state_changed.connect(
            self._on_state_from_worker, Qt.ConnectionType.QueuedConnection
        )
        self.controller.error_occurred.connect(
            self._on_error, Qt.ConnectionType.QueuedConnection
        )
        self.controller.hotkey.connect(
            self._on_hotkey, Qt.ConnectionType.QueuedConnection
        )
        self.controller.level_changed.connect(
            self._on_level, Qt.ConnectionType.QueuedConnection
        )
        self.controller.device_failed.connect(
            self._on_device_failed, Qt.ConnectionType.QueuedConnection
        )
        self.controller.processing_changed.connect(
            self._on_processing_changed, Qt.ConnectionType.QueuedConnection
        )
        self.update_available.connect(
            self._on_update_available, Qt.ConnectionType.QueuedConnection
        )
        self.update_progress.connect(
            self._on_update_progress, Qt.ConnectionType.QueuedConnection
        )
        self.update_ready.connect(
            self._on_update_ready, Qt.ConnectionType.QueuedConnection
        )
        self.update_failed.connect(
            self._on_update_failed, Qt.ConnectionType.QueuedConnection
        )
        self.set_state("loading")

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 9, 10, 10)
        root.setSpacing(3)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(7)
        self.dot = StatusDot()
        top.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)

        title = QLabel(APP_NAME)
        title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        title.setStyleSheet(
            "color: #f4f4f5; font-size: 12px; font-weight: 600; background: transparent;"
        )
        top.addWidget(title, 0, Qt.AlignmentFlag.AlignVCenter)

        self.info_button = QPushButton("i")
        self.info_button.setFixedSize(19, 19)
        self.info_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.info_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.info_button.setToolTip("Información: todo se procesa en este ordenador")
        self.info_button.setStyleSheet(
            "QPushButton { background: transparent; color: #a1a1aa;"
            " border: 1.5px solid #a1a1aa; border-radius: 9px;"
            " font-family: Georgia, 'Times New Roman', serif; font-size: 12px;"
            " font-weight: 700; padding: 0; }"
            "QPushButton:hover { color: #ffffff; border-color: #ffffff;"
            " background: rgba(255,255,255,0.12); }"
        )
        self.info_button.clicked.connect(self.show_info)
        top.addWidget(self.info_button, 0, Qt.AlignmentFlag.AlignVCenter)
        top.addStretch(1)

        self.update_button = QPushButton("Actualizar")
        self.update_button.setFixedHeight(20)
        self.update_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.update_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.update_button.setToolTip("Hay una versión nueva")
        self.update_button.setStyleSheet(
            "QPushButton { background: #2563eb; color: #ffffff; border: none;"
            " border-radius: 9px; padding: 2px 9px; font-size: 10px; font-weight: 600; }"
            "QPushButton:hover { background: #3b82f6; }"
            "QPushButton:disabled { background: #3f3f46; color: #a1a1aa; }"
        )
        self.update_button.clicked.connect(self.start_update)
        self.update_button.hide()
        top.addWidget(self.update_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.settings_button = GearButton()
        self.settings_button.clicked.connect(self.toggle_settings)
        top.addWidget(self.settings_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.min_button = QPushButton("−")
        self.min_button.setFixedSize(24, 24)
        self.min_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.min_button.setToolTip("Minimizar")
        self.min_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.min_button.setStyleSheet(
            "QPushButton { background: transparent; color: #a1a1aa; border: none;"
            " border-radius: 6px; font-size: 16px; font-weight: 700; padding: 0; }"
            "QPushButton:hover { background: rgba(255,255,255,0.12); color: #ffffff; }"
        )
        self.min_button.clicked.connect(self.showMinimized)
        top.addWidget(self.min_button)

        self.close_button = QPushButton("×")
        self.close_button.setFixedSize(24, 24)
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setToolTip("Cerrar (F9)")
        self.close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_button.setStyleSheet(
            "QPushButton { background: transparent; color: #a1a1aa; border: none;"
            " border-radius: 6px; font-size: 16px; font-weight: 700; padding: 0; }"
            "QPushButton:hover { background: #ef4444; color: #ffffff; }"
        )
        self.close_button.clicked.connect(self.close)
        top.addWidget(self.close_button)
        root.addLayout(top)

        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(13)
        self.play_button = RoundIconButton()
        self.play_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.play_button.clicked.connect(self.toggle_pause)
        bottom.addWidget(self.play_button, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)
        text_col.addStretch(1)

        self.status_label = QLabel("Cargando modelo...")
        self.status_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        font = QFont("Segoe UI", 11)
        font.setWeight(QFont.Weight.DemiBold)
        self.status_label.setFont(font)
        text_col.addWidget(self.status_label)

        self.hint_label = QLabel("F8 pausar · F7 cerrar frase · F9 salir")
        self.hint_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hint_font = QFont("Segoe UI", 8)
        self.hint_label.setFont(hint_font)
        self.hint_label.setStyleSheet("color: #a1a1aa; background: transparent;")
        text_col.addWidget(self.hint_label)
        text_col.addStretch(1)
        bottom.addLayout(text_col, 1)
        root.addLayout(bottom)

    def _restore_position(self) -> None:
        pos = self._settings.value("pos")
        if isinstance(pos, QPoint):
            for screen in QApplication.screens():
                area = screen.availableGeometry().adjusted(-30, -20, 30, 20)
                if area.contains(pos):
                    self.move(pos)
                    return
        screen = QApplication.primaryScreen().availableGeometry()
        self.move(screen.right() - self.width() - 24, screen.top() + 24)

    def _save_position(self) -> None:
        self._settings.setValue("pos", self.pos())

    # -- ajustes ------------------------------------------------------------ #
    def _load_pause_setting(self) -> None:
        raw = self._settings.value("pause_seconds")
        seconds = None
        if raw is not None:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = 0.0
            if value > 0:
                seconds = value
        if seconds is None:
            seconds = float(self.args.pause)
        self.set_pause_seconds(seconds, persist=False)

    def set_pause_seconds(self, seconds: float, persist: bool = True) -> None:
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            return
        if seconds <= 0:
            return
        self._pause_seconds = seconds
        self.controller.set_pause(seconds)
        if persist:
            self._settings.setValue("pause_seconds", seconds)
            self._settings.sync()
        if self._settings_popup is not None:
            self._settings_popup.set_pause(seconds)
        self.settings_button.setToolTip(
            f"Ajustes · tiempo de espera: {seconds:g} s"
        )

    @staticmethod
    def _resolve_device(value: object) -> int | None:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int):
            return value
        text = str(value).strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            pass
        low = text.casefold()
        for item in list_input_devices():
            if item["name"].casefold() == low:
                return int(item["index"])
        return None

    def _load_device_setting(self) -> None:
        name = self._settings.value("input_device_name")
        host = self._settings.value("input_device_host")
        if name:
            devices = list_input_devices()
            match = next(
                (
                    item
                    for item in devices
                    if item["name"] == str(name)
                    and (not host or item["hostapi"] == str(host))
                ),
                None,
            )
            if match is None:
                # Si cambió la API de Windows (p. ej. MME -> WASAPI), el mismo
                # micrófono sigue sirviendo por nombre.
                match = next(
                    (item for item in devices if item["name"] == str(name)),
                    None,
                )
            device = int(match["index"]) if match is not None else None
            self._input_device = device
            self.args.device = device
        else:
            self._input_device = self._resolve_device(self.args.device)
            if self._input_device is not None:
                self.args.device = self._input_device

    def _persist_input_device(self, name: str = "", host: str = "") -> None:
        if name:
            self._settings.setValue("input_device_name", name)
            self._settings.setValue("input_device_host", host)
        else:
            self._settings.remove("input_device_name")
            self._settings.remove("input_device_host")
        self._settings.sync()

    def set_input_device(self, selection: object) -> None:
        if selection is None:
            device = None
            name = ""
            host = ""
        elif isinstance(selection, dict):
            try:
                device = int(selection["index"])
            except (KeyError, TypeError, ValueError):
                return
            name = str(selection.get("name", ""))
            host = str(selection.get("hostapi", ""))
        else:
            return
        if device == self._input_device:
            return
        self._input_device = device
        self._persist_input_device(name, host)
        if self._settings_popup is not None:
            self._settings_popup.set_meter_message(None)
        self.controller.request_device(device)

    def _on_device_failed(self, message: str) -> None:
        current = self.controller.get_device()
        self._input_device = current if isinstance(current, int) else None
        devices = list_input_devices()
        info = next(
            (
                item
                for item in devices
                if current is not None and item["index"] == current
            ),
            None,
        )
        self._persist_input_device(
            info["name"] if info is not None else "",
            info["hostapi"] if info is not None else "",
        )
        if self._settings_popup is not None:
            self._settings_popup.refresh_devices(devices, self._input_device)
            self._settings_popup.set_meter_message(message, error=True)

    def _on_level(self, level: float) -> None:
        popup = self._settings_popup
        if popup is not None and popup.isVisible():
            popup.set_level(level)

    def toggle_settings(self) -> None:
        popup = self._settings_popup
        if popup is None:
            return
        if popup.isVisible():
            popup.close()
            return
        popup.set_pause(self._pause_seconds)
        popup.refresh_devices(list_input_devices(), self._input_device)
        popup.set_meter_message(None)
        popup.reset_meter()
        popup.adjustSize()
        # Debajo del widget y alineado con su borde derecho, para no tapar el
        # estado ni el botón de pausa.
        right = self.mapToGlobal(QPoint(self.width(), 0)).x()
        bottom = self.mapToGlobal(QPoint(0, self.height())).y()
        margin = 8
        x = right - popup.width() - 4
        y = bottom + 6
        anchor = QPoint(right - 1, bottom)
        screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            x = max(
                area.left() + margin,
                min(x, area.right() - popup.width() - margin),
            )
            y = max(
                area.top() + margin,
                min(y, area.bottom() - popup.height() - margin),
            )
        popup.move(x, y)
        popup.show()
        popup.raise_()

    def show_info(self) -> None:
        QMessageBox.information(
            self,
            APP_NAME,
            "Todo el procesamiento se hace en este ordenador con el modelo "
            "Cohere Transcribe 2 Nano.\n\n"
            "No se manda nada a ningún sitio: ni el audio ni el texto salen "
            "de tu equipo, y el dictado funciona sin conexión.",
        )

    # -- actualizaciones ---------------------------------------------------- #
    def start_update_check(self) -> None:
        """Comprueba en segundo plano si hay una release más nueva."""
        # Solo en la copia instalada (tiene VERSION.txt); en desarrollo no molesta.
        if not (app_dir() / "VERSION.txt").is_file():
            return
        # Tras una actualización queda el instalador descargado en temporal:
        # el proceso nuevo lo borra al arrancar (el anterior ya terminó).
        try:
            for old in pathlib.Path(tempfile.gettempdir()).glob(
                "ElEscribano-actualizacion-*.exe"
            ):
                try:
                    old.unlink()
                except OSError:
                    pass
        except Exception:
            pass
        threading.Thread(target=self._update_check_worker, daemon=True).start()

    def _update_check_worker(self) -> None:
        try:
            info = fetch_latest_release()
        except Exception:
            info = None
        if info:
            try:
                self.update_available.emit(info)
            except RuntimeError:
                pass

    def _on_update_available(self, info: object) -> None:
        if self._update_busy or not isinstance(info, dict):
            return
        self._update_info = info
        self.update_button.setToolTip(f"Hay una versión nueva: v{info.get('version', '')}")
        self.update_button.show()

    def start_update(self) -> None:
        if self._update_busy or not self._update_info:
            return
        info = self._update_info
        answer = QMessageBox.question(
            self,
            APP_NAME,
            f"Hay una versión nueva (v{info['version']}).\n\n"
            "¿Descargarla e instalarla ahora? El widget se reiniciará.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._update_busy = True
        self._update_cancel.clear()
        self.update_button.setEnabled(False)
        self.update_button.setText("Actualizando...")

        dialog = QProgressDialog("Descargando actualización...", "Cancelar", 0, 100, self)
        dialog.setWindowTitle(APP_NAME)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setValue(0)
        dialog.canceled.connect(self._cancel_update)
        self._progress_dialog = dialog
        dialog.show()

        threading.Thread(
            target=self._update_download_worker, args=(info,), daemon=True
        ).start()

    def _cancel_update(self) -> None:
        self._update_cancel.set()
        if self._progress_dialog is not None:
            self._progress_dialog.setLabelText("Cancelando...")

    def _update_download_worker(self, info: dict) -> None:
        dest = pathlib.Path(tempfile.gettempdir()) / (
            f"ElEscribano-actualizacion-{info['version']}.exe"
        )
        try:
            try:
                dest.unlink()
            except OSError:
                pass
            download_update(
                info,
                dest,
                self._update_cancel,
                lambda downloaded, total: self.update_progress.emit(downloaded, total),
            )
        except UpdateCancelled:
            try:
                dest.unlink()
            except OSError:
                pass
            self.update_failed.emit("")
            return
        except Exception as exc:
            try:
                dest.unlink()
            except OSError:
                pass
            self.update_failed.emit(str(exc))
            return
        self.update_ready.emit(str(dest))

    def _on_update_progress(self, downloaded: object, total: object) -> None:
        dialog = self._progress_dialog
        if dialog is None:
            return
        downloaded = int(downloaded)
        total = int(total)
        if total > 0:
            percent = max(0, min(100, downloaded * 100 // total))
            dialog.setLabelText(f"Descargando actualización... {percent}%")
            dialog.setValue(percent)
        else:
            mb = downloaded / (1024 * 1024)
            dialog.setLabelText(f"Descargando actualización... {mb:.0f} MB")

    def _close_progress(self) -> None:
        dialog = self._progress_dialog
        self._progress_dialog = None
        if dialog is not None:
            try:
                dialog.canceled.disconnect(self._cancel_update)
            except Exception:
                pass
            dialog.close()
            dialog.deleteLater()

    def _reset_update_ui(self) -> None:
        self._update_busy = False
        self.update_button.setEnabled(True)
        self.update_button.setText("Actualizar")
        self._close_progress()

    def _on_update_failed(self, message: str) -> None:
        self._reset_update_ui()
        if message:
            QMessageBox.warning(
                self, APP_NAME, "No se pudo actualizar:\n\n" + message
            )

    def _on_update_ready(self, installer_path: str) -> None:
        self._close_progress()
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(
                [
                    installer_path,
                    "--silent",
                    "--dir",
                    str(app_dir()),
                    "--no-shortcuts",
                    "--wait-pid",
                    str(os.getpid()),
                ],
                close_fds=True,
                creationflags=flags,
            )
        except Exception as exc:
            self._reset_update_ui()
            QMessageBox.warning(
                self, APP_NAME, "No se pudo iniciar la actualización:\n\n" + str(exc)
            )
            return
        # El instalador espera a que este proceso termine, sustituye los
        # archivos y vuelve a abrir el widget.
        self.close()

    # -- estado visual ------------------------------------------------------ #
    def set_state(self, state: str) -> None:
        self._state = state
        if state != "listening":
            self._dots_timer.stop()
        base_style = (
            "background: transparent; font-family: 'Segoe UI'; font-size: 13px;"
            " font-weight: 600;"
        )
        if state == "loading":
            self._accent = QColor(COLOR_LOADING)
            self.status_label.setText("Cargando modelo...")
            self.status_label.setStyleSheet(f"color: #fbbf24; {base_style}")
            self.play_button.set_appearance(self._accent, "pause", False)
            self.play_button.setToolTip("Cargando el modelo...")
        elif state == "listening":
            self._accent = QColor(COLOR_LISTENING)
            if self._processing:
                self._dots_step = self._dots_step or 1
                self.status_label.setText("Grabando" + "." * self._dots_step)
                if not self._dots_timer.isActive():
                    self._dots_timer.start()
            else:
                self.status_label.setText("Grabando")
            self.status_label.setStyleSheet(f"color: #86efac; {base_style}")
            self.play_button.set_appearance(self._accent, "pause", True)
            self.play_button.setToolTip("Pausar (F8)")
        elif state == "paused":
            self._accent = QColor(COLOR_PAUSED)
            self.status_label.setText("En pausa")
            self.status_label.setStyleSheet(f"color: #fca5a5; {base_style}")
            self.play_button.set_appearance(self._accent, "play", True)
            self.play_button.setToolTip("Reanudar (F8)")
        else:
            self._accent = QColor(COLOR_ERROR)
            self.status_label.setText("Error")
            self.status_label.setStyleSheet(f"color: #fca5a5; {base_style}")
            self.play_button.set_appearance(self._accent, "play", False)
            self.play_button.setToolTip("No se pudo iniciar el dictado")
        self.dot.set_color(self._accent)
        self.update()

    def _on_state_from_worker(self, state: str) -> None:
        if self._state == "error":
            return
        self.set_state(state)

    def _advance_processing_dots(self) -> None:
        if not self._processing or self._state != "listening":
            return
        self._dots_step = self._dots_step % 3 + 1
        self.status_label.setText("Grabando" + "." * self._dots_step)

    def _on_processing_changed(self, active: bool) -> None:
        self._processing = bool(active)
        self._dots_timer.stop()
        self._dots_step = 0
        if self._state != "listening":
            return
        if self._processing:
            self._dots_step = 1
            self.status_label.setText("Grabando.")
            self._dots_timer.start()
        else:
            self.status_label.setText("Grabando")

    def _on_error(self, message: str) -> None:
        self.set_state("error")
        self.status_label.setToolTip(message)
        self.setToolTip(message)
        QMessageBox.critical(
            self,
            APP_NAME,
            "No se pudo iniciar el dictado:\n\n" + message,
        )

    def toggle_pause(self) -> None:
        if self._state not in ("listening", "paused"):
            return
        paused = self.controller.toggle_pause()
        self.set_state("paused" if paused else "listening")

    def _on_hotkey(self, key: str) -> None:
        if key == "f8":
            self.toggle_pause()
        elif key == "f7":
            if self._state == "listening":
                self.controller.close_sentence()
        elif key == "f9":
            self.close()

    # -- pintura y ratón ---------------------------------------------------- #
    def paintEvent(self, event) -> None:  # noqa: ARG002
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(2, 2, self.width() - 4, self.height() - 4)
        path = QPainterPath()
        path.addRoundedRect(rect, 16, 16)
        background = BACKGROUNDS.get(self._state, BACKGROUNDS["loading"])
        p.fillPath(path, background)
        border = QColor(self._accent)
        border.setAlpha(230)
        p.setPen(QPen(border, 2.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if (
            self._drag_offset is not None
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_offset is not None:
            self._drag_offset = None
            self._save_position()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:
        menu = QMenu(self)
        can_toggle = self._state in ("listening", "paused")
        toggle_action = menu.addAction("Reanudar (F8)" if self._state == "paused" else "Pausar (F8)")
        toggle_action.setEnabled(can_toggle)
        toggle_action.triggered.connect(self.toggle_pause)

        close_action = menu.addAction("Cerrar frase (F7)")
        close_action.setEnabled(self._state == "listening")
        close_action.triggered.connect(self.controller.close_sentence)

        menu.addSeparator()
        quit_action = menu.addAction("Salir (F9)")
        quit_action.triggered.connect(self.close)
        menu.exec(event.globalPos())

    def closeEvent(self, event) -> None:
        self._update_cancel.set()
        if self._settings_popup is not None:
            self._settings_popup.close()
        self._save_position()
        self.controller.shutdown()
        super().closeEvent(event)


def make_app_icon() -> QIcon:
    here = app_dir()
    for candidate in (here / "ElEscribano.ico", here / "packaging" / "ElEscribano.ico"):
        if candidate.is_file():
            icon = QIcon(str(candidate))
            if not icon.isNull():
                return icon
    # Respaldo por si falta el .ico (mismo dibujo simplificado)
    pixmap = QPixmap(64, 64)
    pixmap.fill(QColor(0, 0, 0, 0))
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(QPen(QColor(COLOR_LISTENING), 4))
    p.setBrush(QColor("#18181b"))
    p.drawRoundedRect(QRectF(4, 4, 56, 56), 14, 14)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#f4f4f5"))
    p.drawRoundedRect(QRectF(24, 13, 16, 26), 8, 8)
    p.setBrush(QColor(COLOR_LISTENING))
    p.drawEllipse(QRectF(22, 44, 20, 8))
    p.end()
    return QIcon(pixmap)


def set_windows_app_id() -> None:
    """ID propio para que la barra de tareas use nuestro icono y no el de Python."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    # Lanzado con pythonw.exe no hay consola: evitamos que argparse o cualquier
    # print intente escribir en un stdout/stderr nulo.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    set_windows_app_id()
    args = parse_args(argv)
    app = QApplication([sys.argv[0]])
    app.setOrganizationName("ElEscribano")
    app.setApplicationName("ElEscribano")
    app.setWindowIcon(make_app_icon())
    app.setQuitOnLastWindowClosed(True)

    widget = FloatingDictationWidget(args)
    if args.check:
        widget.set_state("listening")
        widget.show()
        app.processEvents()
        widget.close()
        app.processEvents()
        print(f"QT_CHECK_OK {local_version()}")
        return 0
    widget.show()
    widget.controller.start()
    widget.start_update_check()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
