# El escribano

Dictado en tiempo real con **Cohere Transcribe 2.0 nano** (local, CPU): hablas al
micro y el texto aparece en el cuadro de texto que tenga el foco, como si
tecleases. En Windows arranca como un widget flotante, sin ventana de terminal.

```
CohereTranscribe\
├─ dictado.py                     motor y versión de consola
├─ dictado_qt.py                  widget flotante (Qt/PySide6)
├─ dictar.bat                     doble clic para abrir el widget (sin consola)
├─ models\cohere-transcribe-2.0-nano\   el modelo (874 MB, copiado de la caché de HF)
├─ .venv\                         entorno de uv (torch CPU + transformers 5 + PySide6)
├─ build_dist.py / hacer_dist.bat generan el instalador de un solo archivo
├─ publicar_release.py / .bat     publican la release en GitHub con el instalador
├─ packaging\                     lanzador C#, stub del instalador, icono y .bat
├─ requirements.lock              versiones fijadas de las dependencias
└─ dist\Instalar-El-Escribano.exe instalador listo para compartir
```

Repositorio: <https://github.com/josuantonsanz/el-escribano>

## Uso

```bat
dictar.bat
:: o, desde la carpeta:
.venv\Scripts\pythonw.exe dictado_qt.py
```

Aparece un widget compacto **siempre encima de las demás ventanas**:

- se puede **arrastrar** a cualquier sitio (recuerda su posición al cerrarlo);
- botones para **minimizar** y **cerrar** en la esquina superior derecha;
- botón grande de **pausa / reanudar** (icono de pausa mientras graba, icono de
  play cuando está en pausa);
- **verde** mientras graba, **rojo** en pausa y **ámbar** mientras carga el
  modelo; mientras procesa una frase, junto a «Grabando» van cambiando unos
  puntos (`. .. ...`) para que veas que se te ha escuchado y que la está
  pasando a texto;
- botón de **ajustes** (engranaje ⚙ en la barra superior): despliega un panel
  debajo del widget con:
  - **Tiempo de espera** para cerrar la frase por silencio: `4 s · Rápido`,
    `8 s · Ágil`, `12 s · Normal` (por defecto) o `20 s · Lento`. Se aplica al
    instante sin reiniciar el dictado y se recuerda entre sesiones;
  - **Micrófono** para elegir entre los dispositivos de entrada del equipo (o
    el predeterminado del sistema); también se recuerda;
  - una **barra de nivel** que se mueve con el sonido que entra por el micro,
    para comprobar de un vistazo que se está oyendo;
- icono **(i)** junto al título: al pulsarlo explica que todo el procesamiento
  se hace en este ordenador con Cohere Transcribe 2 Nano y que no se envía nada
  a ningún sitio;
- clic derecho: menú con las mismas acciones que los atajos.

Los atajos globales funcionan aunque el widget no tenga el foco. Al arrancar, pon
el cursor en el Bloc de notas (o Word, o el navegador) y habla.

| Atajo | Acción |
|-------|--------|
| **F7** | cerrar la frase ya (escribe el punto final sin esperar la pausa) |
| **F8** | pausar / reanudar |
| **F9** | salir y cerrar el widget |

La versión de consola sigue disponible para depurar:
`.venv\Scripts\python.exe dictado.py` (mismos atajos; `Ctrl+C` para salir).

## Cómo escribe (importante)

Por defecto el programa **sólo añade texto, nunca envía retrocesos**: escribe una
palabra cuando dos pasadas seguidas del modelo la confirman. Así funciona igual
en el Bloc de notas de Windows 11, que autocorrige lo que se teclea; con
borrados, esa autocorrección descoloca el texto y se comía trozos de frase.

Al cerrar un segmento (pausa larga o ventana llena) se hace una pasada final sobre
todo el audio pendiente antes de empezar el siguiente, de modo que no se pierde
ninguna palabra en el corte.

Para dictado con pausas a mitad de frase (pueden durar 10 s o más):

- Una pausa solo cierra la frase si dura al menos el tiempo de espera (12 s por
  defecto; se cambia en el engranaje de ajustes o con `--pause`), así que una
  pausa de 10 s no parte la frase. Para cerrar antes, pulsa **F7** o baja el
  tiempo de espera.
- A los 0,8 s de silencio ya se escribe la última palabra, sin puntuación todavía;
  si vuelves a hablar se añade la coma (y la palabra siguiente en minúscula), y
  si la frase se cierra se añade el punto final. Así no hay que esperar la pausa
  entera para ver el texto.
- Los silencios de más de 1,5 s se recortan antes de pasar el audio al modelo:
  una pausa de 10 s no gasta ventana ni CPU.
- Los segmentos pueden durar hasta `--window` segundos de audio útil (25 s por
  defecto, el modelo admite hasta ~35 s). Si una frase larguísima obliga a
  cortar, el siguiente segmento empieza con 1,2 s de audio solapado y se
  descuenta el texto ya escrito sin duplicar palabras.
- Las tildes que el modelo cambia entre pasadas ("si"/"sí") no se tratan como
  palabras distintas, para no cortar la frase por una revisión así.

Si dictas en un editor "normal" (que no toca lo que escribes) puedes activar la
reescritura de la cola inestable:

```bat
.venv\Scripts\python.exe dictado.py --corregir
```

## Opciones útiles

| Opción | Para qué |
|--------|----------|
| `--pause 15` | espera más segundos de silencio antes de cerrar la frase (12 por defecto; sin preferencia guardada en ajustes) |
| `--window 30` | permite segmentos más largos antes de forzar un corte (25 por defecto; máx. ~35) |
| `--mode clean` | quita muletillas y repeticiones (por defecto `verbatim`, fiel); no cambia las pausas ni los cortes |
| `--language auto` | detecta el idioma en vez de forzar español |
| `--list-devices` / `--device N` | elegir micrófono (en el widget también se elige desde el panel de ajustes) |
| `--key-delay 0.008` | teclear más despacio si tu aplicación pierde pulsaciones |
| `--log dictado.log` | registra cada corrección para depurar |
| `--verbose` | muestra el tiempo de cada pasada |

## Crear el instalador para otro PC (`dist\`)

Para pasar el programa a otra persona con un solo archivo:

```bat
hacer_dist.bat
:: o:
.venv\Scripts\python.exe build_dist.py
```

Genera `dist\Instalar-El-Escribano.exe` (~995 MB). Ese único archivo incluye
Python 3.13.9 embebido, todas las dependencias fijadas en `requirements.lock`
(torch CPU, transformers, PySide6, etc.), el modelo, `dictado.py`,
`dictado_qt.py`, el lanzador sin consola `Dictar.exe` y el icono; en el equipo
destino no hace falta Python ni Internet y no pide permisos de administrador.

Al ejecutarlo en el otro PC:

- se elige la carpeta de instalación (por defecto
  `%LOCALAPPDATA%\ElEscribano`; ocupa unos 1,8 GB);
- se crean accesos directos llamados **El escribano** en el escritorio y en el
  menú Inicio, que abren directamente el widget flotante sin ventana de terminal;
- se puede lanzar el widget al terminar la instalación;
- `Desinstalar.bat` en la carpeta instalada borra los accesos directos.

Qué hace el pipeline (`build_dist.py`):

1. descarga y cachea el Python embebido oficial de Python 3.13.9 (verifica su
   SHA-256) y lo extrae en `build\`; le instala con `uv` las dependencias de
   `requirements.lock` para Windows;
2. copia `dictado.py`, `dictado_qt.py`, el modelo, `README.md`, el icono y los
   `.bat` de `packaging\`;
3. prueba el programa con ese Python embebido: carga el modelo de verdad y crea
   el widget Qt en modo sin pantalla;
4. compila `packaging\launcher.cs` como `Dictar.exe` (lanzador sin consola con
   el icono) y `packaging\installer_stub.cs` con el `csc` de .NET Framework
   (incluido en Windows), y le pega el ZIP del programa al instalador;
5. verifica el `.exe` final ejecutándolo en modo silencioso
   (`--silent --dir ...`), comprobando los archivos extraídos, que el acceso
   directo apunta a `Dictar.exe` y volviendo a cargar el modelo desde la copia
   instalada.

El icono (`packaging\ElEscribano.ico`) se regenera con
`.venv\Scripts\python.exe packaging\make_icon.py`.

## Actualizaciones desde la app

Al arrancar, la copia instalada consulta la última release de
`josuantonsanz/el-escribano` en GitHub. Si hay una versión más nueva que la
instalada, aparece un pequeño botón **Actualizar** en la barra superior del
widget (si no hay novedades o no hay Internet, no aparece nada). Al pulsarlo:

1. pide confirmación y descarga a temporal el instalador de la release;
2. comprueba su SHA-256 contra el archivo `SHA256SUMS.txt` publicado;
3. lanza el instalador en modo silencioso sobre la misma carpeta, que espera a
   que el widget se cierre, sustituye los archivos y vuelve a abrir El escribano.

El repositorio es público, así que la app no guarda ningún token. El aviso de
SmartScreen del instalador sigue saliendo mientras no esté firmado.

## Publicar una versión nueva

1. Sube la versión en `pyproject.toml` (por ejemplo `0.3.0`).
2. Genera el instalador: `hacer_dist.bat`.
3. Haz commit de los cambios en `main`.
4. Ejecuta `publicar_release.bat` (con `gh` autenticado): hace `git push`,
   calcula el SHA-256, crea `build\SHA256SUMS.txt` y publica la release
   `v<versión>` con `dist\Instalar-El-Escribano.exe` y `SHA256SUMS.txt`.

Los equipos que tengan instalada una versión anterior verán el botón
**Actualizar** la próxima vez que abran el widget.

Necesita Internet la primera vez (después `uv` y `build\cache` reutilizan lo
descargado), `uv` en el PATH y Windows. Para conservar `build\stage` y el ZIP
tras la construcción: `hacer_dist.bat --keep-build`.

El `.exe` no está firmado, así que Windows SmartScreen puede mostrar un aviso
la primera vez; se continúa con "Más información" → "Ejecutar de todas formas".

## Notas

- Todo corre en CPU (RTF ≈ 0,1-0,2: sobra para tiempo real). El modelo se carga
  desde `models\`, sin conexión.
- No muevas el cursor de sitio mientras dictas: el texto va al foco actual.
- Recrear el entorno: `uv venv --python 3.13` y luego
  `uv pip install torch --index-url https://download.pytorch.org/whl/cpu` más
  `uv pip install transformers sounddevice soundfile numpy keyboard PySide6-Essentials`.
- En el repositorio de GitHub no se suben `models\`, `.venv\`, `build\` ni
  `dist\` (el modelo pesa 874 MB). Para reconstruir en otro PC hay que copiar la
  carpeta `models\cohere-transcribe-2.0-nano` o descargarla de Hugging Face
  (`CohereLabs/cohere-transcribe-2.0-nano`).
