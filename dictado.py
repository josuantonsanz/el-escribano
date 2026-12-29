#!/usr/bin/env python3
"""Dictado en tiempo real con Cohere Transcribe 2.0 nano.

Captura el micrófono, transcribe de forma continua con una ventana deslizante y
escribe el texto en el cuadro de texto activo del sistema (como si tecleases).

Reglas de escritura (para no estropear nunca lo ya escrito):
  * Lo que se escribe se consolida por palabras: un prefijo ya confirmado no se
    vuelve a tocar.
  * Solo se corrige la cola inestable y nunca más de `--max-correccion`
    caracteres; si hiciera falta más, se consolida y se sigue escribiendo.
  * Al cerrar un segmento (pausa larga o ventana llena) se deduplica el solape,
    así que no se repiten ni se pierden palabras.
  * Las pausas cortas no cierran la frase, y los puntos que el modelo sugiere a
    mitad de segmento se escriben como comas hasta que la pausa es larga.

Atajos globales:
    F7  cerrar la frase ya
    F8  pausar / reanudar
    F9  salir  (también Ctrl+C en la consola)
"""

from __future__ import annotations

import argparse
import collections
import pathlib
import sys
import threading
import time

import numpy as np

SR = 16000          # el modelo trabaja a 16 kHz mono
FRAME = 0.02        # 20 ms por trama en el detector de silencios


# --------------------------------------------------------------------------- #
# Captura de audio
# --------------------------------------------------------------------------- #
class AudioBuffer:
    """Buffer circular de audio alimentado por el callback de sounddevice."""

    def __init__(self, sr: int = SR, max_seconds: float = 120.0):
        self.sr = sr
        self.max = int(sr * max_seconds)
        self._blocks: collections.deque[tuple[int, np.ndarray]] = collections.deque()
        self._total = 0
        self._lock = threading.Lock()

    def write(self, block: np.ndarray) -> None:
        data = np.asarray(block, dtype=np.float32).reshape(-1)
        with self._lock:
            self._blocks.append((self._total, data.copy()))
            self._total += data.size
            cutoff = self._total - self.max
            while self._blocks and self._blocks[0][0] + self._blocks[0][1].size <= cutoff:
                self._blocks.popleft()

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    def read(self, start: int, end: int) -> np.ndarray:
        with self._lock:
            start = max(start, max(0, self._total - self.max))
            end = min(end, self._total)
            if end <= start:
                return np.zeros(0, dtype=np.float32)
            out = np.zeros(end - start, dtype=np.float32)
            for blk_start, blk in self._blocks:
                blk_end = blk_start + blk.size
                if blk_end <= start:
                    continue
                if blk_start >= end:
                    break
                a0, a1 = max(blk_start, start), min(blk_end, end)
                out[a0 - start : a1 - start] = blk[a0 - blk_start : a1 - blk_start]
            return out


def analyse_silence(samples: np.ndarray, sr: int = SR, search_tail: float = 4.0,
                    min_silence: float = 0.18) -> tuple[int | None, float]:
    """Analiza el silencio al final de `samples`.

    Devuelve `(corte, silencio_final)`:
      * `corte`: índice (relativo a `samples`) del centro del último tramo de
        silencio lo bastante largo dentro de los últimos `search_tail` segundos.
      * `silencio_final`: segundos de silencio consecutivos al final.
    """
    hop = int(FRAME * sr)
    n_frames = len(samples) // hop
    if n_frames < 4:
        return None, 0.0

    frames = samples[: n_frames * hop].reshape(n_frames, hop).astype(np.float64)
    rms = np.sqrt((frames ** 2).mean(axis=1) + 1e-12)
    threshold = max(0.0045, float(np.percentile(rms, 10)) * 3.0)
    quiet = rms < threshold

    k = n_frames - 1
    while k >= 0 and quiet[k]:
        k -= 1
    trailing = (n_frames - 1 - k) * FRAME

    min_run = max(2, int(min_silence / FRAME))
    first = max(0, n_frames - int(search_tail / FRAME))
    last_run: tuple[int, int] | None = None
    i = first
    while i < n_frames:
        if quiet[i]:
            j = i
            while j < n_frames and quiet[j]:
                j += 1
            if j - i >= min_run:
                last_run = (i, j)
            i = j
        else:
            i += 1

    if last_run is None:
        return None, trailing
    a, b = last_run
    return int((a + b) / 2 * hop), trailing


def compress_silence(samples: np.ndarray, sr: int = SR,
                     max_silence: float = 1.5) -> np.ndarray:
    """Recorta los silencios largos antes de pasar el audio al modelo.

    Una pausa de 10 s no aporta nada al reconocimiento y gasta ventana/CPU;
    se deja como mucho `max_silence` segundos (la mitad al principio y la
    mitad al final del silencio) para conservar la pista de pausa.
    """
    hop = int(FRAME * sr)
    n_frames = len(samples) // hop
    if n_frames < 4:
        return samples
    frames = samples[: n_frames * hop].reshape(n_frames, hop).astype(np.float64)
    rms = np.sqrt((frames ** 2).mean(axis=1) + 1e-12)
    threshold = max(0.0045, float(np.percentile(rms, 10)) * 3.0)
    quiet = rms < threshold
    max_frames = max(2, int(round(max_silence / FRAME)))

    pieces: list[np.ndarray] = []
    i = 0
    while i < n_frames:
        j = i + 1
        while j < n_frames and quiet[j] == quiet[i]:
            j += 1
        a, b = i * hop, j * hop
        if quiet[i] and j - i > max_frames:
            first = max_frames // 2
            last = max_frames - first
            pieces.append(samples[a : a + first * hop])
            pieces.append(samples[b - last * hop : b])
        else:
            pieces.append(samples[a:b])
        i = j
    if len(samples) > n_frames * hop:
        pieces.append(samples[n_frames * hop :])
    return np.concatenate(pieces) if pieces else samples[:0]


# --------------------------------------------------------------------------- #
# Escritura en la ventana activa
# --------------------------------------------------------------------------- #
def _words(text: str) -> list[str]:
    return " ".join(text.split()).split()


_EDGE_PUNCT = ".,;:!?¿¡…\"'«»“”‘’()[]{}—–-"
_CLOSERS = "\"'»”’)]}"
# las tildes cambian a menudo entre pasadas del modelo ("si" / "sí"): no deben
# contar como una palabra distinta al confirmar o solapar (la ñ se conserva)
_ACCENT_FOLD = str.maketrans("áàäâãéèëêíìïîóòöôõúùüû", "aaaaaeeeeiiiiooooouuuu")


def _norm_word(word: str) -> str:
    """Forma comparable de una palabra: sin mayúsculas, tildes ni puntuación."""
    norm = word.casefold().translate(_ACCENT_FOLD).strip(_EDGE_PUNCT)
    return norm or word.casefold()


def _lower_first(word: str) -> str:
    """Pasa a minúscula la primera letra (respetando comillas o signos iniciales)."""
    chars = list(word)
    for i, char in enumerate(chars):
        if char.isalpha():
            chars[i] = char.lower()
            break
    return "".join(chars)


def _split_final_punct(word: str) -> tuple[str, str]:
    """Separa la palabra de la puntuación final (con comillas/paréntesis de cierre)."""
    cut = len(word)
    while cut > 0 and word[cut - 1] in _CLOSERS:
        cut -= 1
    end = cut
    while cut > 0 and word[cut - 1] in ".,;:!?…":
        cut -= 1
    if cut == end or cut == 0:
        return word, ""
    return word[:cut], word[cut:]


def _soften_final_punct(word: str) -> tuple[str, bool]:
    """Cambia un cierre de frase (`.`, `!`, `?`, `…`) por coma mientras el
    segmento sigue abierto; devuelve también si hubo cambio."""
    base, punct = _split_final_punct(word)
    if not punct:
        return word, False
    if any(ch in ".!?…" for ch in punct):
        return base + "," + punct.lstrip(".!?…"), True
    return word, False


def _strip_overlap(words: list[str], carry: list[str], max_partial: int = 2) -> list[str]:
    """Quita del principio de `words` el solape con la cola `carry` ya escrita.

    Tolera que el primer token sea una palabra a medias (el audio solapado puede
    empezar dentro de una palabra) saltando hasta `max_partial` tokens iniciales,
    y compara sin mayúsculas ni puntuación para que un cambio de `,` a `.` no
    impida detectar el solape.
    """
    if not carry or not words:
        return words
    carry_n = [_norm_word(w) for w in carry]
    words_n = [_norm_word(w) for w in words]
    best_k = 0
    best_skip = 0
    for skip in range(min(max_partial, len(words_n) - 1) + 1):
        limit = min(len(carry_n), len(words_n) - skip)
        for k in range(limit, best_k, -1):
            if carry_n[-k:] == words_n[skip : skip + k]:
                best_k = k
                best_skip = skip
                break
    if best_k == 0:
        return words
    return words[best_skip + best_k :]


class StreamTyper:
    """Escribe SOLO añadiendo palabras; nunca borra nada.

    Cada pasada entrega la transcripción de la ventana de audio actual. Se
    escriben únicamente las palabras que dos hipótesis consecutivas dan por
    buenas (y nunca la última, que puede estar a medias), así el texto aparece
    casi en tiempo real sin tocar jamás lo ya escrito. Funciona igual en
    editores que autocorrigen o reescriben lo tecleado (Bloc de notas de
    Windows 11), porque nunca envía retrocesos.
    """

    def __init__(self, kb=None, key_delay: float = 0.003, log=None):
        if kb is None:
            import keyboard  # única dependencia que toca el sistema operativo
            kb = keyboard
        self._kb = kb
        self.key_delay = key_delay
        self.log = log

        self.written = ""               # todo lo que hemos escrito
        self._segment: list[str] = []   # palabras escritas en el segmento actual
        self._prev: list[str] = []      # hipótesis anterior del segmento
        self._carry: list[str] = []     # prefijo solapado que hay que descontar
        self._stalls = 0
        self._lower_next = False        # tras suavizar un cierre, minúscula inicial
        self._pending_punct = False     # última palabra escrita sin su puntuación

    # -- primitivas -------------------------------------------------------- #
    def _type(self, text: str) -> None:
        if text:
            self._kb.write(text)
            if self.key_delay:
                time.sleep(self.key_delay * len(text))

    def _trace(self, msg: str) -> None:
        if self.log:
            self.log(f"{msg} | escrito={self.written!r}")

    def _strip_carry(self, words: list[str]) -> list[str]:
        """Quita el solape con lo escrito antes de abrir este segmento.

        El solape se recuerda durante todo el segmento: el audio del siguiente
        empieza antes del corte, así que TODAS sus hipótesis repiten ese prefijo.
        """
        return _strip_overlap(words, self._carry)

    def _consumed_by_segment(self, words: list[str]) -> int:
        """Cuántas palabras de `words` corresponden ya a lo escrito en el segmento.

        Si la hipótesis final cambió una palabra ya escrita (un acento, una
        mayúscula...), no se puede reescribir: se busca el final del segmento
        dentro de la hipótesis y solo se añade lo que va detrás.
        """
        segment = self._segment
        if not segment:
            return 0
        limit = min(len(segment), len(words))
        matched = 0
        while matched < limit and _norm_word(segment[matched]) == _norm_word(words[matched]):
            matched += 1
        if matched == len(segment):
            return len(segment)

        seg_n = [_norm_word(w) for w in segment]
        words_n = [_norm_word(w) for w in words]
        expected = len(seg_n) - 1
        for size in range(min(len(seg_n), len(words_n), 8), 0, -1):
            suffix = seg_n[-size:]
            best_pos = None
            best_dist = None
            for pos in range(len(words_n) - size + 1):
                if words_n[pos : pos + size] != suffix:
                    continue
                dist = abs((pos + size - 1) - expected)
                if best_dist is None or dist < best_dist:
                    best_dist = dist
                    best_pos = pos + size
            if best_pos is not None:
                return best_pos
        return limit

    def _prepare_words(self, words: list[str], soften: bool) -> list[str]:
        """Prepara palabras nuevas antes de teclearlas.

        Mientras el segmento está abierto el modelo oye final de audio en cada
        pausa y sugiere punto seguido; si eso se teclea, la frase queda cerrada
        aunque luego el contexto demuestre que era una coma. Por eso los cierres
        intermedios se escriben como coma y la palabra siguiente en minúscula.
        """
        out = []
        for word in words:
            if self._lower_next:
                word = _lower_first(word)
            if soften:
                word, closed = _soften_final_punct(word)
                self._lower_next = closed
            else:
                self._lower_next = False
            out.append(word)
        return out

    # -- API --------------------------------------------------------------- #
    def update(self, text: str) -> bool:
        """Añade las palabras confirmadas. False = conviene cerrar el segmento."""
        words = self._strip_carry(" ".join(text.split()).split())
        if not words:
            return True

        segment = self._segment
        overlap = 0
        limit = min(len(segment), len(words))
        while overlap < limit and _norm_word(segment[overlap]) == _norm_word(words[overlap]):
            overlap += 1

        # la hipótesis contradice lo ya escrito en este segmento: no se puede
        # arreglar sin borrar, así que se pide cerrar el segmento y seguir
        if overlap < len(segment):
            self._stalls += 1
            self._trace(f"discrepancia en {overlap}/{len(segment)} palabras")
            self._prev = words
            return self._stalls < 2
        self._stalls = 0

        agreed = 0
        limit = min(len(self._prev), len(words))
        while agreed < limit and _norm_word(self._prev[agreed]) == _norm_word(words[agreed]):
            agreed += 1
        self._prev = words

        confirmed = min(agreed, len(words) - 1)  # la última puede estar a medias
        if confirmed <= overlap:
            return True

        raw_new = words[overlap:confirmed]
        punct_add = ""
        if self._pending_punct and segment and overlap == len(segment):
            punct_add = self._resolve_pending(words[overlap - 1])
        new_words = self._prepare_words(raw_new, soften=True)
        body = " ".join(new_words)
        if punct_add:
            piece = punct_add + (" " + body if body else "")
        elif body:
            piece = body
            if self.written and not self.written.endswith(" "):
                piece = " " + piece
        else:
            return True
        self._type(piece)
        self.written += piece
        self._segment.extend(new_words)
        return True

    def _resolve_pending(self, raw_word: str) -> str:
        """Decide la puntuación de la última palabra escrita durante una pausa.

        Mientras el segmento sigue abierto, un cierre del modelo (`.`, `?`, `!`)
        se escribe como coma y la palabra siguiente irá en minúscula. Devuelve
        la puntuación añadida (o cadena vacía).
        """
        if not self._pending_punct or not self._segment:
            return ""
        self._pending_punct = False
        softened, closed = _soften_final_punct(raw_word)
        _, punct = _split_final_punct(softened)
        if closed:
            self._lower_next = True
        if punct:
            self._segment[-1] = self._segment[-1] + punct
        return punct

    def flush_pending(self, text: str) -> None:
        """Escribe ya lo pendiente durante una pausa, sin la puntuación final.

        La puntuación de la última palabra se decide después: si vuelve a hablar
        se añade antes de la palabra siguiente (como coma si el segmento sigue
        abierto); si el segmento se cierra, se añade la puntuación final al
        hacer `finish`. Así el texto aparece enseguida aunque la pausa dure 10 s.
        """
        words = self._strip_carry(" ".join(text.split()).split())
        segment = self._segment
        if len(words) <= len(segment):
            return
        for seg_word, raw_word in zip(segment, words):
            if _norm_word(seg_word) != _norm_word(raw_word):
                return

        punct_add = self._resolve_pending(words[len(segment) - 1]) if self._pending_punct else ""
        new_raw = words[len(segment):]
        last_base, _ = _split_final_punct(new_raw[-1])
        if not last_base:
            return
        body_words = self._prepare_words(new_raw[:-1], soften=True)
        if self._lower_next:
            last_base = _lower_first(last_base)
            self._lower_next = False
        body = " ".join(body_words + [last_base])
        if punct_add:
            piece = punct_add + " " + body
        else:
            piece = body
            if self.written and not self.written.endswith(" "):
                piece = " " + piece
        self._type(piece)
        self.written += piece
        self._segment.extend(body_words)
        self._segment.append(last_base)
        self._pending_punct = True

    def finish(self, text: str, drop_last: bool = False) -> None:
        """Escribe lo que quede pendiente antes de cerrar el segmento."""
        words = self._strip_carry(" ".join(text.split()).split())
        if not words:
            return
        consumed = self._consumed_by_segment(words)
        new_words = words[consumed:]
        if drop_last and new_words:
            new_words = new_words[:-1]
        punct_add = ""
        if self._pending_punct and self._segment:
            raw_pending = None
            if 0 < consumed <= len(words) and _norm_word(words[consumed - 1]) == _norm_word(self._segment[-1]):
                raw_pending = words[consumed - 1]
            else:
                idx = len(self._segment) - 1
                if idx < len(words) and _norm_word(words[idx]) == _norm_word(self._segment[-1]):
                    raw_pending = words[idx]
            if raw_pending is not None:
                _, punct_add = _split_final_punct(raw_pending)
                if punct_add:
                    self._segment[-1] = self._segment[-1] + punct_add
            self._pending_punct = False
        if new_words:
            new_words = self._prepare_words(new_words, soften=False)
        if not new_words and not punct_add:
            return
        body = " ".join(new_words)
        if punct_add:
            piece = punct_add + (" " + body if body else "")
        else:
            piece = body
            if self.written and not self.written.endswith(" ") and piece:
                piece = " " + piece
        self._type(piece)
        self.written += piece
        self._segment.extend(new_words)

    def reset(self, carry: bool = False) -> None:
        """Cierra el segmento: lo escrito queda definitivo.

        `carry=True` solo al cerrar con audio solapado: guarda las últimas
        palabras para descontar ese mismo audio en el segmento siguiente.
        """
        if carry:
            self._carry = (self._carry + self._segment)[-20:]
        else:
            self._carry = []
        self._segment = []
        self._prev = []
        self._stalls = 0
        # si el segmento se cortó a media frase (coma, dos puntos...), la
        # palabra con la que empiece el siguiente va en minúscula
        tail = self.written.rstrip()
        while tail and tail[-1] in _CLOSERS:
            tail = tail[:-1]
        self._lower_next = bool(tail) and tail[-1] not in ".!?…"
        self._pending_punct = False


class WindowTyper:
    """Modo alternativo: reescribe la cola inestable (borra y vuelve a teclear).

    Queda más limpio en un editor normal, pero un editor que autocorrige
    (Bloc de notas de Windows 11) descoloca los retrocesos y puede comerse
    parte del texto, así que hay que activarlo a mano con --corregir.
    """

    def __init__(self, max_correction: int = 48, key_delay: float = 0.003,
                 kb=None, log=None):
        if kb is None:
            import keyboard
            kb = keyboard
        self._kb = kb
        self.max_correction = max_correction
        self.key_delay = key_delay
        self.log = log

        self.written = ""    # lo que creemos que hay escrito en el segmento
        self._locked = ""    # prefijo consolidado: no se borra jamás
        self._prev = ""      # hipótesis anterior completa (mide estabilidad)
        self._carry = ""     # prefijo solapado que hay que descontar
        self._ever_written = False  # ya hay texto en la ventana (separar segmentos)
        self._gap = ""       # separador inicial de este segmento

    # -- primitivas -------------------------------------------------------- #
    def _type(self, text: str) -> None:
        if text:
            self._kb.write(text)
            if self.key_delay:
                time.sleep(self.key_delay * len(text))

    def _erase(self, count: int) -> None:
        for _ in range(count):
            self._kb.send("backspace")
            if self.key_delay:
                time.sleep(self.key_delay)

    @staticmethod
    def _common_prefix(a: str, b: str) -> int:
        limit = min(len(a), len(b))
        i = 0
        while i < limit and a[i] == b[i]:
            i += 1
        return i

    def _trace(self, msg: str) -> None:
        if self.log:
            self.log(f"{msg} | escrito={self.written!r} consolidado={self._locked!r}")

    def _tidy(self, text: str) -> str:
        if not self._carry:
            return text
        new = _words(text)
        kept = _strip_overlap(new, _words(self._carry))
        return " ".join(kept)

    def _advance_lock(self, text: str) -> None:
        agreed = self._common_prefix(self._prev, text) if self._prev else 0
        if agreed > len(self._locked):
            space = text.rfind(" ", 0, agreed + 1)
            if space > len(self._locked):
                self._locked = text[:space]
        self._prev = text

    # -- API --------------------------------------------------------------- #
    def update(self, text: str) -> bool:
        """Deja la ventana activa mostrando `text`. False = cerrar el segmento."""
        text = self._tidy(" ".join(text.split()))
        if not text:
            return True
        text = self._gap + text

        old = self.written
        if text == old:
            self._advance_lock(text)
            return True

        if not text.startswith(self._locked) or len(text) < len(self._locked):
            self._trace(f"rechazada (rompería lo consolidado): {text!r}")
            return False

        prefix = self._common_prefix(old, text)
        if prefix < len(old):
            space = old.rfind(" ", 0, prefix + 1)
            prefix = space + 1 if space >= 0 else 0
        prefix = max(prefix, len(self._locked))
        prefix = min(prefix, len(text))
        to_delete = len(old) - prefix

        if to_delete > self.max_correction:
            self._trace(f"corrección demasiado grande ({to_delete} car.): se consolida")
            return False

        if to_delete:
            self._trace(f"borra {to_delete} y reescribe desde {prefix}")
            self._erase(to_delete)
            if self.key_delay:
                time.sleep(max(0.02, self.key_delay * 4))

        self._type(text[prefix:])
        self.written = text
        self._ever_written = True
        self._advance_lock(text)
        return True

    def finish(self, text: str, drop_last: bool = False) -> None:
        """Escribe lo pendiente (con corrección si aún se puede)."""
        text = " ".join(text.split()).strip()
        if drop_last and text:
            text = " ".join(text.split()[:-1])
        if text:
            self.update(text)

    def flush_pending(self, text: str) -> None:
        """En este modo el texto ya se muestra completo; no hay nada que volcar."""
        pass

    def reset(self, carry: bool = False) -> None:
        """Cierra el segmento: lo escrito queda definitivo.

        `carry=True` solo al cerrar con audio solapado; el prefijo solapado se
        descuenta en todas las hipótesis del segmento siguiente.
        """
        if carry:
            self._carry = (self._carry + " " + self.written).strip()[-240:]
        else:
            self._carry = ""
        self._gap = " " if self._ever_written else ""
        self.written = ""
        self._locked = ""
        self._prev = ""



# --------------------------------------------------------------------------- #
# Transcripción
# --------------------------------------------------------------------------- #
class Transcriber:
    def __init__(self, model_path: str, language: str | None, mode: str, threads: int = 0):
        import torch
        from transformers import CohereAsrV2ForConditionalGeneration, CohereAsrV2Processor
        from transformers.utils import logging as hf_logging

        hf_logging.set_verbosity_error()
        hf_logging.disable_progress_bar()

        if threads > 0:
            torch.set_num_threads(threads)
        self.torch = torch
        self.processor = CohereAsrV2Processor.from_pretrained(model_path)
        self.model = CohereAsrV2ForConditionalGeneration.from_pretrained(
            model_path, dtype=torch.float32
        )
        self.model.eval()
        self.language = language
        self.mode = mode

    def __call__(self, audio: np.ndarray) -> str:
        if audio.size < int(0.3 * SR):
            return ""
        inputs = self.processor.apply_transcription_request(
            audio, language=self.language, transcript_mode=self.mode
        ).to(self.model.device)
        max_new_tokens = max(48, int(audio.size / SR * 12))
        with self.torch.inference_mode():
            output = self.model.generate(**inputs, max_new_tokens=max_new_tokens)
        text = self.processor.decode(
            output,
            skip_special_tokens=True,
            audio_chunk_index=inputs.get("audio_chunk_index"),
        )
        return (text[0] if text else "").strip()


# --------------------------------------------------------------------------- #
# Bucle de dictado
# --------------------------------------------------------------------------- #
def dictation_loop(buffer: AudioBuffer, transcriber, typer, stop: threading.Event, *,
                   window: float = 25.0, pause=12.0, flush_delay: float = 0.8,
                   min_step: float = 0.4, min_audio: float = 0.8,
                   paused=lambda: False, force_close: threading.Event | None = None,
                   verbose: bool = False, idle_exit: float = 0.0,
                   on_processing=None) -> None:
    """Transcribe el audio que entra en `buffer` y lo escribe con `typer`.

    Se trabaja por segmentos: la ventana crece mientras hablas y se cierra en
    una pausa (o al llenarse). Al cerrarla se hace una pasada final que vuelca
    todo el audio pendiente, asi que no se pierde ninguna palabra.

    `pause` puede ser un número de segundos o una función que lo devuelva; la
    función se consulta en cada vuelta para poder cambiar el tiempo de espera
    desde los ajustes del widget sin reiniciar el dictado.

    `on_processing`, si se pasa, se llama con True mientras se está cerrando y
    procesando una frase (transcripción final + escritura) y con False al
    terminar; sirve para mostrar el indicador de "procesando" en el widget.
    """
    def pause_seconds() -> float:
        return float(pause() if callable(pause) else pause)

    seg_start = buffer.total
    last_total = -1
    last_pass = 0.0
    shown = ""
    line_open = False
    quiet_since = time.time()
    last_hyp = ""

    def show(line: str, extra: str = "") -> None:
        nonlocal shown, line_open
        short = line if len(line) <= 100 else "…" + line[-99:]
        text = short + extra
        if text != shown:
            if sys.stdout is not None:
                sys.stdout.write(f"\r\033[K{text}")
                sys.stdout.flush()
            shown = text
            line_open = True

    def end_line() -> None:
        nonlocal shown, line_open
        if line_open:
            if sys.stdout is not None:
                sys.stdout.write("\n")
                sys.stdout.flush()
            shown = ""
            line_open = False

    def close(cut: int, overlap: float = 0.0, drop_last: bool = False) -> int:
        """Cierra el segmento en `cut`, volcando el audio pendiente."""
        nonlocal last_total, last_hyp
        cut = max(cut, seg_start)
        audio = buffer.read(seg_start, cut)
        if audio.size:
            audio = compress_silence(audio)
        if on_processing is not None:
            try:
                on_processing(True)
            except Exception:
                pass
        try:
            hypothesis = transcriber(audio) if audio.size else ""
            if hypothesis:
                typer.finish(hypothesis, drop_last=drop_last)
            typer.reset(carry=overlap > 0)
        finally:
            if on_processing is not None:
                try:
                    on_processing(False)
                except Exception:
                    pass
        last_hyp = ""
        last_total = cut
        end_line()
        new_start = cut - int(overlap * SR)
        return max(seg_start, new_start) if overlap else cut

    while not stop.is_set():
        if paused():
            seg_start = buffer.total
            last_total = buffer.total
            last_hyp = ""
            typer.reset()
            end_line()
            time.sleep(0.08)
            continue

        if idle_exit and time.time() - quiet_since > idle_exit:
            break

        now = buffer.total
        win = (now - seg_start) / SR
        current_pause = pause_seconds()
        # hay que mirar hacia atrás más que la pausa configurada: si no, un
        # silencio de 10 s se quedaría en 4 s y nunca alcanzaría `pause`
        lookback = max(4.0, current_pause + 1.0, flush_delay + 1.0)
        oldest = max(seg_start, now - int(lookback * SR))
        cut, trailing = analyse_silence(buffer.read(oldest, now),
                                        search_tail=min(4.0, (now - oldest) / SR))
        speech_end = now - int(trailing * SR)

        # F7: cerrar la frase ya mismo, sin esperar a que pase la pausa larga
        if force_close is not None and force_close.is_set():
            force_close.clear()
            if win - trailing >= 0.15:
                close(speech_end)
            seg_start = now
            last_total = now
            quiet_since = time.time()
            continue

        # pasada la pausa corta, escribir ya la última palabra (sin puntuación
        # todavía) para que no se quede colgada durante una pausa de 10 s
        if last_hyp and trailing >= flush_delay and win >= min_audio:
            typer.flush_pending(last_hyp)

        # pausa larga: cerramos volcando lo que falte (sin gastar CPU de mas).
        # Las pausas cortas a mitad de frase se dejan dentro del segmento. Se
        # comprueba SIEMPRE, aunque no entre audio nuevo: al dejar de hablar el
        # buffer se queda quieto y hay que esperar la pausa igualmente.
        if trailing >= current_pause and win >= 1.0:
            if win - trailing >= 0.15:
                close(speech_end)
            # el silencio posterior ya no pertenece al siguiente segmento
            seg_start = now
            last_total = now
            quiet_since = time.time()
            continue

        # silencio largo ya comprimido al máximo: la hipótesis no cambiaría,
        # así que no gastamos CPU hasta que vuelva a haber voz
        if trailing >= 1.6:
            time.sleep(0.03)
            continue

        if now - last_total < int(0.3 * SR):
            time.sleep(0.03)
            continue

        if win < min_audio or (time.time() - last_pass) < min_step:
            time.sleep(0.03)
            continue

        audio = compress_silence(buffer.read(seg_start, now))
        started = time.time()
        hypothesis = transcriber(audio)
        elapsed = time.time() - started
        last_pass = time.time()
        last_total = now
        quiet_since = time.time()
        last_hyp = hypothesis

        if hypothesis:
            if not typer.update(hypothesis):
                seg_start = close(now)
                continue
            show(hypothesis, f"  [{elapsed:.1f}s]" if verbose else "")
        else:
            last_hyp = ""

        # ventana llena (contando voz y pausas ya comprimidas): cortamos en
        # silencio si lo hay, si no en el presente
        now = buffer.total
        model_duration = len(compress_silence(buffer.read(seg_start, now))) / SR
        if model_duration >= window:
            oldest = max(seg_start, now - int(lookback * SR))
            cut, trailing = analyse_silence(buffer.read(oldest, now),
                                            search_tail=min(4.0, (now - oldest) / SR),
                                            min_silence=0.06)
            if trailing >= 0.2:
                seg_start = close(now - int(trailing * SR))
            elif cut is not None:
                seg_start = close(oldest + cut, overlap=1.2, drop_last=True)
            else:
                # corte a media frase: se solapa 1.2 s y se descarta la ultima
                # palabra, que puede estar a medias
                seg_start = close(now, overlap=1.2, drop_last=True)


# --------------------------------------------------------------------------- #
# Programa principal
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    here = pathlib.Path(__file__).resolve().parent
    local_model = here / "models" / "cohere-transcribe-2.0-nano"

    ap = argparse.ArgumentParser(description="Dictado en tiempo real (Cohere Transcribe 2.0 nano)")
    ap.add_argument("--model", default=str(local_model) if local_model.exists()
                    else "CohereLabs/cohere-transcribe-2.0-nano")
    ap.add_argument("--language", default="es", help="código de idioma, o 'auto' para detectarlo")
    ap.add_argument("--mode", choices=["verbatim", "clean"], default="verbatim",
                    help="verbatim conserva muletillas y repeticiones; clean las quita")
    ap.add_argument("--window", type=float, default=25.0,
                    help="segundos máximos de un segmento antes de consolidar (25); "
                         "el modelo admite hasta ~35 s")
    ap.add_argument("--pause", type=float, default=12.0,
                    help="silencio en segundos para cerrar el segmento (12.0); "
                         "las pausas más cortas quedan dentro de la frase. "
                         "F7 lo cierra al momento")
    ap.add_argument("--min-step", type=float, default=0.4,
                    help="espera mínima entre pasadas (0.4 s)")
    ap.add_argument("--min-audio", type=float, default=0.8,
                    help="audio mínimo antes de la primera pasada (0.8 s)")
    ap.add_argument("--corregir", action="store_true",
                    help="reescribe la cola inestable (borra y retipea); NO usar en "
                         "editores que autocorrigen como el Bloc de notas")
    ap.add_argument("--max-correccion", type=int, default=48,
                    help="caracteres máximos que se reescriben de una vez (48)")
    ap.add_argument("--key-delay", type=float, default=0.003,
                    help="pausa entre pulsaciones en segundos (0.003; 0 = ráfaga)")
    ap.add_argument("--device", default=None, help="índice o nombre del micrófono")
    ap.add_argument("--list-devices", action="store_true", help="lista los micrófonos y sale")
    ap.add_argument("--log", default=None, help="guarda en un fichero cada corrección")
    ap.add_argument("--threads", type=int, default=0, help="hilos de CPU para torch")
    ap.add_argument("--verbose", action="store_true", help="muestra tiempos por pasada")
    args = ap.parse_args(argv)

    import sounddevice as sd

    if args.list_devices:
        print(sd.query_devices())
        return 0

    log = None
    if args.log:
        handle = open(args.log, "a", encoding="utf-8")

        def log(msg: str) -> None:
            handle.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
            handle.flush()

    print("Cargando modelo...", flush=True)
    t0 = time.time()
    transcriber = Transcriber(
        args.model, None if args.language == "auto" else args.language, args.mode, args.threads
    )
    print(f"Modelo listo en {time.time() - t0:.1f}s "
          f"(idioma={args.language}, modo={args.mode}).")

    if args.corregir:
        typer = WindowTyper(max_correction=args.max_correccion,
                            key_delay=args.key_delay, log=log)
    else:
        typer = StreamTyper(key_delay=args.key_delay, log=log)
    buffer = AudioBuffer()

    state = {"paused": False}
    stop = threading.Event()
    force_close = threading.Event()

    def on_audio(indata, frames, time_info, status):  # noqa: ARG001
        buffer.write(indata[:, 0])

    stream_args = {"samplerate": SR, "channels": 1, "dtype": "float32",
                   "blocksize": int(0.05 * SR), "callback": on_audio}
    if args.device is not None:
        stream_args["device"] = args.device

    try:
        stream = sd.InputStream(**stream_args)
    except Exception as exc:
        print(f"No se pudo abrir el micrófono: {exc}", file=sys.stderr)
        print("Prueba `python dictado.py --list-devices` y luego `--device N`.", file=sys.stderr)
        return 1

    import keyboard

    keyboard.add_hotkey("f7", force_close.set, suppress=False)
    keyboard.add_hotkey("f8", lambda: state.__setitem__("paused", not state["paused"]),
                        suppress=False)
    keyboard.add_hotkey("f9", stop.set, suppress=False)

    print("\nHabla y el texto aparecerá en la ventana que tenga el foco.")
    print("No muevas el cursor de sitio mientras dictas.")
    print("F7 = cerrar frase ya · F8 = pausar/reanudar · F9 = salir\n")
    if args.log:
        print(f"(registro de correcciones en {args.log})\n")

    try:
        stream.start()
        dictation_loop(buffer, transcriber, typer, stop,
                       window=args.window, pause=args.pause,
                       min_step=args.min_step, min_audio=args.min_audio,
                       paused=lambda: state["paused"], force_close=force_close,
                       verbose=args.verbose)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        try:
            stream.stop()
            stream.close()
        except Exception:
            pass
        print("\nHecho.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
