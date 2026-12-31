"""CLI principal: Doblaje (etapa 1), Audiodescripción (etapa 2) o ambos en MKV multipista."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from src.analyzer import analyze_video_chunked, load_script, save_demo_script
from src.local_audio import detect_speech_intervals_vad, transcribe_local_whisper
from src.media import cut_clip, download_from_url, get_media_duration
from src.mixer import (
    build_voice_track,
    mix_with_ducking,
    mux_accessible_video,
    mux_ad_video,
    mux_dub_only_video,
    write_spanish_srt,
)
from src.overlay_exporter import export_overlay_package, extract_youtube_video_id
from src.tts import get_active_tts_provider, synthesize_segments
from src.youtube_adapter import analyze_youtube_direct_url
from src.yt_subtitles import build_script_from_youtube_subtitles, fetch_youtube_subtitles


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Pipeline modular para doblar anime y añadir audiodescripción (AD) en MKV multipista."
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Ruta local del archivo .mp4/.mkv o enlace http(s):// para descargar con yt-dlp.",
    )
    parser.add_argument(
        "--mode",
        choices=["dub", "ad", "both"],
        default="both",
        help="Modo: 'dub' solo doblaje, 'ad' solo audiodescripción, 'both' ambos juntos (por defecto).",
    )
    parser.add_argument(
        "--start",
        type=float,
        default=0.0,
        help="Segundo de inicio si deseas recortar un fragmento (por defecto: 0).",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Duración en segundos si deseas procesar solo un fragmento (ej. 120 para 2 min).",
    )
    parser.add_argument(
        "--script",
        type=Path,
        default=None,
        help="Ruta a un guion JSON existente (omite la llamada a Gemini).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("output"),
        help="Carpeta donde se guardarán los archivos de trabajo y el guion (por defecto: output).",
    )
    parser.add_argument(
        "--output-file",
        type=Path,
        default=None,
        help="Ruta explícita del archivo .mkv final (opcional).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Modelo de Gemini a usar (opcional; por defecto usa GEMINI_MODEL o gemini-3.5-flash-lite).",
    )
    parser.add_argument(
        "--chunk-minutes",
        type=float,
        default=4.0,
        help="Tamaño máximo de cada bloque dinámico en minutos (por defecto: 4, óptimo para Flash 3.5 Lite).",
    )
    parser.add_argument(
        "--demo-script",
        action="store_true",
        help="Usa un guion de prueba local sin llamar a Gemini (útil para validar TTS y mezcla).",
    )
    parser.add_argument(
        "--whisper",
        action="store_true",
        help="Ejecuta Whisper local (faster-whisper INT8) para generar referencia de tiempos en videos sin subtítulos.",
    )
    parser.add_argument(
        "--whisper-model",
        default="small",
        help="Tamaño del modelo local de Whisper si se usa --whisper (por defecto: small).",
    )
    parser.add_argument(
        "--tts-provider",
        choices=["auto", "azure", "google", "edge", "device"],
        default="auto",
        help="Motor de síntesis de voz: 'device' (solo guion para TTS ilimitado de Android/TalkBack), 'auto', 'azure', 'google' o 'edge'.",
    )
    parser.add_argument(
        "--general",
        action="store_true",
        help="Modo video general/entrevista/documental en cualquier idioma (ignora guía y fotos de anime).",
    )
    parser.add_argument(
        "--export-overlay",
        action="store_true",
        help="Exporta solo paquete ligero (.opus + manifest.json) para la app Android sin redistribuir el video.",
    )
    parser.add_argument(
        "--source-url",
        default=None,
        help="URL original (ej. YouTube) para registrar en manifest.json cuando se analiza un clip local.",
    )
    parser.add_argument(
        "--video-id-override",
        default=None,
        help="Identificador único explícito para manifest.json (evita colisiones en videos locales).",
    )
    parser.add_argument(
        "--use-legacy-ytdlp",
        action="store_true",
        help="Fuerza la ruta clásica con yt-dlp en lugar del adaptador directo de Gemini para YouTube.",
    )
    parser.add_argument(
        "--extended-ad",
        action="store_true",
        help="Solicita audiodescripción extendida (prioriza conservar descripciones visuales aunque requieran pausa).",
    )
    return parser.parse_args()


def _cleanup_heavy_temp_files(work_dir: Path) -> None:
    """Elimina archivos temporales pesados (.mp4 480p, .wav, .mp3 por capítulo) conservando guiones .json."""
    freed_bytes = 0
    removed = 0
    patterns = ("*.wav", "*_480p.mp4", "*_clip.mp4", "*.mp3", "*.srt")
    for pattern in patterns:
        for f in work_dir.rglob(pattern):
            if not f.is_file():
                continue
            try:
                size = f.stat().st_size
                f.unlink()
                freed_bytes += size
                removed += 1
            except OSError:
                pass
    if removed:
        print(
            f"[Limpieza] {removed} temporales pesados eliminados "
            f"({freed_bytes / (1024 * 1024):.1f} MB liberados); guion JSON y caché global conservados."
        )


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    t_total_start = time.time()
    args = parse_args()
    mode: str = args.mode
    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir = output_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Ruta directa para URLs públicas de YouTube vía Gemini Developer API (sin yt-dlp, bgutil, QuickJS ni FFmpeg)
    raw_input: str = args.input.strip()
    yt_video_id = extract_youtube_video_id(raw_input) if raw_input.startswith(("http://", "https://")) else None
    if (
        yt_video_id is not None
        and args.export_overlay
        and args.script is None
        and not args.demo_script
        and not args.use_legacy_ytdlp
    ):
        print(f"[1/5] URL de YouTube detectada ({yt_video_id}); usando YouTubeAdapter directo a Gemini (sin yt-dlp)...")
        script, yt_info, model_used = analyze_youtube_direct_url(
            raw_input,
            mode=mode,  # type: ignore[arg-type]
            model=args.model,
            chunk_sec=360,
            fps=0.5,
            general_video=args.general,
            extended_ad=args.extended_ad,
            work_dir=work_dir,
        )
        suffix_by_mode = {"dub": "dub_script.json", "ad": "ad_script.json", "both": "script.json"}
        script_json_path = output_dir / f"{yt_info.video_id}_{suffix_by_mode[mode]}"
        script_json_path.write_text(script.model_dump_json(indent=2), encoding="utf-8")

        overlay_dir = (
            args.output_file.resolve()
            if args.output_file
            else (output_dir / f"{yt_info.video_id}_overlay")
        )

        if args.tts_provider == "device":
            from src.analyzer import EpisodeScript, Segment
            from src.tts import _clean_spanish_text, _resolve_overlaps

            print("[4/5] Modo TTS del dispositivo (ruta directa sin video local): limpiando y alineando segmentos...")
            virtual_clips: list[dict] = []
            forbidden_dialogues: list[tuple[float, float]] = []
            for seg in script.segments:
                if mode == "ad" and seg.type == "dialogue":
                    forbidden_dialogues.append((max(0.0, seg.start_sec), max(seg.start_sec + 0.2, seg.end_sec)))
                    continue
                cleaned = _clean_spanish_text(seg.text or "")
                if not cleaned:
                    continue
                words = max(1, len(cleaned.split()))
                est_dur = max(0.8, round(words / 2.7, 2))
                virtual_clips.append(
                    {
                        "type": seg.type,
                        "start_sec": max(0.0, float(seg.start_sec)),
                        "end_sec": max(float(seg.start_sec) + est_dur, float(seg.end_sec)),
                        "duration_sec": est_dur,
                        "speaker_id": seg.speaker_id,
                        "character_name": seg.character_name,
                        "voice_profile": seg.voice_profile,
                        "emotion": getattr(seg, "emotion", "neutral"),
                        "is_thought": bool(getattr(seg, "is_thought", False)),
                        "text": cleaned,
                    }
                )
            aligned_clips = _resolve_overlaps(
                virtual_clips,
                extra_forbidden_intervals=forbidden_dialogues,
                retempo_files=False,
            )
            max_dur = max(1.0, float(yt_info.duration_sec))
            aligned_segments = []
            for c in aligned_clips:
                s_sec = round(max(0.0, min(max_dur - 0.2, float(c["start_sec"]))), 2)
                e_sec = round(min(max_dur, max(s_sec + 0.2, s_sec + float(c["duration_sec"]))), 2)
                aligned_segments.append(
                    Segment(
                        type=c["type"],
                        start_sec=s_sec,
                        end_sec=e_sec,
                        speaker_id=c["speaker_id"],
                        character_name=c["character_name"],
                        voice_profile=c["voice_profile"],
                        emotion=c["emotion"],
                        is_thought=c["is_thought"],
                        text=c["text"],
                    )
                )
            script = EpisodeScript(summary=script.summary, segments=aligned_segments)

            print("[5/5] Exportando manifest.json compatible (0 descargas de video)...")
            manifest_path = export_overlay_package(
                overlay_dir,
                raw_input=raw_input,
                title=yt_info.title,
                duration_sec=yt_info.duration_sec,
                mode=mode,
                script=script,
                voice_wavs={},
                clips_by_track={},
                source_url_override=args.source_url or yt_info.canonical_url,
                video_id_override=args.video_id_override or yt_info.video_id,
            )
            _cleanup_heavy_temp_files(work_dir)
            total_elapsed = time.time() - t_total_start
            print(
                f"\n¡Listo en {total_elapsed:.1f}s! Paquete YouTube directo ({model_used}) generado en {manifest_path}"
            )
            return 0

        # Ruta TTS cloud en overlay sin video local
        detected_provider, _, _ = get_active_tts_provider()
        provider = args.tts_provider if args.tts_provider != "auto" else detected_provider
        print(f"[4/5] Sintetizando voces cloud ({provider.upper()}) desde guion YouTube directo...")
        clips = synthesize_segments(
            script,
            work_dir / f"tts_{mode}_{provider}_v3",
            only_ad=(mode == "ad"),
            external_speech_intervals=None,
            tts_provider_override=args.tts_provider,
        )
        dialogue_clips = [c for c in clips if c["type"] == "dialogue"]
        ad_clips = [c for c in clips if c["type"] == "ad"]
        if not clips:
            raise RuntimeError(
                f"[tts:{provider}] No se pudo sintetizar ningún clip de audio para el guion de YouTube."
            )
        voice_wavs: dict[str, Path] = {}
        clips_by_track: dict[str, list[dict]] = {}
        if mode == "dub":
            w = work_dir / "voices_dub_only.wav"
            build_voice_track(dialogue_clips, yt_info.duration_sec, w)
            voice_wavs["dub"] = w
            clips_by_track["dub"] = dialogue_clips
        elif mode == "ad":
            w = work_dir / "voices_ad_only.wav"
            build_voice_track(ad_clips, yt_info.duration_sec, w)
            voice_wavs["ad"] = w
            clips_by_track["ad"] = ad_clips
        else:
            if dialogue_clips:
                w_dub = work_dir / "voices_dub.wav"
                build_voice_track(dialogue_clips, yt_info.duration_sec, w_dub)
                voice_wavs["dub"] = w_dub
                clips_by_track["dub"] = dialogue_clips
            if ad_clips:
                w_ad = work_dir / "voices_ad.wav"
                build_voice_track(ad_clips, yt_info.duration_sec, w_ad)
                voice_wavs["ad"] = w_ad
                clips_by_track["ad"] = ad_clips
            w_both = work_dir / "voices_dub_ad.wav"
            build_voice_track(clips, yt_info.duration_sec, w_both)
            voice_wavs["dub_ad"] = w_both
            clips_by_track["dub_ad"] = clips

        print("[5/5] Exportando paquete overlay desde guion YouTube directo...")
        manifest_path = export_overlay_package(
            overlay_dir,
            raw_input=raw_input,
            title=yt_info.title,
            duration_sec=yt_info.duration_sec,
            mode=mode,
            script=script,
            voice_wavs=voice_wavs,
            clips_by_track=clips_by_track,
            source_url_override=args.source_url or yt_info.canonical_url,
            video_id_override=args.video_id_override or yt_info.video_id,
        )
        _cleanup_heavy_temp_files(work_dir)
        return 0

    # 1b. Ruta clásica (archivos locales o --use-legacy-ytdlp explícito)
    yt_sub_script = None
    yt_sub_title: str | None = None
    yt_sub_duration: float = 0.0

    if (
        args.export_overlay
        and args.tts_provider == "device"
        and args.script is None
        and not args.demo_script
        and raw_input.startswith(("http://", "https://"))
        and extract_youtube_video_id(raw_input) is not None
        and mode in ("dub", "both")
    ):
        print("[1/5] Buscando subtítulos prioritarios en YouTube (sin descargar video)...")
        cached_sub_json = work_dir / "yt_subs_translated.json"
        if cached_sub_json.exists():
            print("[Subtítulos YT] Reutilizando subtítulos ya traducidos de intento anterior (0 tokens).")
            yt_sub_script = load_script(cached_sub_json)
        else:
            sub_res = fetch_youtube_subtitles(raw_input, work_dir)
            if sub_res is not None:
                cues, sub_lang, sub_title, sub_dur, audio_is_spanish = sub_res
                yt_sub_title = sub_title
                yt_sub_duration = sub_dur
                if audio_is_spanish and mode == "both":
                    print("[Audio Español] El video ya está en español; cambiando automáticamente a Solo AD (sin doblar).")
                    mode = "ad"
                elif cues:
                    yt_sub_script = build_script_from_youtube_subtitles(
                        cues,
                        sub_lang,
                        sub_title,
                        model=args.model,
                    )
                    cached_sub_json.write_text(
                        yt_sub_script.model_dump_json(indent=2),
                        encoding="utf-8",
                    )
        if yt_sub_script is not None:
            # En modo 'dub' (Solo Doblaje), ya terminamos SIN descargar el video ni enviar video a Gemini!
            if mode == "dub":
                print("[5/5] Exportando manifest.json directo desde subtítulos de YouTube...")
                overlay_dir = (
                    args.output_file.resolve()
                    if args.output_file
                    else (output_dir / f"{extract_youtube_video_id(raw_input)}_overlay")
                )
                manifest_path = export_overlay_package(
                    overlay_dir,
                    raw_input=raw_input,
                    title=yt_sub_title or extract_youtube_video_id(raw_input) or "video",
                    duration_sec=yt_sub_duration,
                    mode="dub",
                    script=yt_sub_script,
                    voice_wavs={},
                    clips_by_track={},
                    source_url_override=args.source_url or raw_input,
                    video_id_override=args.video_id_override,
                )
                _cleanup_heavy_temp_files(work_dir)
                total_elapsed = time.time() - t_total_start
                print(
                    f"\n¡Listo en {total_elapsed:.1f}s! Paquete Doblaje (Subtítulos YT) generado en {manifest_path}"
                )
                return 0
            print(
                "[Subtítulos YT] Diálogos listos desde subtítulos; "
                "Gemini solo analizará la parte visual (AD) para ahorrar tokens."
            )

    # 1b. Obtener el archivo de video (local o URL)
    if raw_input.startswith(("http://", "https://")):
        print(f"[1/5] Descargando desde enlace con yt-dlp: {raw_input}")
        source_video = download_from_url(raw_input, output_dir / "downloads")
    else:
        source_video = Path(raw_input).expanduser().resolve()
        if not source_video.exists():
            print(f"Error: no existe el archivo {source_video}", file=sys.stderr)
            return 1
        print(f"[1/5] Video local detectado: {source_video}")

    # 2. Recortar fragmento si se indicó --start o --duration
    if args.start > 0 or args.duration is not None:
        clip_path = work_dir / f"{source_video.stem}_clip.mp4"
        print(
            f"[2/5] Recortando fragmento (inicio={args.start}s, duración={args.duration or 'fin'}s)..."
        )
        video_to_process = cut_clip(source_video, clip_path, args.start, args.duration)
    else:
        video_to_process = source_video
        print("[2/5] Usando el archivo completo sin recortar.")

    total_duration = get_media_duration(video_to_process)
    print(f"      Modo: {mode.upper()} | Duración del video: {total_duration:.2f}s")

    # 3. Obtener o generar el guion
    suffix_by_mode = {"dub": "dub_script.json", "ad": "ad_script.json", "both": "script.json"}
    script_json_path = output_dir / f"{source_video.stem}_{suffix_by_mode[mode]}"
    if args.script is not None:
        print(f"[3/5] Cargando guion existente: {args.script}")
        script = load_script(args.script)
    elif args.demo_script:
        print(f"[3/5] Generando guion de demostración en {script_json_path}")
        script = save_demo_script(script_json_path, total_duration)
    else:
        # Si ya extrajimos diálogos desde subtítulos de YouTube en mode='both',
        # pedimos a Gemini SOLO 'ad' a 0.5 fps (~50% menos tokens sin perder calidad visual ni subtítulos).
        # Si no hay subtítulos de YT y se requieren hardsubs, mantenemos 1.0 fps para no perder subtítulos breves.
        gemini_mode = "ad" if (yt_sub_script is not None and mode == "both") else mode
        smart_fps = 0.5 if gemini_mode == "ad" else 1.0
        subtitle_speakers_map: dict[int, tuple[str, str]] = {}
        print(f"[3/5] Analizando video por bloques ({gemini_mode.upper()}, {smart_fps:g} fps) con Gemini...")
        script = analyze_video_chunked(
            video_to_process,
            work_dir / f"chunks_{gemini_mode}_v3",
            script_json_path,
            chunk_sec=max(60.0, args.chunk_minutes * 60.0),
            model=args.model,
            mode=gemini_mode,  # type: ignore[arg-type]
            general_video=args.general,
            analysis_fps=smart_fps,
            subtitle_segments=(yt_sub_script.segments if (yt_sub_script is not None and mode == "both") else None),
            subtitle_speakers_out=(subtitle_speakers_map if (yt_sub_script is not None and mode == "both") else None),
        )
        if yt_sub_script is not None and mode == "both":
            from src.analyzer import EpisodeScript

            tagged_sub_segs = []
            for idx_s, seg in enumerate(yt_sub_script.segments):
                if idx_s in subtitle_speakers_map:
                    cname, vprof = subtitle_speakers_map[idx_s]
                    tagged_sub_segs.append(
                        seg.model_copy(
                            update={
                                "character_name": cname,
                                "speaker_id": cname.upper().replace(" ", "_")[:24],
                                "voice_profile": vprof,
                            }
                        )
                    )
                else:
                    tagged_sub_segs.append(seg)

            ad_only_segs = [s for s in script.segments if s.type == "ad"]
            merged_segs = sorted(
                tagged_sub_segs + ad_only_segs,
                key=lambda s: (s.start_sec, s.end_sec),
            )
            merged_summary = script.summary.strip() or yt_sub_script.summary.strip()
            script = EpisodeScript(summary=merged_summary, segments=merged_segs)
            print(
                f"[Subtítulos YT + AD] Fusionados {len(tagged_sub_segs)} diálogos "
                f"({len(subtitle_speakers_map)} con hablante/género verificado por audio) "
                f"+ {len(ad_only_segs)} audiodescripciones."
            )
        elif yt_sub_script is None and mode in ("dub", "both"):
            # Nivel 3 (Respaldo automático): si no hubo subtítulos YT ni subtítulos en imagen suficientes,
            # usar reconocimiento de voz local (faster-whisper) + traducción ligera solo-texto.
            dial_count = sum(1 for s in script.segments if s.type == "dialogue")
            if dial_count == 0:
                print("[Nivel 3 - Reconocimiento de voz] Sin subtítulos detectados; ejecutando Whisper local...")
                try:
                    w_segs = transcribe_local_whisper(video_to_process, model_size=args.whisper_model, language=None)
                    if w_segs:
                        w_script = build_script_from_youtube_subtitles(
                            w_segs,
                            lang_code="auto",
                            title=source_video.stem,
                            model=args.model,
                        )
                        from src.analyzer import EpisodeScript

                        ad_only_segs = [s for s in script.segments if s.type == "ad"]
                        merged_segs = sorted(
                            w_script.segments + ad_only_segs,
                            key=lambda s: (s.start_sec, s.end_sec),
                        )
                        merged_summary = script.summary.strip() or w_script.summary.strip()
                        script = EpisodeScript(summary=merged_summary, segments=merged_segs)
                        print(
                            f"[Nivel 3 - Whisper + AD] Recuperados {len(w_script.segments)} diálogos por voz "
                            f"+ {len(ad_only_segs)} AD."
                        )
                except Exception as exc:
                    print(f"[Nivel 3 - Whisper] Aviso: no se pudo ejecutar respaldo de voz ({type(exc).__name__}).")

    # 3b. Opcional: transcripción local con Whisper para videos sin subtítulos
    if args.whisper:
        whisper_txt = work_dir / f"{source_video.stem}_whisper.txt"
        if not whisper_txt.exists():
            w_segs = transcribe_local_whisper(video_to_process, model_size=args.whisper_model)
            whisper_txt.write_text(
                "\n".join(f"[{s:.2f}-{e:.2f}] {t}" for s, e, t in w_segs),
                encoding="utf-8",
            )
            print(f"[Whisper local] Referencia guardada en {whisper_txt}")

    # 4a. Modo TTS ilimitado del dispositivo (Android/TalkBack): aplica Silero VAD + reubicación AD (±3.5s)
    # y limpieza de texto igual que en PC, pero sin sintetizar MP3 en la nube.
    if args.export_overlay and args.tts_provider == "device":
        from src.tts import _clean_spanish_text, _resolve_overlaps

        print("[4/5] Modo TTS del dispositivo: ejecutando Silero VAD y reubicación exacta de AD (±3.5s)...")
        vad_intervals: list[tuple[float, float]] | None = None
        try:
            vad_intervals = detect_speech_intervals_vad(video_to_process)
        except Exception as exc:
            print(f"[VAD local] Aviso: Silero VAD no disponible ({type(exc).__name__}); usando pausas de Gemini.")

        # Construir clips virtuales con duración estimada (~2.7 palabras/s) para reutilizar _resolve_overlaps
        virtual_clips: list[dict] = []
        forbidden_dialogues: list[tuple[float, float]] = []
        for seg in script.segments:
            if mode == "ad" and seg.type == "dialogue":
                forbidden_dialogues.append((max(0.0, seg.start_sec), max(seg.start_sec + 0.2, seg.end_sec)))
                continue
            cleaned = _clean_spanish_text(seg.text or "")
            if not cleaned:
                continue
            words = max(1, len(cleaned.split()))
            est_dur = max(0.8, round(words / 2.7, 2))
            virtual_clips.append(
                {
                    "type": seg.type,
                    "start_sec": max(0.0, float(seg.start_sec)),
                    "end_sec": max(float(seg.start_sec) + est_dur, float(seg.end_sec)),
                    "duration_sec": est_dur,
                    "speaker_id": seg.speaker_id,
                    "character_name": seg.character_name,
                    "voice_profile": seg.voice_profile,
                    "emotion": getattr(seg, "emotion", "neutral"),
                    "is_thought": bool(getattr(seg, "is_thought", False)),
                    "text": cleaned,
                }
            )

        extra_forbidden = vad_intervals if (mode == "ad" and vad_intervals) else forbidden_dialogues
        aligned_clips = _resolve_overlaps(
            virtual_clips,
            extra_forbidden_intervals=extra_forbidden,
            retempo_files=False,
        )
        # Reemplazar segmentos del guion con los tiempos alineados y limpios
        from src.analyzer import EpisodeScript, Segment

        aligned_segments = [
            Segment(
                type=c["type"],
                start_sec=c["start_sec"],
                end_sec=round(c["start_sec"] + c["duration_sec"], 2),
                speaker_id=c["speaker_id"],
                character_name=c["character_name"],
                voice_profile=c["voice_profile"],
                emotion=c["emotion"],
                is_thought=c["is_thought"],
                text=c["text"],
            )
            for c in aligned_clips
        ]
        script = EpisodeScript(summary=script.summary, segments=aligned_segments)

        print("[5/5] Exportando manifest.json alineado (0 archivos de audio pesados)...")
        overlay_dir = args.output_file.resolve() if args.output_file else (output_dir / f"{source_video.stem}_overlay")
        manifest_path = export_overlay_package(
            overlay_dir,
            raw_input=raw_input,
            title=source_video.stem,
            duration_sec=total_duration,
            mode=mode,
            script=script,
            voice_wavs={},
            clips_by_track={},
            source_url_override=args.source_url,
            video_id_override=args.video_id_override,
        )
        _cleanup_heavy_temp_files(work_dir)
        total_elapsed = time.time() - t_total_start
        mins, secs = divmod(int(round(total_elapsed)), 60)
        print("\n¡Listo! Paquete solo-guion alineado para TTS ilimitado de Android generado:")
        print(f"  Carpeta overlay:      {overlay_dir}")
        print(f"  Manifiesto JSON:      {manifest_path}")
        print(f"  Segmentos finales:    {len(aligned_segments)}")
        print(f"  Tiempo total:         {mins}m {secs:02d}s ({total_elapsed:.1f}s)")
        return 0

    # 4. Síntesis de voces en español (Azure AI Speech o respaldo Edge-TTS es-MX)
    vad_speech_intervals: list[tuple[float, float]] | None = None
    if mode == "ad":
        try:
            vad_speech_intervals = detect_speech_intervals_vad(video_to_process)
        except Exception as exc:
            print(f"[VAD local] Aviso: no se pudo ejecutar Silero VAD ({type(exc).__name__}); usando pausas de Gemini.")

    detected_provider, _, _ = get_active_tts_provider()
    provider = args.tts_provider if args.tts_provider != "auto" else detected_provider
    print(f"[4/5] Sintetizando voces es-MX ({provider.upper()})...")
    tts_dir = work_dir / f"tts_{mode}_{provider}_v3"
    clips = synthesize_segments(
        script,
        tts_dir,
        only_ad=(mode == "ad"),
        external_speech_intervals=vad_speech_intervals,
        tts_provider_override=args.tts_provider,
    )
    dialogue_clips = [c for c in clips if c["type"] == "dialogue"]
    ad_clips = [c for c in clips if c["type"] == "ad"]
    print(
        f"      Clips listos: {len(dialogue_clips)} de diálogo, {len(ad_clips)} de audiodescripción."
    )

    # 5a. Modo ligero para app Android: solo pistas de voz (.opus) + manifest.json (sin video)
    if args.export_overlay:
        print("[5/5] Exportando paquete ligero de superposición (.opus + manifest.json)...")
        overlay_dir = args.output_file.resolve() if args.output_file else (output_dir / f"{source_video.stem}_overlay")
        voice_wavs: dict[str, Path] = {}
        clips_by_track: dict[str, list[dict]] = {}

        if mode == "dub":
            dub_wav = work_dir / "voices_dub_only.wav"
            build_voice_track(dialogue_clips, total_duration, dub_wav)
            voice_wavs["dub"] = dub_wav
            clips_by_track["dub"] = dialogue_clips
        elif mode == "ad":
            ad_wav = work_dir / "voices_ad_only.wav"
            build_voice_track(ad_clips, total_duration, ad_wav)
            voice_wavs["ad"] = ad_wav
            clips_by_track["ad"] = ad_clips
        else:
            dub_wav = work_dir / "voices_dub.wav"
            ad_wav = work_dir / "voices_ad.wav"
            dub_ad_wav = work_dir / "voices_dub_ad.wav"
            build_voice_track(dialogue_clips, total_duration, dub_wav)
            build_voice_track(ad_clips, total_duration, ad_wav)
            build_voice_track(clips, total_duration, dub_ad_wav)
            voice_wavs["dub"] = dub_wav
            voice_wavs["ad"] = ad_wav
            voice_wavs["dub_ad"] = dub_ad_wav
            clips_by_track["dub"] = dialogue_clips
            clips_by_track["ad"] = ad_clips
            clips_by_track["dub_ad"] = clips

        manifest_path = export_overlay_package(
            overlay_dir,
            raw_input=raw_input,
            title=source_video.stem,
            duration_sec=total_duration,
            mode=mode,
            script=script,
            voice_wavs=voice_wavs,
            clips_by_track=clips_by_track,
            source_url_override=args.source_url,
            video_id_override=args.video_id_override,
        )
        _cleanup_heavy_temp_files(work_dir)
        total_elapsed = time.time() - t_total_start
        mins, secs = divmod(int(round(total_elapsed)), 60)
        print("\n¡Listo! Paquete ligero para Android generado:")
        print(f"  Carpeta overlay:      {overlay_dir}")
        print(f"  Manifiesto JSON:      {manifest_path}")
        print(f"  Guion JSON editable:  {script_json_path}")
        print(f"  Tiempo total:         {mins}m {secs:02d}s ({total_elapsed:.1f}s)")
        return 0

    # 5. Mezcla con ducking y empaquetado MKV según modo
    print("[5/5] Mezclando pistas con ducking y empaquetando MKV...")
    default_names = {
        "dub": f"{source_video.stem}_doblado.mkv",
        "ad": f"{source_video.stem}_AD.mkv",
        "both": f"{source_video.stem}_accessible.mkv",
    }
    final_mkv = args.output_file.resolve() if args.output_file else (output_dir / default_names[mode])

    orig_lang = "und" if args.general else "jpn"
    orig_title = "Audio Original" if args.general else "Japonés (Original)"
    srt_path: Path | None = None
    if mode in ("dub", "both"):
        srt_path = write_spanish_srt(script.segments, work_dir / f"{source_video.stem}_es.srt")

    if mode == "dub":
        dub_voices_wav = work_dir / "voices_dub_only.wav"
        dub_mixed_wav = work_dir / "mix_dub_only.wav"
        build_voice_track(dialogue_clips, total_duration, dub_voices_wav)
        mix_with_ducking(video_to_process, dub_voices_wav, dub_mixed_wav)
        mux_dub_only_video(
            video_to_process,
            dub_mixed_wav,
            final_mkv,
            srt_path=srt_path,
            orig_lang=orig_lang,
            orig_title=orig_title,
        )
        tracks_msg = f"1) Español (Doblaje) [default]  2) {orig_title}" + ("  + Subtítulos SRT (es)" if srt_path else "")
    elif mode == "ad":
        ad_voices_wav = work_dir / "voices_ad_only.wav"
        ad_mixed_wav = work_dir / "mix_ad_only.wav"
        build_voice_track(ad_clips, total_duration, ad_voices_wav)
        # En Solo AD mantenemos el doblaje original al 100% cuando el narrador AD no habla
        mix_with_ducking(video_to_process, ad_voices_wav, ad_mixed_wav, bg_volume=1.0)
        mux_ad_video(video_to_process, ad_mixed_wav, final_mkv)
        tracks_msg = (
            "1) Español (Doblaje + AD) [default]  "
            "2) Español (Doblaje)  3) Japonés (Original si existe)"
        )
    else:
        dub_voices_wav = work_dir / "voices_dub.wav"
        dub_ad_voices_wav = work_dir / "voices_dub_ad.wav"
        dub_mixed_wav = work_dir / "mix_dub.wav"
        dub_ad_mixed_wav = work_dir / "mix_dub_ad.wav"
        build_voice_track(dialogue_clips, total_duration, dub_voices_wav)
        build_voice_track(clips, total_duration, dub_ad_voices_wav)
        mix_with_ducking(video_to_process, dub_voices_wav, dub_mixed_wav)
        mix_with_ducking(video_to_process, dub_ad_voices_wav, dub_ad_mixed_wav)
        mux_accessible_video(
            video_to_process,
            dub_mixed_wav,
            dub_ad_mixed_wav,
            final_mkv,
            srt_path=srt_path,
            orig_lang=orig_lang,
            orig_title=orig_title,
        )
        tracks_msg = (
            f"1) Español (Doblaje + AD) [default]  2) Español (Doblaje)  3) {orig_title}"
            + ("  + Subtítulos SRT (es)" if srt_path else "")
        )

    if final_mkv.exists() and final_mkv.stat().st_size > 100_000:
        _cleanup_heavy_temp_files(work_dir)

    total_elapsed = time.time() - t_total_start
    mins, secs = divmod(int(round(total_elapsed)), 60)
    print("\n¡Listo! Archivo generado:")
    print(f"  Video MKV:            {final_mkv}")
    print(f"  Guion JSON editable:  {script_json_path}")
    print(f"  Pistas de audio:      {tracks_msg}")
    print(f"  Tiempo total del episodio: {mins}m {secs:02d}s ({total_elapsed:.1f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
