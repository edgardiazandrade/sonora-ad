"""Análisis multimodal del capítulo con Gemini para guion de doblaje (es-MX) y audiodescripción."""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from src.config import DEFAULT_GEMINI_MODEL, get_gemini_model_candidates, resolve_gemini_model
from src.context_loader import (
    load_character_collage,
    load_character_images,
    load_series_guide,
    load_voice_config,
)
from src.gemini_quota import (
    GeminiQuotaLimitError,
    check_gemini_quota_before_call,
    record_gemini_usage,
)
from src.media import get_media_duration, make_analysis_clip

VoiceProfile = Literal[
    "narrator_ad",
    "female_young",
    "female_adult",
    "female_child",
    "male_young",
    "male_adult",
    "male_child",
    "narrator_story",
]


EmotionType = Literal[
    "neutral",
    "cheerful",
    "sad",
    "excited",
    "angry",
    "whispering",
]


class GeminiSegment(BaseModel):
    type: Literal["dialogue", "ad"] = Field(
        description="'dialogue' para diálogos hablados de personajes; 'ad' para audiodescripción."
    )
    start_time: str = Field(
        description="Marca de tiempo exacta de inicio leída del reloj en pantalla, formato 'MM:SS.s' (ej. '01:57.5')."
    )
    end_time: str = Field(
        description="Marca de tiempo exacta de fin leída del reloj en pantalla, formato 'MM:SS.s' (ej. '01:59.2')."
    )
    speaker_id: str = Field(
        description="Identificador consistente por personaje (ej. 'SORANO', 'KOHARU', 'CHAR_01', 'AD')."
    )
    character_name: str = Field(
        description="Nombre consistente del personaje en español (ej. 'Sorano', 'Koharu', 'Amigo', 'Narrador AD')."
    )
    voice_profile: VoiceProfile = Field(
        description="Usar 'male_*' para hombres, 'female_*' para mujeres y SIEMPRE 'narrator_ad' cuando type='ad'."
    )
    emotion: EmotionType = Field(
        default="neutral",
        description="Emoción del diálogo ('neutral', 'cheerful', 'sad', 'excited', 'angry', 'whispering'). Usar SIEMPRE 'neutral' cuando type='ad'.",
    )
    is_thought: bool = Field(
        default=False,
        description="True SOLO si es un pensamiento interno / monólogo interior en voz en off (el personaje piensa sin mover los labios). False si habla en voz alta o es AD.",
    )
    text: str = Field(
        description="Texto 100% en español neutro de México (es-MX), alfabeto latino, listo para TTS."
    )


class SubtitleSpeakerTag(BaseModel):
    idx: int = Field(description="Índice exacto de la línea de subtítulo proporcionada.")
    character_name: str = Field(
        description="Nombre o rol de quien habla (ej. 'Dimash', 'Entrevistador', 'Mujer', 'Productor')."
    )
    voice_profile: VoiceProfile = Field(
        description="Género real escuchado en el audio: 'male_adult'/'male_young' (hombre) o 'female_adult'/'female_young' (mujer)."
    )


class GeminiChunkScript(BaseModel):
    summary: str = Field(description="Resumen breve del bloque en español neutro de México.")
    segments: list[GeminiSegment] = Field(
        description="Lista cronológica de diálogos y audiodescripciones sin solapamientos."
    )
    subtitle_speakers: list[SubtitleSpeakerTag] = Field(
        default_factory=list,
        description="Si se incluyeron líneas numeradas de subtítulos en el prompt, etiqueta quién habla y su género real escuchado en el audio.",
    )


class Segment(BaseModel):
    type: Literal["dialogue", "ad"] = Field(
        description="'dialogue' para diálogos de personajes; 'ad' para audiodescripción."
    )
    start_sec: float = Field(description="Segundo exacto de inicio dentro del clip/capítulo (>= 0).")
    end_sec: float = Field(description="Segundo exacto de fin dentro del clip/capítulo (> start_sec).")
    speaker_id: str = Field(
        description="Identificador consistente por personaje (ej. 'CHAR_01', 'CHAR_02', 'AD')."
    )
    character_name: str = Field(
        description="Nombre del personaje si se conoce, o descripción breve (ej. 'Sorano', 'Narrador AD')."
    )
    voice_profile: VoiceProfile = Field(
        description="Perfil de voz en español. Usar siempre 'narrator_ad' cuando type='ad'."
    )
    emotion: EmotionType = Field(
        default="neutral",
        description="Emoción del diálogo ('neutral', 'cheerful', 'sad', 'excited', 'angry', 'whispering'). Siempre 'neutral' para AD.",
    )
    is_thought: bool = Field(
        default=False,
        description="True si el diálogo es un pensamiento interno / monólogo interior en voz en off.",
    )
    text: str = Field(description="Texto en español neutro de México (es-MX) listo para TTS.")


class EpisodeScript(BaseModel):
    summary: str = Field(description="Resumen breve del fragmento o capítulo en español.")
    segments: list[Segment] = Field(
        description="Lista cronológica de diálogos y audiodescripciones sin solapamientos."
    )


_TS_RE = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)\s*$")


def parse_mmss(ts: str, max_sec: float | None = None) -> float | None:
    """Convierte 'MM:SS', 'MM:SS.s' o 'HH:MM:SS.s' a segundos reales de forma determinista."""
    raw = str(ts).strip()
    match = _TS_RE.match(raw)
    if match:
        h_str, m_str, s_str = match.groups()
        hours = int(h_str) if h_str is not None else 0
        minutes = int(m_str)
        seconds = float(s_str)
        if seconds >= 60.0:
            # Corrección si el modelo escribió algo raro como '01:75'
            return None
        total = hours * 3600.0 + minutes * 60.0 + seconds
    else:
        try:
            total = float(raw)
        except ValueError:
            return None

    if total < 0.0:
        return None
    if max_sec is not None and total > max_sec + 0.5:
        return None
    if max_sec is not None:
        total = min(total, max_sec)
    return round(total, 2)


_ANALYSIS_PROMPT = """\
Analiza este bloque de anime (audio original en japonés; puede incluir subtítulos en español pegados en la imagen o venir sin subtítulos).
En la esquina superior izquierda del video hay un RELOJ BLANCO en formato MM:SS que empieza en 00:00.

REGLAS OBLIGATORIAS:

1. MARCAS DE TIEMPO EXACTAS (`start_time` y `end_time`):
   - Lee SIEMPRE el reloj blanco MM:SS de la esquina superior izquierda.
   - Escribe `start_time` y `end_time` en formato `"MM:SS.s"` (por ejemplo: `"00:06.3"`, `"01:57.5"`, `"07:41.2"`).
   - NUNCA conviertas MM:SS a un número decimal pegado (por ejemplo, 1 minuto 57 segundos es `"01:57.0"`, JAMÁS `157`).
   - Cada segmento debe durar al menos 0.5 segundos y NO debe exceder la duración real del bloque.
   - Ordena todos los segmentos cronológicamente y evita que dos segmentos se encimen.

2. ESPAÑOL NEUTRO DE MÉXICO (es-MX) AL 100%:
   - TODO el texto (diálogos y audiodescripciones) debe estar en español neutro de México (usa "ustedes", evita modismos de España como "vale", "tío", "vosotros", "ordenador", "móvil", "os", y evita voseo argentino como "vos", "tenés", "mirá").
   - Adapta ligeramente los subtítulos si vienen en español de España o demasiado largos para que suenen naturales en español mexicano y quepan en su tiempo.
   - Usa ÚNICAMENTE alfabeto latino en español. PROHIBIDO escribir japonés ni en kanji/hiragana/katakana NI en romaji fonético (como "Nandaka", "Wasawa", "Kanben", etc.); traduce siempre el significado real al español neutro de México.

3. OPENING (OP) Y ENDING (ED) — NO DOBLAR CANCIONES:
   - Durante la canción de apertura (opening) o de cierre (ending) con créditos en pantalla:
     * NO generes segmentos `dialogue` ni traduzcas la letra cantada.
     * En el OPENING (solo si aparece en los primeros minutos del episodio), aprovecha unos **30 a 40 segundos** (divididos en **3 a 5 segmentos `ad`** con pausas naturales de 2–3 s entre ellos, dejando sonar el resto de la canción) para:
       a) Anunciar el opening y el título en pantalla (si se muestra).
       b) Dar una presentación visual más detallada de los personajes principales visibles (cabello, ropa, rasgos y ambiente).
       c) Dar un mini resumen de contexto más completo (2–3 frases claras) sobre la premisa del episodio actual SIN spoilers.
     * En el ENDING (créditos musicales al final del episodio), emite SOLO 1 segmento `ad` breve al inicio (ej. `"Comienza el tema de cierre con los créditos."`) y deja sonar la música. NUNCA llames "opening" ni "apertura" a los créditos finales.

4. DOBLAJE (`type`: "dialogue"):
   - Si hay subtítulos en español en pantalla, úsalos como base y sincronízalos al momento exacto en que habla cada personaje.
   - Si NO hay subtítulos en pantalla (o faltan en alguna escena), traduce directamente desde el audio original en japonés al español neutro de México sin inventar diálogos que no se escuchen.
   - **IDENTIFICACIÓN DE QUIÉN HABLA (PRIORIZA EL AUDIO REAL, NO SOLO LA CÁMARA):**
     * En anime son muy frecuentes los planos de reacción y voces fuera de cámara (ej. en pantalla aparece un hombre escuchando en silencio mientras habla una mujer fuera de cámara, o viceversa, o pensamientos en voz en off).
     * **ESCUCHA SIEMPRE EL TIMBRE Y GÉNERO DE LA VOZ EN EL AUDIO ORIGINAL** (voz femenina/aguda vs. masculina/grave) ANTES de decidir `character_name` y `voice_profile`. Si en pantalla está un hombre pero en el audio se oye voz femenina, el hablante ES la mujer (`female_*`).
     * **PRIORIZA SIEMPRE LA VOZ EN PRIMER PLANO (VOLUMEN PRINCIPAL):** dobla los diálogos principales que se escuchan en primer plano; ignora murmullos lejanos, bullicio de multitudes o conversaciones de fondo irrelevantes que compitan con la escena principal.
     * En intercambios rápidos entre dos personajes, **SEPARA cada intervención en su propio segmento** con su respectivo hablante; NUNCA mezcles a dos personajes en un mismo segmento usando guiones (`—`).
   - Mantén un `speaker_id`, `character_name` y `voice_profile` consistentes para cada personaje (usa siempre `male_*` para voces masculinas y `female_*` para voces femeninas; no cambies de género a un mismo personaje).
   - **PENSAMIENTOS / MONÓLOGO INTERNO (`is_thought`):** marca `is_thought: true` cuando el personaje esté pensando en silencio (voz en off interior sin mover los labios); marca `false` cuando hable en voz alta o sea AD.
   - Nunca uses `narrator_ad` para diálogos.

5. AUDIODESCRIPCIÓN (`type`: "ad") — OBLIGATORIA, RICA Y DINÁMICA SEGÚN LA PAUSA:
   - Este proyecto es para personas con discapacidad visual (PCD visual).
   - Distribuye audiodescripciones de forma constante a lo largo de TODO el bloque (inicio, medio y final: incluye entre **10 y 16 AD por cada bloque de 4 min**, aprovechando pausas SIN diálogo desde **1.2 segundos**).
   - **Longitud dinámica (~2.7 palabras por segundo de pausa):**
     * Pausa corta (`1.2–2.5 s`): **3 a 6 palabras** (gesto, mirada, expresión).
     * Pausa media (`2.5–5.0 s`): **7 a 13 palabras** (acción completa + personaje).
     * Pausa larga (`5.0–10.0+ s` o Opening): **14 a 28 palabras** (escenario, vestimenta, detalles visuales ricos).
   - NUNCA encimes una audiodescripción con un diálogo y NUNCA inventes acciones visuales que no aparezcan en pantalla.
   - Usa siempre `speaker_id`: `"AD"`, `character_name`: `"Narrador AD"`, `voice_profile`: `"narrator_ad"`.
   - Redacta en tiempo presente, en español neutro de México, claro, objetivo y sin spoilers.
   - Describe cambios de escena, lugares, acciones clave, expresiones, entradas/salidas de personajes, objetos importantes y texto en pantalla (carteles, mensajes de celular, títulos).

Devuelve únicamente el objeto JSON que cumple el esquema solicitado.
"""


_DUB_ONLY_PROMPT = """\
Analiza este bloque de anime (audio original en japonés; puede incluir subtítulos en español pegados en la imagen o venir sin subtítulos).
En la esquina superior izquierda del video hay un RELOJ BLANCO en formato MM:SS que empieza en 00:00.

TU ÚNICA TAREA ES EXTRAER EL DOBLAJE (`type`: "dialogue"). NO generes segmentos `"ad"`.

REGLAS OBLIGATORIAS:

1. MARCAS DE TIEMPO EXACTAS (`start_time` y `end_time`):
   - Lee SIEMPRE el reloj blanco MM:SS de la esquina superior izquierda.
   - Escribe `start_time` y `end_time` en formato `"MM:SS.s"` (por ejemplo: `"00:06.3"`, `"01:57.5"`, `"07:41.2"`).
   - NUNCA conviertas MM:SS a un número decimal pegado (1 minuto 57 segundos es `"01:57.0"`, JAMÁS `157`).
   - Cada segmento debe durar al menos 0.5 segundos y NO debe exceder la duración real del bloque.
   - Ordena todos los segmentos cronológicamente y evita que dos diálogos se encimen.

2. ESPAÑOL NEUTRO DE MÉXICO (es-MX) AL 100%:
   - TODO el texto debe estar en español neutro de México (usa "ustedes", evita modismos de España como "vale", "tío", "vosotros", "ordenador", "móvil", "os", y evita voseo argentino como "vos", "tenés", "mirá").
   - Adapta ligeramente los subtítulos si vienen en español de España o demasiado largos para que suenen naturales y quepan en su tiempo.
   - Usa ÚNICAMENTE alfabeto latino en español. PROHIBIDO escribir japonés ni en kanji/hiragana/katakana NI en romaji fonético; traduce siempre todo al español neutro de México.

3. OPENING (OP) Y ENDING (ED) — NO DOBLAR CANCIONES:
   - Si en este bloque suena la canción de apertura (opening) o de cierre (ending) con créditos en pantalla:
     * NO generes segmentos `dialogue` durante la canción.
     * NO transcribas ni traduzcas la letra cantada.

4. CONSISTENCIA DE PERSONAJES (`type`: "dialogue"):
   - Si hay subtítulos en español en pantalla, úsalos como base y sincronízalos al momento exacto en que habla el personaje; si NO hay subtítulos, traduce directamente del audio original en japonés sin inventar diálogos.
   - **PRIORIZA EL TIMBRE Y PRIMER PLANO DEL AUDIO REAL SOBRE LA CÁMARA:** si en pantalla aparece un hombre en silencio (plano de reacción) pero en el audio habla una mujer fuera de cámara (o viceversa), asigna siempre `character_name` y `voice_profile` según la voz principal que REALMENTE se escucha (`female_*` vs `male_*`). Prioriza siempre las voces en primer plano (volumen principal) e ignora murmullos o bullicio de fondo irrelevante. Separa siempre intercambios rápidos en segmentos individuales (nunca juntes dos hablantes con guiones `—`).
   - Mantén un `speaker_id`, `character_name` y `voice_profile` consistentes para cada personaje (usa siempre `male_*` para voces masculinas y `female_*` para voces femeninas).
   - Marca `is_thought: true` cuando el personaje piense en silencio (monólogo interior en voz en off sin mover los labios), y `false` cuando hable en voz alta.
   - Nunca uses `narrator_ad` para diálogos.

Devuelve únicamente el objeto JSON que cumple el esquema solicitado (solo con elementos `type: "dialogue"`).
"""

_AD_ONLY_PROMPT = """\
Analiza este bloque de anime que YA TIENE AUDIO EN ESPAÑOL (doblaje).
En la esquina superior izquierda del video hay un RELOJ BLANCO en formato MM:SS que empieza en 00:00.

TU TAREA TIENE DOS PARTES PARA GARANTIZAR QUE LA AUDIODESCRIPCIÓN NUNCA PISE UN DIÁLOGO:
1. MARCAR TODOS LOS INTERVALOS DONDE ALGUIEN HABLA (`type`: "dialogue"):
   - NO transcribas la frase completa; basta poner `text`: `"..."`, `speaker_id`: `"SPEECH"`, `character_name`: `"Voz"`, `voice_profile`: `"male_young"`.
   - Marca con precisión el inicio y fin (`start_time` y `end_time`) de CADA intervención hablada en primer plano (volumen principal), ajustado estrictamente a cuando se oye voz (ignora murmullos lejanos o bullicio de fondo y NO juntes pausas de silencio dentro de un intervalo de diálogo).
2. GENERAR AUDIODESCRIPCIÓN (`type`: "ad") PARA PERSONAS CON DISCAPACIDAD VISUAL (PCD visual):
   - Incluye entre **10 y 16 audiodescripciones por cada bloque de 4 minutos**, bien distribuidas al inicio, medio y final (no dejes minutos enteros sin AD si hay pausas).
   - Colócalas ÚNICAMENTE en pausas reales SIN diálogo desde **1.2 segundos** entre los intervalos `"dialogue"`.
   - **Longitud dinámica según la pausa (~2.7 palabras por segundo libre):**
     * Pausa corta (`1.2–2.5 s`): **3 a 6 palabras** (ej. *"Maomao sonríe en silencio."*).
     * Pausa media (`2.5–5.0 s`): **7 a 13 palabras** (acción completa y expresión).
     * Pausa larga (`5.0–10.0+ s` o Opening): **14 a 28 palabras** (detalles ricos de escenario, ropa, iluminación y contexto).
   - Usa siempre `type`: `"ad"`, `speaker_id`: `"AD"`, `character_name`: `"Narrador AD"`, `voice_profile`: `"narrator_ad"`.
   - Describe cambios de escena, lugares, acciones clave, expresiones, entradas/salidas, objetos importantes y texto relevante en pantalla (títulos, letreros, mensajes).

REGLAS OBLIGATORIAS:
- Lee SIEMPRE el reloj blanco MM:SS de la esquina superior izquierda y escribe `start_time` y `end_time` en formato `"MM:SS.s"` (ej. `"01:57.5"`, JAMÁS `157`).
- TODO texto `ad` debe estar 100% en español neutro de México (es-MX), tiempo presente, objetivo, sin spoilers y solo alfabeto latino (cero japonés ni romaji).
- Si en este bloque suena el OPENING (canción de apertura al inicio del episodio), aprovecha unos **30 a 40 segundos** (en **3 a 5 segmentos `ad`** con pausas naturales, dejando sonar el resto de la canción) para anunciar el título en pantalla, presentar con buen detalle visual a los personajes principales que aparecen y dar un mini resumen de contexto más completo (2–3 frases) del episodio actual SIN spoilers. En el ENDING (créditos al final del episodio), marca SOLO 1 AD breve al inicio ("Comienza el tema de cierre con los créditos.") y NUNCA lo llames "opening".

Devuelve únicamente el objeto JSON que cumple el esquema solicitado.
"""

_GENERAL_BOTH_PROMPT = """\
Analiza este bloque de video general (entrevista, documental, tráiler, charla, concierto o video de YouTube en CUALQUIER idioma: español, inglés, kazajo, ruso, japonés, coreano, francés, etc., con o sin subtítulos).
En la esquina superior izquierda del video hay un RELOJ BLANCO en formato MM:SS que empieza en 00:00.

ESTE PROYECTO ES PARA PERSONAS CON DISCAPACIDAD VISUAL (PCD VISUAL): ES OBLIGATORIO INCLUIR TANTO DOBLAJE (`dialogue`) COMO AUDIODESCRIPCIÓN (`ad`).

REGLAS OBLIGATORIAS:
1. MARCAS DE TIEMPO EXACTAS (`start_time` y `end_time`):
   - Lee SIEMPRE el reloj blanco MM:SS de la esquina superior izquierda y escribe en formato `"MM:SS.s"` (ej. `"01:57.5"`, JAMÁS `157`).
   - Ordena cronológicamente y evita solapamientos.
2. ESPAÑOL NEUTRO DE MÉXICO (es-MX) AL 100%:
   - Traduce directamente desde el audio original (y subtítulos si hay) a español neutro de México natural, fluido y respetuoso.
   - PROHIBIDO dejar frases sin traducir en el idioma original ni en transliteración fonética; usa únicamente alfabeto latino en español.
3. DOBLAJE (`type`: "dialogue"):
   - Prioriza siempre la voz principal en primer plano (ignora murmullos de público o ruido de fondo).
   - Escucha el timbre real de la voz (masculina vs. femenina) antes de asignar `character_name` y `voice_profile` (`male_*` o `female_*`), incluso si la cámara muestra a otra persona o imágenes de apoyo (B-roll).
   - NO dobles canciones cantadas (si alguien canta una canción, deja sonar la música y describe brevemente en AD).
   - Mantén `speaker_id` y `character_name` consistentes. Usa `is_thought: false`.
4. AUDIODESCRIPCIÓN (`type`: "ad") — OBLIGATORIA EN CADA BLOQUE:
   - DEBES incluir entre **8 y 14 segmentos `type: "ad"`** por cada bloque de 3–4 minutos (inicio, desarrollo y cierre). Nunca devuelvas 0 segmentos `ad`.
   - Aprovecha pausas sin diálogo desde **1.0 segundo**, transiciones musicales, intros, textos/títulos en pantalla y planos visuales clave (~2.7 palabras por segundo libre).
   - Describe en tiempo presente: qué lugar aparece, quién está en pantalla, acciones visuales, expresiones, vestimenta y cualquier texto o logotipo importante.
   - Usa siempre `speaker_id`: `"AD"`, `character_name`: `"Narrador AD"`, `voice_profile`: `"narrator_ad"`, `emotion`: `"neutral"`, `is_thought`: `false`.

Devuelve únicamente el objeto JSON que cumple el esquema solicitado.
"""

_GENERAL_AD_PROMPT = """\
Analiza este bloque de video general (tráiler, película, documental, entrevista o video de YouTube) para generar EXCLUSIVAMENTE AUDIODESCRIPCIÓN (`type`: "ad") orientada a personas ciegas o con baja visión.
En la esquina superior izquierda del video hay un RELOJ BLANCO en formato MM:SS que empieza en 00:00.

TU TAREA PRINCIPAL ES GENERAR SEGMENTOS `type: "ad"` (AUDIODESCRIPCIÓN). NO DOBLES NI TRADUZCAS LOS DIÁLOGOS HABLADOS.

REGLAS OBLIGATORIAS:
1. MARCAS DE TIEMPO EXACTAS (`start_time` y `end_time`):
   - Lee SIEMPRE el reloj blanco MM:SS de la esquina superior izquierda y escribe en formato `"MM:SS.s"` (ej. `"00:12.4"`, JAMÁS `124`).
   - Ordena cronológicamente y NO encimes segmentos.
2. AUDIODESCRIPCIÓN (`type`: "ad") — OBLIGATORIA, RICA Y PUNTUAL:
   - DEBES generar entre **10 y 18 segmentos `type: "ad"`** distribuidos a lo largo de TODO el bloque (inicio, medio y final).
   - Coloca cada `ad` en pausas sin diálogo (desde **1.0 segundo**), intros, transiciones musicales, cambios de plano y momentos donde aparezcan títulos, letreros o acciones visuales importantes.
   - Redacta en español neutro de México (es-MX), tiempo presente, claro, objetivo y conciso (~2.7 palabras por segundo disponible; ej. 4–8 palabras en pausas cortas, 10–20 palabras en pausas largas).
   - Describe lugares, personajes, acciones, expresiones faciales, efectos visuales y texto en pantalla.
   - Usa siempre `type`: `"ad"`, `speaker_id`: `"AD"`, `character_name`: `"Narrador AD"`, `voice_profile`: `"narrator_ad"`, `emotion`: `"neutral"`, `is_thought`: `false`.
3. NO GENERES DOBLAJE (`dialogue`):
   - Como el usuario escuchará el audio original del video, NO transcribas ni traduzcas lo que dicen los personajes; genera ÚNICAMENTE segmentos `type: "ad"`.

Devuelve únicamente el objeto JSON que cumple el esquema solicitado (únicamente elementos `type: "ad"`).
"""

_GENERAL_DUB_PROMPT = """\
Analiza este bloque de video general (entrevista, documental, charla o video de YouTube en CUALQUIER idioma: kazajo, ruso, inglés, japonés, coreano, francés, etc., con o sin subtítulos).
En la esquina superior izquierda del video hay un RELOJ BLANCO en formato MM:SS que empieza en 00:00.

TU ÚNICA TAREA ES EXTRAER EL DOBLAJE (`type`: "dialogue"). NO generes segmentos `"ad"`.

REGLAS OBLIGATORIAS:
1. Lee SIEMPRE el reloj blanco MM:SS y escribe `start_time` y `end_time` en formato `"MM:SS.s"` (JAMÁS `157`).
2. Traduce todo al español neutro de México (es-MX) natural y conversacional desde el audio original (sin dejar palabras sin traducir).
3. Prioriza siempre la voz principal en primer plano; escucha el timbre real del audio (masculina vs. femenina) para asignar `voice_profile` (`male_*` o `female_*`) y mantén nombres consistentes por hablante.
4. NO traduzcas ni dobles canciones cantadas; deja sonar la música.

Devuelve únicamente el objeto JSON que cumple el esquema solicitado (solo elementos `type: "dialogue"`).
"""

_PROMPTS_BY_MODE: dict[str, str] = {
    "dub": _DUB_ONLY_PROMPT,
    "ad": _AD_ONLY_PROMPT,
    "both": _ANALYSIS_PROMPT,
}


def _convert_gemini_script(
    raw_script: GeminiChunkScript,
    max_duration: float,
    mode: Literal["dub", "ad", "both"] = "both",
) -> EpisodeScript:
    """Convierte marcas MM:SS.s de Gemini a segundos flotantes reales y filtra por modo."""
    converted: list[Segment] = []
    for seg in raw_script.segments:
        if mode == "dub" and seg.type != "dialogue":
            continue
        # En mode == "ad" conservamos también los intervalos "dialogue" como máscara de voz
        # para garantizar matemáticamente que la AD nunca pise un diálogo hablado.

        start_sec = parse_mmss(seg.start_time, max_sec=max_duration)
        end_sec = parse_mmss(seg.end_time, max_sec=max_duration)
        if start_sec is None or end_sec is None:
            continue
        if end_sec <= start_sec:
            end_sec = min(max_duration, start_sec + 1.5)
        if start_sec >= max_duration - 0.15:
            continue
        # Evitar segmentos absurdos tipo AD de 100s (permitir hasta 12s en pausas largas u opening)
        if seg.type == "ad" and (end_sec - start_sec) > 12.0:
            end_sec = min(max_duration, start_sec + 10.0)
        if seg.type == "dialogue" and (end_sec - start_sec) > 12.0:
            end_sec = min(max_duration, start_sec + 8.0)

        voice_profile: VoiceProfile = "narrator_ad" if seg.type == "ad" else seg.voice_profile
        if seg.type == "dialogue" and voice_profile == "narrator_ad":
            voice_profile = "female_young"

        converted.append(
            Segment(
                type=seg.type,
                start_sec=round(start_sec, 2),
                end_sec=round(end_sec, 2),
                speaker_id="AD" if seg.type == "ad" else seg.speaker_id.strip(),
                character_name="Narrador AD" if seg.type == "ad" else seg.character_name.strip(),
                voice_profile=voice_profile,
                emotion="neutral" if seg.type == "ad" else seg.emotion,
                is_thought=False if seg.type == "ad" else bool(getattr(seg, "is_thought", False)),
                text=seg.text.strip(),
            )
        )

    converted.sort(key=lambda s: (s.start_sec, s.end_sec))
    return EpisodeScript(summary=raw_script.summary.strip(), segments=converted)


class PolishedLine(BaseModel):
    i: int = Field(description="Índice exacto del segmento original.")
    text: str = Field(description="Texto pulido en español neutro de México (es-MX).")


class PolishedBatch(BaseModel):
    lines: list[PolishedLine] = Field(
        description="Lista con el mismo número de elementos e índices `i`, solo con el texto pulido."
    )


_POLISH_PROMPT = """\
Eres un editor profesional de doblaje al español neutro de México (es-MX) y corrector de audiodescripción (AD) para personas con discapacidad visual.

Recibirás una lista compacta de líneas (`i`, `t` = d/ad, `dur` = segundos libres reales, `max_w` = máximo dinámico de palabras para esa pausa, `c` = personaje, `text`) y la guía de la serie.
Tu trabajo es PULIR ÚNICAMENTE `text` para cada índice `i`:
1. Corrige todo a español neutro de México (es-MX): usa "ustedes", elimina modismos de España ("vale", "tío", "vosotros", "móvil", "ordenador", "os") y voseo argentino ("vos", "tenés", "mirá").
2. Aplica el glosario y criterios de la guía de la serie (ej. "bastón blanco", nombres oficiales exactos, trato de tú, cero tono paternalista hacia la discapacidad).
3. Asegúrate de que no quede NINGÚN carácter japonés (kanji, hiragana, katakana) NI frases en japonés romaji sin traducir (ej. "Nandaka", "Kanben", "Wasawa"); tradúcelas o corrígelas siempre al español natural.
4. Respeta dinámicamente `max_w` (calculado según los segundos libres `dur`): si una línea excede `max_w`, condénsala con naturalidad sin perder el sentido; si es una pausa larga o parte del opening con `max_w` alto, conserva toda la riqueza descriptiva sin recortarla innecesariamente.
5. Ritmo y puntuación natural para voz HD (Chirp 3 / Azure): haz los diálogos conversacionales y fluidos, conserva signos completos (`¿...?`, `¡...!`), usa comas para respiraciones breves, puntos suspensivos (`...`) para pausas o dudas, y divide oraciones rígidas o muy largas en frases claras. NUNCA insertes etiquetas técnicas como `[pause]` ni SSML.
6. Conserva TODOS los índices `i` exactamente sin agregar ni eliminar líneas.

Devuelve únicamente el JSON `PolishedBatch`.
"""


def _extract_usage_metrics(
    response: object,
    model_name: str,
    label: str,
    elapsed_sec: float,
) -> dict[str, object]:
    """Extrae métricas reales de `response.usage_metadata` de Gemini."""
    usage = getattr(response, "usage_metadata", None)
    metrics: dict[str, object] = {
        "label": label,
        "model": model_name,
        "elapsed_sec": round(elapsed_sec, 2),
        "prompt_tokens": int(getattr(usage, "prompt_token_count", 0) or 0),
        "output_tokens": int(getattr(usage, "candidates_token_count", 0) or 0),
        "cached_tokens": int(getattr(usage, "cached_content_token_count", 0) or 0),
        "thoughts_tokens": int(getattr(usage, "thoughts_token_count", 0) or 0),
        "total_tokens": int(getattr(usage, "total_token_count", 0) or 0),
        "by_modality": {},
    }
    details = getattr(usage, "prompt_tokens_details", None) or []
    by_mod: dict[str, int] = {}
    for item in details:
        mod = str(getattr(item, "modality", "") or "").split(".")[-1].lower()
        cnt = int(getattr(item, "token_count", 0) or 0)
        if mod:
            by_mod[mod] = by_mod.get(mod, 0) + cnt
    metrics["by_modality"] = by_mod
    return metrics


def _generate_with_fallbacks(
    client: genai.Client,
    contents: list[object],
    candidate_models: list[str],
    schema: type[BaseModel],
    label: str,
    temperature: float = 0.15,
    metrics_out: list[dict[str, object]] | None = None,
    immediate_cascade: bool = False,
    quota_scope: str | None = None,
    daily_token_limit: int | None = None,
) -> tuple[str, str]:
    """Ejecuta generate_content: cascada inmediata (1 intento/modelo) o reintentos sobre 1 modelo."""
    models_to_try = [m for m in candidate_models if m] or [DEFAULT_GEMINI_MODEL]
    last_exc: Exception | None = None

    if immediate_cascade:
        last_retry_waits = [10, 25, 45]
        for idx, model_name in enumerate(models_to_try, start=1):
            is_last = idx == len(models_to_try)
            waits = last_retry_waits if is_last else []
            for attempt in range(len(waits) + 1):
                if attempt == 0:
                    print(f"[Gemini:{label}] Intento {idx}/{len(models_to_try)} con {model_name} ...")
                else:
                    print(f"[Gemini:{label}] Ejecutando con {model_name} ...")
                t0 = time.time()
                try:
                    check_gemini_quota_before_call(scope=quota_scope, max_tokens_override=daily_token_limit)
                    response = client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=schema,
                            temperature=temperature,
                        ),
                    )
                    if response.text:
                        m = _extract_usage_metrics(response, model_name, label, time.time() - t0)
                        day_usage = record_gemini_usage(
                            prompt_tokens=int(m["prompt_tokens"]),
                            output_tokens=int(m["output_tokens"]),
                            total_tokens=int(m["total_tokens"]),
                            model=model_name,
                            scope=quota_scope,
                        )
                        if metrics_out is not None:
                            metrics_out.append(m)
                        print(
                            f"[Métricas:{label}] modelo={m['model']} | "
                            f"entrada={m['prompt_tokens']} (caché={m['cached_tokens']}) | "
                            f"salida={m['output_tokens']} | tiempo={m['elapsed_sec']}s | "
                            f"hoy={day_usage['total_tokens']:,}/{day_usage['max_tokens']:,} tok "
                            f"({day_usage['requests']}/{day_usage['max_requests']} req)"
                        )
                        return response.text, model_name
                    raise RuntimeError(f"{model_name} devolvió una respuesta vacía.")
                except GeminiQuotaLimitError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    if is_last and attempt < len(waits):
                        wait_s = waits[attempt]
                        print(
                            f"[Gemini:{label}] {model_name} error temporal ({type(exc).__name__}); "
                            f"reintentando en {wait_s}s ({attempt + 1}/{len(waits)})..."
                        )
                        time.sleep(wait_s)
                        continue
                    if not is_last:
                        print(
                            f"[Gemini:{label}] {model_name} falló ({type(exc).__name__}); "
                            f"pasando de inmediato a {models_to_try[idx]}..."
                        )
                        break
                    raise
        raise RuntimeError(f"Gemini ({label}) falló en toda la cascada: {last_exc}")

    model_name = models_to_try[0]
    retry_waits = [10, 25, 45]

    for attempt in range(len(retry_waits) + 1):
        print(f"[Gemini:{label}] Ejecutando con {model_name} ...")
        t0 = time.time()
        try:
            check_gemini_quota_before_call(scope=quota_scope, max_tokens_override=daily_token_limit)
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=schema,
                    temperature=temperature,
                ),
            )
            if response.text:
                m = _extract_usage_metrics(response, model_name, label, time.time() - t0)
                day_usage = record_gemini_usage(
                    prompt_tokens=int(m["prompt_tokens"]),
                    output_tokens=int(m["output_tokens"]),
                    total_tokens=int(m["total_tokens"]),
                    model=model_name,
                    scope=quota_scope,
                )
                if metrics_out is not None:
                    metrics_out.append(m)
                print(
                    f"[Métricas:{label}] modelo={m['model']} | "
                    f"entrada={m['prompt_tokens']} (caché={m['cached_tokens']}) | "
                    f"salida={m['output_tokens']} | tiempo={m['elapsed_sec']}s | "
                    f"hoy={day_usage['total_tokens']:,}/{day_usage['max_tokens']:,} tok "
                    f"({day_usage['requests']}/{day_usage['max_requests']} req)"
                )
                return response.text, model_name
            raise RuntimeError(f"{model_name} devolvió una respuesta vacía.")
        except GeminiQuotaLimitError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < len(retry_waits):
                wait_s = retry_waits[attempt]
                print(
                    f"[Gemini:{label}] {model_name} error temporal ({type(exc).__name__}); "
                    f"reintentando en {wait_s}s ({attempt + 1}/{len(retry_waits)})..."
                )
                time.sleep(wait_s)
                continue
            raise

    raise RuntimeError(f"Gemini ({label}) falló con {model_name}: {last_exc}")


def _polish_script_text_only(
    client: genai.Client,
    script: EpisodeScript,
    guide_text: str,
    metrics_out: list[dict[str, object]] | None = None,
    quota_scope: str | None = None,
    daily_token_limit: int | None = None,
) -> EpisodeScript:
    """Paso 2 (Opción A, 1 sola llamada compacta por capítulo): pule es-MX y glosario."""
    if not script.segments:
        return script

    polish_candidates = get_gemini_model_candidates()
    dial_intervals = sorted(
        [(s.start_sec, s.end_sec) for s in script.segments if s.type == "dialogue"],
        key=lambda x: x[0],
    )

    def _estimate_available_gap(seg: Segment) -> float:
        base_dur = max(0.5, seg.end_sec - seg.start_sec)
        if seg.type != "ad" or not dial_intervals:
            return base_dur
        prev_end = 0.0
        next_start = seg.start_sec + max(base_dur, 10.0)
        for d_start, d_end in dial_intervals:
            if d_end <= seg.start_sec:
                prev_end = max(prev_end, d_end)
            elif d_start >= seg.start_sec:
                next_start = d_start
                break
        free_gap = max(base_dur, (next_start - prev_end) - 0.30)
        return min(free_gap, 12.0)

    compact_lines = []
    for idx, seg in enumerate(script.segments):
        if seg.type == "dialogue" and seg.text.strip() == "...":
            continue
        avail_dur = round(_estimate_available_gap(seg), 1)
        wps = 2.7 if seg.type == "ad" else 3.0
        max_words = max(3, int(round(avail_dur * wps)))
        compact_lines.append(
            {
                "i": idx,
                "t": "d" if seg.type == "dialogue" else "ad",
                "dur": avail_dur,
                "max_w": max_words,
                "c": seg.character_name,
                "text": seg.text,
            }
        )
    if not compact_lines:
        return script

    payload = json.dumps(compact_lines, ensure_ascii=False, separators=(",", ":"))
    contents: list[object] = [_POLISH_PROMPT]
    if guide_text:
        contents.append("GUÍA DE LA SERIE:\n" + guide_text)
    contents.append("LÍNEAS A PULIR:\n" + payload)

    try:
        raw_polished, used_model = _generate_with_fallbacks(
            client=client,
            contents=contents,
            candidate_models=polish_candidates,
            schema=PolishedBatch,
            label="Pulido es-MX",
            temperature=0.1,
            metrics_out=metrics_out,
            immediate_cascade=True,
            quota_scope=quota_scope,
            daily_token_limit=daily_token_limit,
        )
        polished = PolishedBatch.model_validate_json(raw_polished)
        by_index = {
            item.i: item.text.strip()
            for item in polished.lines
            if item.text and item.text.strip()
        }
        updated_count = 0
        merged_segments: list[Segment] = []
        for idx, orig in enumerate(script.segments):
            new_text = by_index.get(idx)
            if new_text:
                merged_segments.append(orig.model_copy(update={"text": new_text}))
                updated_count += 1
            else:
                merged_segments.append(orig)
        print(
            f"[Gemini:Pulido es-MX] {updated_count}/{len(compact_lines)} líneas pulidas "
            f"en 1 sola llamada con {used_model}."
        )
        return EpisodeScript(summary=script.summary, segments=merged_segments)
    except Exception as exc:
        print(
            f"[Gemini:Pulido es-MX] Aviso: se omitió el pulido ({type(exc).__name__}); "
            "conservando guion original del paso visual."
        )
        return script


CONTINUITY_FILE = Path(__file__).resolve().parent.parent / "work" / "continuidad_serie.txt"


def _load_recent_continuity(max_entries: int = 3) -> str:
    """Lee un resumen muy breve de los últimos capítulos para mantener continuidad narrativa."""
    if not CONTINUITY_FILE.exists():
        return ""
    lines = [ln.strip() for ln in CONTINUITY_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return ""
    return "\n".join(lines[-max_entries:])


def _save_episode_continuity(episode_name: str, summary: str, max_entries: int = 5) -> None:
    """Guarda un resumen breve del capítulo terminado para dar contexto al siguiente."""
    clean_sum = re.sub(r"\s+", " ", summary.strip())
    if not clean_sum:
        return
    clean_sum = clean_sum[:320]
    CONTINUITY_FILE.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if CONTINUITY_FILE.exists():
        lines = [
            ln.strip()
            for ln in CONTINUITY_FILE.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith(f"[{episode_name}]")
        ]
    lines.append(f"[{episode_name}] {clean_sum}")
    CONTINUITY_FILE.write_text("\n".join(lines[-max_entries:]) + "\n", encoding="utf-8")


def compute_dynamic_chunks(
    total_duration: float,
    chunk_sec: float = 480.0,
    min_chunk_sec: float = 120.0,
    overlap_sec: float = 5.0,
) -> list[tuple[float, float]]:
    """Calcula bloques dinámicos (hasta `chunk_sec`) con solapamiento de 5 s sin colas diminutas."""
    if total_duration <= chunk_sec + min_chunk_sec * 0.75:
        return [(0.0, total_duration)]

    raw_starts: list[float] = []
    pos = 0.0
    while pos < total_duration:
        remaining = total_duration - pos
        if raw_starts and remaining < min_chunk_sec:
            break
        raw_starts.append(pos)
        pos += chunk_sec

    chunks: list[tuple[float, float]] = []
    for i, start in enumerate(raw_starts):
        if i < len(raw_starts) - 1:
            end = min(total_duration, raw_starts[i + 1] + overlap_sec)
        else:
            end = total_duration
        dur = end - start
        if dur >= 1.0:
            chunks.append((round(start, 2), round(dur, 2)))
    return chunks


def deduplicate_overlap_segments(
    segments: list[Segment],
    time_window: float = 1.8,
    text_similarity: float = 0.65,
) -> list[Segment]:
    """Elimina segmentos duplicados generados en las zonas de solapamiento de 5 s entre bloques."""
    ordered = sorted(segments, key=lambda s: (s.start_sec, s.end_sec))
    kept: list[Segment] = []
    removed = 0

    for seg in ordered:
        norm_new = re.sub(r"[^a-záéíóúüñ0-9]+", " ", seg.text.lower()).strip()
        is_dup = False
        for prev in reversed(kept[-8:]):
            if seg.start_sec - prev.start_sec > time_window:
                break
            if prev.type != seg.type:
                continue
            norm_prev = re.sub(r"[^a-záéíóúüñ0-9]+", " ", prev.text.lower()).strip()
            if not norm_new or not norm_prev:
                continue
            ratio = difflib.SequenceMatcher(None, norm_prev, norm_new).ratio()
            if ratio >= text_similarity:
                is_dup = True
                break
        if is_dup:
            removed += 1
        else:
            kept.append(seg)

    if removed:
        print(f"[Gemini] Deduplicados {removed} segmento(s) repetidos en bordes de bloque.")
    return kept


def analyze_video_with_gemini(
    video_path: Path,
    output_json_path: Path,
    model: str | None = None,
    mode: Literal["dub", "ad", "both"] = "both",
    metrics_out: list[dict[str, object]] | None = None,
    continuity_text: str = "",
    chunk_offset_sec: float = 0.0,
    general_video: bool = False,
    subtitle_lines_for_chunk: list[tuple[int, float, str]] | None = None,
    subtitle_speakers_out: dict[int, tuple[str, VoiceProfile]] | None = None,
    *,
    api_key: str | None = None,
    quota_scope: str | None = None,
    daily_token_limit: int | None = None,
) -> EpisodeScript:
    """Sube el video a Gemini Files API, extrae el guion + AD con marcas MM:SS y guarda el JSON."""
    load_dotenv()
    eff_api_key = (api_key or "").strip() or (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not eff_api_key or eff_api_key.startswith("pega_aqui"):
        raise RuntimeError(
            "Falta GEMINI_API_KEY.\n"
            "1. Consigue una API key gratuita en Google AI Studio (https://aistudio.google.com/apikey).\n"
            "2. Copia `.env.example` a `.env` en la raíz del proyecto.\n"
            "3. Pega tu clave en `GEMINI_API_KEY=...` y vuelve a ejecutar."
        )

    chosen_model = model or os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
    client = genai.Client(api_key=eff_api_key)
    max_duration = get_media_duration(video_path)

    print(f"[Gemini] Subiendo {video_path.name} ({max_duration:.1f}s) ...")
    uploaded_file = client.files.upload(file=str(video_path))
    try:
        while uploaded_file.state and uploaded_file.state.name == "PROCESSING":
            print("[Gemini] Procesando video en la nube...")
            time.sleep(3)
            uploaded_file = client.files.get(name=uploaded_file.name)

        if uploaded_file.state and uploaded_file.state.name == "FAILED":
            raise RuntimeError(f"Gemini no pudo procesar el archivo {video_path.name}.")

        if general_video:
            if mode == "dub":
                prompt = _GENERAL_DUB_PROMPT
            elif mode == "ad":
                prompt = _GENERAL_AD_PROMPT
            else:
                prompt = _GENERAL_BOTH_PROMPT
            contents: list[object] = [prompt]
            print("[Contexto] Modo VIDEO GENERAL activo (ignorando guía y fotos de anime).")
        else:
            prompt = _PROMPTS_BY_MODE.get(mode, _ANALYSIS_PROMPT)
            # Prefijo fijo primero (prompt + guía + fotos) y el video variable al final
            # para favorecer la reutilización de caché implícita en Gemini entre bloques.
            contents = [prompt]

            guide_text = load_series_guide()
            voice_cfg = load_voice_config()
            known_names = [
                str(p.get("name")).strip()
                for p in voice_cfg.get("personajes", [])
                if isinstance(p, dict) and str(p.get("name") or "").strip()
            ]
            collage = load_character_collage()
            char_images: list[tuple[str, bytes, str]] = []
            if collage is None:
                char_images = load_character_images()

            context_notes: list[str] = []
            if known_names:
                context_notes.append(
                    "NOMBRES OFICIALES DE PROTAGONISTAS (usa exactamente estos nombres en `character_name` y en la audiodescripción cuando aparezcan): "
                    + ", ".join(known_names)
                )
            if guide_text:
                context_notes.append("GUÍA DE CONTEXTO DE LA SERIE:\n" + guide_text)
            if continuity_text:
                context_notes.append("CONTINUIDAD DE CAPÍTULOS ANTERIORES (solo referencia):\n" + continuity_text)
            if context_notes:
                contents.append("\n\n".join(context_notes))

            if collage is not None:
                collage_bytes, collage_mime, collage_names = collage
                contents.append(
                    "Hoja de referencia visual (collage) de personajes con el nombre escrito debajo de cada rostro: "
                    + ", ".join(collage_names)
                )
                contents.append(types.Part.from_bytes(data=collage_bytes, mime_type=collage_mime))
                print(
                    f"[Contexto] Guía: {len(guide_text)} caracteres | "
                    f"Collage de personajes ({len(collage_names)} en 1 imagen, {len(collage_bytes) / 1024:.1f} KB): "
                    f"{', '.join(collage_names)}"
                )
            else:
                for char_name, img_bytes, mime in char_images:
                    contents.append(f"Imagen de referencia del personaje '{char_name}':")
                    contents.append(types.Part.from_bytes(data=img_bytes, mime_type=mime))
                if guide_text or char_images:
                    img_names = ", ".join(name for name, _, _ in char_images) or "ninguna"
                    print(
                        f"[Contexto] Guía: {len(guide_text)} caracteres | "
                        f"Fotos de personajes ({len(char_images)}): {img_names}"
                    )

        contents.append(uploaded_file)
        if subtitle_lines_for_chunk:
            lines_txt = "\n".join(
                f"{idx} [{int(rel_s // 60):02d}:{int(rel_s % 60):02d}]: {txt[:140]}"
                for idx, rel_s, txt in subtitle_lines_for_chunk
            )
            contents.append(
                "ETIQUETADO DE HABLANTES PARA SUBTÍTULOS DE YOUTUBE (ESCUCHA EL AUDIO REAL):\n"
                "Para cada línea numerada abajo, escucha el timbre real de la voz en el audio del video "
                "y devuelve en `subtitle_speakers` su `idx`, `character_name` y `voice_profile` "
                "(`male_adult`/`male_young` para voz masculina, `female_adult`/`female_young` para voz femenina):\n"
                f"{lines_txt}\n"
            )

        if not general_video and chunk_offset_sec >= 900.0:
            contents.append(
                f"Nota de posición: este bloque inicia en el minuto {int(chunk_offset_sec // 60)} "
                "(tramo final del episodio). Si aparecen créditos con canción, es el ENDING (tema de cierre): "
                "emite solo 1 AD breve y NUNCA lo llames 'opening' ni 'apertura'."
            )

        raw_text, _ = _generate_with_fallbacks(
            client=client,
            contents=contents,
            candidate_models=[chosen_model],
            schema=GeminiChunkScript,
            label=f"Visual {mode.upper()}",
            temperature=0.15,
            metrics_out=metrics_out,
            quota_scope=quota_scope,
            daily_token_limit=daily_token_limit,
        )

        raw_script = GeminiChunkScript.model_validate_json(raw_text)
        if subtitle_speakers_out is not None and raw_script.subtitle_speakers:
            for tag in raw_script.subtitle_speakers:
                vp = tag.voice_profile if tag.voice_profile != "narrator_ad" else "male_adult"
                subtitle_speakers_out[tag.idx] = (tag.character_name.strip() or "Voz", vp)
        script = _convert_gemini_script(raw_script, max_duration=max_duration, mode=mode)

        n_dial = sum(1 for s in script.segments if s.type == "dialogue")
        n_ad = sum(1 for s in script.segments if s.type == "ad")

        output_json_path.parent.mkdir(parents=True, exist_ok=True)
        output_json_path.write_text(
            json.dumps(script.model_dump(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(
            f"[Gemini] Bloque guardado en {output_json_path} "
            f"({n_dial} diálogos, {n_ad} AD)."
        )
        return script
    finally:
        try:
            client.files.delete(name=uploaded_file.name)
            print("[Gemini] Archivo temporal eliminado de la nube.")
        except Exception:
            pass


def _analyze_chunk_with_autosplit(
    video_path: Path,
    work_dir: Path,
    chunk_tag: str,
    offset: float,
    dur: float,
    model: str | None,
    mode: Literal["dub", "ad", "both"],
    metrics_out: list[dict[str, object]],
    continuity_text: str,
    min_split_sec: float = 240.0,
    general_video: bool = False,
    analysis_fps: float = 1.0,
    subtitle_segments: list[Segment] | None = None,
    subtitle_speakers_out: dict[int, tuple[str, VoiceProfile]] | None = None,
    api_key: str | None = None,
    quota_scope: str | None = None,
    daily_token_limit: int | None = None,
) -> tuple[list[Segment], list[str]]:
    """Analiza un bloque y, si falla por tamaño/truncamiento, lo subdivide automáticamente en 2 mitades."""
    chunk_script_path = work_dir / f"chunk_{mode}_v5_{chunk_tag}_script.json"
    if chunk_script_path.exists():
        print(
            f"[Gemini] Bloque {chunk_tag} ya guardado ({offset:.0f}s–{offset + dur:.0f}s). Reanudando..."
        )
        cs = load_script(chunk_script_path)
        shifted = [
            seg.model_copy(
                update={
                    "start_sec": round(seg.start_sec + offset, 2),
                    "end_sec": round(seg.end_sec + offset, 2),
                }
            )
            for seg in cs.segments
        ]
        return shifted, ([cs.summary.strip()] if cs.summary.strip() else [])

    chunk_clip_path = work_dir / f"chunk_{mode}_v5_{chunk_tag}_480p.mp4"
    print(
        f"[Gemini] Preparando bloque {chunk_tag} "
        f"({offset:.0f}s–{offset + dur:.0f}s) en 480p/{analysis_fps:g}fps..."
    )
    effective_clip_path = make_analysis_clip(
        video_path,
        chunk_clip_path,
        start_sec=offset,
        duration_sec=dur,
        fps=analysis_fps,
    )
    chunk_sub_lines: list[tuple[int, float, str]] | None = None
    if subtitle_segments:
        chunk_sub_lines = [
            (i, max(0.0, s.start_sec - offset), s.text)
            for i, s in enumerate(subtitle_segments)
            if s.start_sec >= offset - 0.5 and s.start_sec <= offset + dur + 0.5
        ] or None

    t_start = time.time()
    try:
        cs = analyze_video_with_gemini(
            effective_clip_path,
            chunk_script_path,
            model=model,
            mode=mode,
            metrics_out=metrics_out,
            continuity_text=continuity_text,
            chunk_offset_sec=offset,
            general_video=general_video,
            subtitle_lines_for_chunk=chunk_sub_lines,
            subtitle_speakers_out=subtitle_speakers_out,
            api_key=api_key,
            quota_scope=quota_scope,
            daily_token_limit=daily_token_limit,
        )
        # Pausa breve en bloques de 4 min; mayor pausa solo si un bloque supera 6 min
        elapsed = time.time() - t_start
        if dur >= 360.0 and elapsed < 32.0:
            wait_tpm = max(5, int(35 - elapsed))
            print(f"[Gemini] Pausa de {wait_tpm} s para respetar el límite de 250K tokens/min...")
            time.sleep(wait_tpm)
        else:
            time.sleep(3)

        shifted = [
            seg.model_copy(
                update={
                    "start_sec": round(seg.start_sec + offset, 2),
                    "end_sec": round(seg.end_sec + offset, 2),
                }
            )
            for seg in cs.segments
        ]
        return shifted, ([cs.summary.strip()] if cs.summary.strip() else [])
    except Exception as exc:
        if dur > min_split_sec + 30.0:
            half = round(dur / 2.0, 2)
            print(
                f"[Gemini] Bloque {chunk_tag} ({dur / 60:.1f} min) falló ({type(exc).__name__}). "
                f"Subdividiendo automáticamente en 2 sub-bloques de ~{half / 60:.1f} min..."
            )
            segs_a, sums_a = _analyze_chunk_with_autosplit(
                video_path, work_dir, f"{chunk_tag}a", offset, half + 5.0,
                model, mode, metrics_out, continuity_text, min_split_sec=min_split_sec,
                general_video=general_video, analysis_fps=analysis_fps,
                subtitle_segments=subtitle_segments, subtitle_speakers_out=subtitle_speakers_out,
                api_key=api_key, quota_scope=quota_scope, daily_token_limit=daily_token_limit,
            )
            segs_b, sums_b = _analyze_chunk_with_autosplit(
                video_path, work_dir, f"{chunk_tag}b", offset + half, dur - half,
                model, mode, metrics_out, continuity_text, min_split_sec=min_split_sec,
                general_video=general_video, analysis_fps=analysis_fps,
                subtitle_segments=subtitle_segments, subtitle_speakers_out=subtitle_speakers_out,
                api_key=api_key, quota_scope=quota_scope, daily_token_limit=daily_token_limit,
            )
            return segs_a + segs_b, sums_a + sums_b
        raise


class JobCancelledError(RuntimeError):
    """Indica cancelación explícita del usuario durante el procesamiento por bloques."""


def analyze_video_chunked(
    video_path: Path,
    work_dir: Path,
    output_json_path: Path,
    chunk_sec: float = 240.0,
    model: str | None = None,
    mode: Literal["dub", "ad", "both"] = "both",
    general_video: bool = False,
    analysis_fps: float = 1.0,
    subtitle_segments: list[Segment] | None = None,
    subtitle_speakers_out: dict[int, tuple[str, VoiceProfile]] | None = None,
    *,
    checkpoint_manager: Any | None = None,
    durable_job: Any | None = None,
    state_repository: Any | None = None,
    lease_id: str | None = None,
    fencing_token: int = 0,
    lease_heartbeat: Any | None = None,
    clock: Any | None = None,
    extended_ad: bool = False,
    duration_override: float | None = None,
    chunk_executor: Any | None = None,
    polish_executor: Any | None = None,
    worker_id: str = "worker-main",
    events_sink: list[dict[str, Any]] | None = None,
    cancel_check: Any | None = None,
    on_progress: Any | None = None,
    api_key: str | None = None,
    quota_scope: str | None = None,
    daily_token_limit: int | None = None,
) -> EpisodeScript:
    """Analiza un video en bloques dinámicos de 4 min (+ 5 s solapamiento), óptimo para gemini-3.5-flash-lite.

    Cuando se proporcionan `checkpoint_manager` y `durable_job`, envuelve el procesamiento real
    con checkpoints verificados por bloque (Fase 3.4A) sin alterar prompts, segmentación ni AD.
    """
    work_dir.mkdir(parents=True, exist_ok=True)

    params_fp = ""
    valid_checkpoints: dict[int, Any] = {}
    eff_repo = state_repository or (getattr(checkpoint_manager, "state_repository", None) if checkpoint_manager is not None else None)
    eff_ft = max(0, int(fencing_token or 0))
    now_fn = clock

    def _cur_now() -> float | None:
        return float(now_fn()) if now_fn is not None else None

    if checkpoint_manager is not None and durable_job is not None:
        from src.durable_storage import emit_pipeline_event

        params_fp = checkpoint_manager.build_params_fingerprint(
            mode=mode,
            extended_ad=extended_ad,
            analysis_fps=analysis_fps,
            general_video=general_video,
        )
        # Reutilización temprana de guion pulido durable: evita leer proxy, repetir bloques o pulir (0 llamadas Gemini)
        durable_polished_early = checkpoint_manager.load_valid_script_artifact(
            durable_job.job_id,
            "polished",
            durable_job.proxy_sha256,
            params_fp,
            events_sink=events_sink,
        )
        if durable_polished_early is not None:
            if cancel_check is not None and cancel_check():
                raise JobCancelledError("Trabajo cancelado por el usuario.")
            reused_script = EpisodeScript.model_validate(durable_polished_early)
            emit_pipeline_event(
                "POLISHED_SCRIPT_REUSED",
                job_id=durable_job.job_id,
                events_sink=events_sink,
                segments=len(reused_script.segments),
            )
            if not general_video and reused_script.summary.strip():
                _save_episode_continuity(video_path.stem, reused_script.summary)
            output_json_path.parent.mkdir(parents=True, exist_ok=True)
            output_json_path.write_text(
                json.dumps(reused_script.model_dump(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            if on_progress is not None:
                on_progress(88, "Reutilizando guion pulido ya guardado...", reused_script.summary.strip())
            print(
                f"[Gemini:Pulido es-MX] Reutilizando artefacto durable sin llamadas a Gemini "
                f"({len(reused_script.segments)} segmentos)."
            )
            return reused_script

    total_duration = float(duration_override) if (duration_override is not None and duration_override > 0) else get_media_duration(video_path)
    offsets = compute_dynamic_chunks(total_duration, chunk_sec=chunk_sec, min_chunk_sec=120.0, overlap_sec=5.0)
    continuity_text = "" if general_video else _load_recent_continuity(max_entries=3)

    print(
        f"[Gemini] Procesando {video_path.name} ({total_duration / 60:.1f} min) "
        f"en {len(offsets)} bloque(s) dinámico(s) de hasta {chunk_sec / 60:.1f} min..."
    )

    combined_segments: list[Segment] = []
    summaries: list[str] = []
    gemini_metrics: list[dict[str, object]] = []
    character_gender_profile: dict[str, VoiceProfile] = {}

    if checkpoint_manager is not None and durable_job is not None:
        from src.checkpoint_manager import BlockSpec
        from src.durable_storage import DurableJobState, emit_pipeline_event

        planned_meta = [
            {"block_index": idx - 1, "start_sec": round(off, 2), "end_sec": round(off + d, 2)}
            for idx, (off, d) in enumerate(offsets, start=1)
        ]
        if eff_repo is not None and eff_ft > 0:
            durable_job = eff_repo.update_job_state(
                durable_job.job_id,
                DurableJobState.ANALYZING,
                fencing_token=eff_ft,
                worker_id=worker_id,
                lease_id=lease_id,
                now_ts=_cur_now(),
                total_blocks=len(offsets),
                planned_blocks=planned_meta,
                progress_message="Analizando bloques con checkpoints durables...",
                events_sink=events_sink,
            )
        else:
            durable_job = checkpoint_manager.job_store.transition_state(
                durable_job.job_id,
                DurableJobState.ANALYZING,
                total_blocks=len(offsets),
                planned_blocks=planned_meta,
                progress_message="Analizando bloques con checkpoints durables...",
                events_sink=events_sink,
            )
        valid_checkpoints = checkpoint_manager.load_valid_completed_blocks(
            durable_job.job_id,
            durable_job.proxy_sha256,
            expected_params_fingerprint=params_fp,
            events_sink=events_sink,
        )

    exec_fn = chunk_executor or _analyze_chunk_with_autosplit
    resolved_model_name = resolve_gemini_model(model)

    for idx, (offset, dur) in enumerate(offsets, start=1):
        b_idx = idx - 1
        if cancel_check is not None and cancel_check():
            raise JobCancelledError("Trabajo cancelado por el usuario.")

        chunk_segs: list[Segment]
        chunk_sums: list[str]

        if checkpoint_manager is not None and durable_job is not None and b_idx in valid_checkpoints:
            from src.durable_storage import emit_pipeline_event

            cp = valid_checkpoints[b_idx]
            emit_pipeline_event(
                "CHECKPOINT_REUSED",
                job_id=durable_job.job_id,
                block_id=cp.block_id,
                events_sink=events_sink,
                block_index=b_idx,
            )
            chunk_segs = [Segment.model_validate(s) for s in (cp.result_json.get("segments") or [])]
            raw_sum = str(cp.result_json.get("summary") or "").strip()
            chunk_sums = [raw_sum] if raw_sum else []
            if on_progress is not None:
                pct_done = int(20 + (idx / max(1, len(offsets))) * 65)
                on_progress(pct_done, f"Reutilizando bloque {idx} de {len(offsets)} ya guardado...", raw_sum)
        else:
            block_id = None
            spec = None
            if checkpoint_manager is not None and durable_job is not None:
                from src.checkpoint_manager import BlockSpec, LeaseLostError
                from src.durable_storage import emit_pipeline_event

                if lease_heartbeat is not None:
                    lease_heartbeat.ensure_valid(now_ts=_cur_now())
                    if not lease_heartbeat.beat(now_ts=_cur_now()):
                        lease_heartbeat.ensure_valid(now_ts=_cur_now())
                else:
                    if not checkpoint_manager.is_job_lease_owner(
                        durable_job.job_id,
                        worker_id,
                        lease_id=lease_id,
                        fencing_token=(eff_ft if eff_ft > 0 else None),
                        now_ts=_cur_now(),
                    ):
                        raise LeaseLostError(
                            f"Worker '{worker_id}' perdió el job lease de '{durable_job.job_id}' antes de iniciar bloque {b_idx}."
                        )
                    checkpoint_manager.renew_job_lease(
                        durable_job.job_id,
                        worker_id,
                        lease_id=lease_id,
                        fencing_token=(eff_ft if eff_ft > 0 else None),
                        now_ts=_cur_now(),
                    )

                spec = BlockSpec(block_index=b_idx, start_sec=round(offset, 2), end_sec=round(offset + dur, 2))
                block_id = checkpoint_manager.build_block_id(
                    durable_job.job_id,
                    durable_job.proxy_sha256,
                    spec.block_index,
                    spec.start_sec,
                    spec.end_sec,
                )
                if not checkpoint_manager.acquire_block_lease(block_id, worker_id):
                    raise RuntimeError(f"Bloque {b_idx} ya está siendo procesado por otro worker.")
                emit_pipeline_event("BLOCK_STARTED", job_id=durable_job.job_id, block_id=block_id, events_sink=events_sink, block_index=b_idx)

            try:
                if cancel_check is not None and cancel_check():
                    raise JobCancelledError("Trabajo cancelado por el usuario.")

                if on_progress is not None:
                    pct_cur = int(20 + ((idx - 1) / max(1, len(offsets))) * 65)
                    on_progress(pct_cur, f"Analizando bloque {idx} de {len(offsets)} con Gemini...", "")

                chunk_kwargs: dict[str, Any] = {
                    "video_path": video_path,
                    "work_dir": work_dir,
                    "chunk_tag": f"{idx:02d}",
                    "offset": offset,
                    "dur": dur,
                    "model": model,
                    "mode": mode,
                    "metrics_out": gemini_metrics,
                    "continuity_text": continuity_text,
                    "general_video": general_video,
                    "analysis_fps": analysis_fps,
                    "subtitle_segments": subtitle_segments,
                    "subtitle_speakers_out": subtitle_speakers_out,
                }
                if api_key is not None or quota_scope is not None or daily_token_limit is not None:
                    chunk_kwargs["api_key"] = api_key
                    chunk_kwargs["quota_scope"] = quota_scope
                    chunk_kwargs["daily_token_limit"] = daily_token_limit
                chunk_segs, chunk_sums = exec_fn(**chunk_kwargs)
                if cancel_check is not None and cancel_check():
                    raise JobCancelledError("Trabajo cancelado por el usuario.")

                if checkpoint_manager is not None and durable_job is not None and spec is not None:
                    if lease_heartbeat is not None:
                        lease_heartbeat.ensure_valid(now_ts=_cur_now())
                    payload = {
                        "segments": [s.model_dump() for s in chunk_segs],
                        "summary": " ".join(s.strip() for s in chunk_sums if s.strip()),
                    }
                    checkpoint_manager.commit_block_result(
                        job=durable_job,
                        spec=spec,
                        model_used=resolved_model_name,
                        result_json=payload,
                        params_fingerprint=params_fp,
                        worker_id=worker_id,
                        require_job_lease=True,
                        lease_id=lease_id,
                        fencing_token=eff_ft,
                        now_ts=_cur_now(),
                        events_sink=events_sink,
                    )
                    durable_job = (
                        eff_repo.get_job(durable_job.job_id)
                        if eff_repo is not None
                        else checkpoint_manager.job_store.get_job(durable_job.job_id)
                    ) or durable_job
                    if on_progress is not None:
                        pct_done = int(20 + (idx / max(1, len(offsets))) * 65)
                        on_progress(
                            pct_done,
                            f"Bloque {idx} de {len(offsets)} verificado y guardado.",
                            payload["summary"],
                        )
            except JobCancelledError:
                raise
            except Exception as exc:
                from src.lease_coordinator import LeaseError

                if isinstance(exc, LeaseError):
                    raise
                if checkpoint_manager is not None and durable_job is not None and spec is not None:
                    from src.durable_storage import emit_pipeline_event

                    try:
                        checkpoint_manager.record_block_failure(
                            job=durable_job,
                            spec=spec,
                            model_used=resolved_model_name,
                            error_message=str(exc),
                            params_fingerprint=params_fp,
                            fencing_token=(eff_ft if eff_ft > 0 else None),
                            worker_id=worker_id,
                            lease_id=lease_id,
                            now_ts=_cur_now(),
                        )
                    except LeaseError:
                        pass
                    emit_pipeline_event(
                        "BLOCK_FAILED",
                        job_id=durable_job.job_id,
                        block_id=block_id,
                        events_sink=events_sink,
                        block_index=b_idx,
                        error=str(exc),
                    )
                raise
            finally:
                if checkpoint_manager is not None and block_id is not None:
                    checkpoint_manager.release_block_lease(block_id, worker_id)
        for s_txt in chunk_sums:
            clean_s = s_txt.strip()
            if clean_s:
                summaries.append(clean_s)
                print(f"[SUMMARY_CHUNK] {clean_s}", flush=True)

        for seg in chunk_segs:
            shifted_start = max(0.0, min(total_duration, seg.start_sec))
            shifted_end = max(shifted_start + 0.1, min(total_duration, seg.end_sec))
            if shifted_start >= total_duration - 0.15:
                continue

            voice_profile: VoiceProfile = seg.voice_profile
            if seg.type == "dialogue":
                norm_name = seg.character_name.strip().lower()
                if norm_name and norm_name not in {"narrador", "desconocido", "grupo", "todos"}:
                    if norm_name in character_gender_profile:
                        voice_profile = character_gender_profile[norm_name]
                    else:
                        character_gender_profile[norm_name] = voice_profile

            combined_segments.append(
                seg.model_copy(
                    update={
                        "start_sec": round(shifted_start, 2),
                        "end_sec": round(shifted_end, 2),
                        "voice_profile": voice_profile,
                    }
                )
            )

    combined_segments = deduplicate_overlap_segments(combined_segments)
    full_script = EpisodeScript(
        summary=" ".join(summaries) if summaries else "Guion completo generado por bloques.",
        segments=combined_segments,
    )

    # Persistir guion consolidado en almacenamiento durable antes de ejecutar pulido es-MX
    if checkpoint_manager is not None and durable_job is not None and full_script.segments:
        checkpoint_manager.save_script_artifact(
            job=durable_job,
            stage="consolidated",
            script_dict=full_script.model_dump(),
            params_fingerprint=params_fp,
            worker_id=worker_id,
            require_job_lease=True,
            lease_id=lease_id,
            fencing_token=eff_ft,
            now_ts=_cur_now(),
            events_sink=events_sink,
        )

    # Pulido único en español es-MX al final del capítulo (ahorra ~85% de llamadas y tokens)
    polished_cache = work_dir / f"polished_{mode}_v5_script.json"
    durable_polished_dict = None
    if checkpoint_manager is not None and durable_job is not None:
        durable_polished_dict = checkpoint_manager.load_valid_script_artifact(
            durable_job.job_id,
            "polished",
            durable_job.proxy_sha256,
            params_fp,
            events_sink=events_sink,
        )
    if durable_polished_dict is not None:
        from src.durable_storage import emit_pipeline_event

        full_script = EpisodeScript.model_validate(durable_polished_dict)
        emit_pipeline_event(
            "POLISHED_SCRIPT_REUSED",
            job_id=durable_job.job_id,
            events_sink=events_sink,
            segments=len(full_script.segments),
        )
    elif polished_cache.exists():
        print(f"[Gemini:Pulido es-MX] Reutilizando guion ya pulido: {polished_cache.name}")
        full_script = load_script(polished_cache)
        if checkpoint_manager is not None and durable_job is not None and full_script.segments:
            checkpoint_manager.save_script_artifact(
                job=durable_job,
                stage="polished",
                script_dict=full_script.model_dump(),
                params_fingerprint=params_fp,
                worker_id=worker_id,
                require_job_lease=True,
                lease_id=lease_id,
                fencing_token=eff_ft,
                now_ts=_cur_now(),
                events_sink=events_sink,
            )
    elif full_script.segments and (polish_executor is not None or chunk_executor is None):
        guide_for_polish = "" if general_video else load_series_guide()
        if polish_executor is not None:
            full_script = polish_executor(
                script=full_script,
                guide_text=guide_for_polish,
                metrics_out=gemini_metrics,
                quota_scope=quota_scope,
                daily_token_limit=daily_token_limit,
            )
            polished_cache.write_text(
                json.dumps(full_script.model_dump(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            if checkpoint_manager is not None and durable_job is not None:
                checkpoint_manager.save_script_artifact(
                    job=durable_job,
                    stage="polished",
                    script_dict=full_script.model_dump(),
                    params_fingerprint=params_fp,
                    worker_id=worker_id,
                    require_job_lease=True,
                    lease_id=lease_id,
                    fencing_token=eff_ft,
                    now_ts=_cur_now(),
                    events_sink=events_sink,
                )
        else:
            load_dotenv()
            eff_polish_key = (api_key or "").strip() or (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
            if eff_polish_key and not eff_polish_key.startswith("pega_aqui"):
                client = genai.Client(api_key=eff_polish_key)
                full_script = _polish_script_text_only(
                    client,
                    full_script,
                    guide_for_polish,
                    metrics_out=gemini_metrics,
                    quota_scope=quota_scope,
                    daily_token_limit=daily_token_limit,
                )
                polished_cache.write_text(
                    json.dumps(full_script.model_dump(), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                if checkpoint_manager is not None and durable_job is not None:
                    checkpoint_manager.save_script_artifact(
                        job=durable_job,
                        stage="polished",
                        script_dict=full_script.model_dump(),
                        params_fingerprint=params_fp,
                        worker_id=worker_id,
                        require_job_lease=True,
                        lease_id=lease_id,
                        fencing_token=eff_ft,
                        now_ts=_cur_now(),
                        events_sink=events_sink,
                    )

    if not general_video and full_script.summary.strip():
        _save_episode_continuity(video_path.stem, full_script.summary)

    if gemini_metrics:
        total_in = sum(int(m["prompt_tokens"]) for m in gemini_metrics)
        total_out = sum(int(m["output_tokens"]) for m in gemini_metrics)
        total_cached = sum(int(m["cached_tokens"]) for m in gemini_metrics)
        metrics_file = work_dir / f"metrics_gemini_{mode}.json"
        metrics_payload = {
            "calls": len(gemini_metrics),
            "total_prompt_tokens": total_in,
            "total_output_tokens": total_out,
            "total_cached_tokens": total_cached,
            "requests": gemini_metrics,
        }
        metrics_file.write_text(
            json.dumps(metrics_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(
            f"[Métricas Gemini] {len(gemini_metrics)} llamadas | "
            f"entrada={total_in:,} (caché={total_cached:,}) | salida={total_out:,} | "
            f"guardado en {metrics_file.name}"
        )

    output_json_path.parent.mkdir(parents=True, exist_ok=True)
    output_json_path.write_text(
        json.dumps(full_script.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    n_dial = sum(1 for s in full_script.segments if s.type == "dialogue")
    n_ad = sum(1 for s in full_script.segments if s.type == "ad")
    print(
        f"[Gemini] Guion completo guardado en {output_json_path} "
        f"({n_dial} diálogos, {n_ad} AD)."
    )
    return full_script


def load_script(script_path: Path) -> EpisodeScript:
    """Carga y valida un guion existente desde un archivo JSON."""
    data = script_path.read_text(encoding="utf-8")
    script = EpisodeScript.model_validate_json(data)
    script.segments.sort(key=lambda s: (s.start_sec, s.end_sec))
    return script


def save_demo_script(output_json_path: Path, total_duration: float) -> EpisodeScript:
    """Genera un guion de demostración corto para validar TTS, ducking y MKV multipista."""
    end_clip = max(12.0, total_duration)
    segments = [
        Segment(
            type="ad",
            start_sec=0.5,
            end_sec=4.0,
            speaker_id="AD",
            character_name="Narrador AD",
            voice_profile="narrator_ad",
            text="Comienza la prueba de audiodescripción en español de México.",
        ),
        Segment(
            type="dialogue",
            start_sec=4.5,
            end_sec=8.0,
            speaker_id="CHAR_01",
            character_name="Protagonista",
            voice_profile="female_young",
            text="Hola, esta es la voz femenina en español neutro.",
        ),
        Segment(
            type="dialogue",
            start_sec=8.5,
            end_sec=min(12.0, end_clip - 1.0),
            speaker_id="CHAR_02",
            character_name="Compañero",
            voice_profile="male_young",
            text="Y yo soy la voz masculina, sincronizada con la música.",
        ),
    ]
    if end_clip >= 16.0:
        segments.append(
            Segment(
                type="ad",
                start_sec=12.8,
                end_sec=min(16.5, end_clip - 0.5),
                speaker_id="AD",
                character_name="Narrador AD",
                voice_profile="narrator_ad",
                text="La narración usa un tono distinto al diálogo.",
            )
        )

    script = EpisodeScript(
        summary="Guion de demostración local para verificar TTS es-MX, mezcla con ducking y MKV multipista.",
        segments=segments,
    )
    output_json_path.parent.mkdir(parents=True, exist_ok=True)
    output_json_path.write_text(
        json.dumps(script.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return script
