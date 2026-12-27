#!/usr/bin/env python3
"""Genera packaging/ElEscribano.ico (icono de la app y del lanzador).

Uso:
    .venv\\Scripts\\python.exe packaging\\make_icon.py [salida.ico]

Dibuja el icono con Qt y lo empaqueta en un .ico multi-resolución (PNG para
256x256 y DIB de 32 bits para los tamaños pequeños, que es lo que espera
Windows para el escritorio, la barra de tareas y el compilador csc).
"""

from __future__ import annotations

import io
import pathlib
import struct
import sys

from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPainterPath, QPen

SIZES = (16, 24, 32, 48, 64, 128, 256)


def draw_icon(size: int) -> QImage:
    img = QImage(size, size, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    # Escala de un lienzo de 256x256
    s = size / 256.0

    # Fondo oscuro redondeado con borde verde
    bg = QRectF(8 * s, 8 * s, 240 * s, 240 * s)
    p.setPen(QPen(QColor("#22c55e"), max(1.0, 16 * s)))
    p.setBrush(QColor("#18181b"))
    p.drawRoundedRect(bg, 56 * s, 56 * s)

    # Micrófono: cápsula blanca
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#f4f4f5"))
    p.drawRoundedRect(QRectF(94 * s, 56 * s, 68 * s, 110 * s), 34 * s, 34 * s)

    # Arco, soporte y base en verde
    pen = QPen(QColor("#22c55e"), max(1.2, 17 * s))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    arc = QRectF(62 * s, 72 * s, 132 * s, 132 * s)
    p.drawArc(arc, 200 * 16, 140 * 16)

    stem = QPainterPath()
    stem.moveTo(QPointF(128 * s, 204 * s))
    stem.lineTo(QPointF(128 * s, 224 * s))
    stem.moveTo(QPointF(92 * s, 224 * s))
    stem.lineTo(QPointF(164 * s, 224 * s))
    p.drawPath(stem)
    p.end()
    return img


def png_bytes(img: QImage) -> bytes:
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(buf.data())


def dib_bytes(img: QImage) -> bytes:
    rgba = img.convertToFormat(QImage.Format.Format_ARGB32)
    w, h = rgba.width(), rgba.height()
    stride = rgba.bytesPerLine()
    raw = bytes(rgba.constBits())
    xor = bytearray()
    for y in range(h - 1, -1, -1):
        xor.extend(raw[y * stride:y * stride + w * 4])
    and_stride = ((w + 31) // 32) * 4
    and_mask = bytearray(and_stride * h)  # opaco: máscara AND a cero
    header = struct.pack(
        "<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0, len(xor) + len(and_mask), 0, 0, 0, 0
    )
    return header + bytes(xor) + bytes(and_mask)


def build_ico() -> bytes:
    images = []
    for size in SIZES:
        img = draw_icon(size)
        data = png_bytes(img) if size == 256 else dib_bytes(img)
        images.append((size, data))

    out = bytearray()
    out += struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    for size, data in images:
        dim = 0 if size >= 256 else size
        out += struct.pack(
            "<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset
        )
        offset += len(data)
    for _, data in images:
        out += data
    return bytes(out)


def main() -> int:
    app = QGuiApplication(sys.argv[:1])  # noqa: F841
    out = (
        pathlib.Path(sys.argv[1])
        if len(sys.argv) > 1
        else pathlib.Path(__file__).resolve().parent / "ElEscribano.ico"
    )
    data = build_ico()
    out.write_bytes(data)
    # Vista previa grande para revisar el dibujo
    preview = out.with_suffix(".png")
    draw_icon(256).save(str(preview), "PNG")
    print(f"Icono generado: {out} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
