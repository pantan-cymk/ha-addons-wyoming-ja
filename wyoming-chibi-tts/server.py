"""Wyoming Protocol TTS server for chibi-tts (HA add-on & standalone Docker dual-mode).

v0.2.1:
- Dual-mode support: auto-detects HA add-on (/data/options.json or SUPERVISOR_TOKEN)
  vs standalone Docker (environment variables, /dic/custom_words.tsv, no Supervisor discovery).
- Supports `speed` option / env (0.5 - 2.0, default 1.0) using native speed parameter if
  supported or pitch-preserving WSOLA time-stretching in NumPy.
"""

from __future__ import annotations

import sys

from wyoming_ja_common.healthcheck import resolve_healthcheck_port, run_healthcheck

if "--healthcheck" in sys.argv[1:]:
    raise SystemExit(run_healthcheck(resolve_healthcheck_port(10200), b"chibi-tts"))


import asyncio
import contextlib
import inspect
import logging
import os
import signal
import time
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
import torch
from huggingface_hub import hf_hub_download
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.event import Event
from wyoming.info import Attribution, Describe, Info, TtsProgram, TtsVoice
from wyoming.ping import Ping, Pong
from wyoming.server import AsyncEventHandler, AsyncServer
from wyoming.tts import Synthesize

import chibi_yomi
from chibi_tts import infer as chibi_infer
from chibi_tts.infer import load as load_tts_model
from chibi_tts.infer import speak as speak_tts
from chibi_tts.text import reader as load_yomi_reader

from wyoming_ja_common.discovery import register_supervisor_discovery
from wyoming_ja_common.runtime import (
    load_config,
    resolve_bind_host_port,
    resolve_data_dir,
    resolve_options_path,
    resolve_tts_custom_words_path,
)

_LOGGER = logging.getLogger("wyoming_chibi_tts")

SERVICE_VERSION = "0.2.1"
DEFAULT_PORT = 10200
VOICES = ["mio", "yamato"]
SAMPLE_RATE = 24000
SAMPLE_WIDTH = 2  # 16-bit signed PCM
CHANNELS = 1
CHUNK_BYTES = 4096  # 2048 samples per chunk

_EMPTY_SPEECH_ERRORS: tuple[type[BaseException], ...] = tuple(
    err
    for err in (
        getattr(chibi_yomi, "NothingToRead", None),
        getattr(chibi_infer, "NothingToSay", None),
    )
    if isinstance(err, type) and issubclass(err, BaseException)
)

DEFAULT_OPTIONS: dict[str, Any] = {
    "default_voice": "mio",
    "speed": 1.0,
    "threads": 2,
    "debug": False,
}

ENV_SPECS: dict[str, tuple[str, str]] = {
    "default_voice": ("DEFAULT_VOICE", "str_strip"),
    "speed": ("SPEED", "float"),
    "threads": ("THREADS", "int"),
    "debug": ("DEBUG", "bool"),
}


def ensure_models(data_dir: Path, custom_words_path: Path) -> tuple[Path, Path, Path]:
    """Download chibi-tts and chibi-yomi checkpoints into data_dir if missing."""
    tts_dir = data_dir / "chibi-tts"
    yomi_dir = data_dir / "chibi-yomi"
    tts_dir.mkdir(parents=True, exist_ok=True)
    yomi_dir.mkdir(parents=True, exist_ok=True)

    for filename in ("model.safetensors", "config.json"):
        if not (tts_dir / filename).exists():
            _LOGGER.info("Downloading simulacra-inc/chibi-tts/%s ...", filename)
            hf_hub_download(
                repo_id="simulacra-inc/chibi-tts",
                filename=filename,
                local_dir=str(tts_dir),
            )

    for filename in ("model.safetensors", "config.json", "words.tsv"):
        if not (yomi_dir / filename).exists():
            _LOGGER.info("Downloading simulacra-inc/chibi-yomi/%s ...", filename)
            hf_hub_download(
                repo_id="simulacra-inc/chibi-yomi",
                filename=filename,
                local_dir=str(yomi_dir),
            )

    base_words = yomi_dir / "words.tsv"
    if custom_words_path.exists():
        merged_words = yomi_dir / "words_merged.tsv"
        base_text = base_words.read_text(encoding="utf-8").rstrip("\n")
        custom_lines = [
            line
            for line in custom_words_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if custom_lines:
            merged_words.write_text(
                base_text + "\n" + "\n".join(custom_lines) + "\n",
                encoding="utf-8",
            )
            _LOGGER.info(
                "Loaded %d custom dictionary entries from %s",
                len(custom_lines),
                custom_words_path,
            )
            return tts_dir, yomi_dir, merged_words

    return tts_dir, yomi_dir, base_words


def detect_native_speed_param() -> str | None:
    """Check whether chibi_tts.infer.speak accepts a native speed parameter."""
    try:
        params = set(inspect.signature(speak_tts).parameters.keys())
        for candidate in ("speed", "length_scale", "rate"):
            if candidate in params:
                return candidate
    except Exception:
        pass
    return None


def wsola_time_stretch(
    audio: np.ndarray,
    speed: float,
    sample_rate: int = SAMPLE_RATE,
) -> np.ndarray:
    """Pitch-preserving WSOLA time-stretching in pure NumPy.

    speed > 1.0 makes speech faster (shorter); speed < 1.0 makes speech slower (longer).
    """
    x = np.asarray(audio, dtype=np.float32).reshape(-1)
    if abs(speed - 1.0) < 1e-3 or x.size < int(sample_rate * 0.06):
        return x

    # 30 ms Hann window, 15 ms synthesis hop (50% overlap -> COLA exact), +-10 ms search
    win_len = int(round(sample_rate * 0.030))
    if win_len % 2 != 0:
        win_len += 1
    hs = win_len // 2
    ha = hs * float(speed)
    delta = int(round(sample_rate * 0.010))

    if x.size <= win_len + hs:
        return x

    window = np.hanning(win_len + 1)[:-1].astype(np.float32)

    out_len = max(win_len, int(round(x.size / float(speed))))
    out = np.zeros(out_len + win_len, dtype=np.float32)
    norm = np.zeros(out_len + win_len, dtype=np.float32)

    out[:win_len] += x[:win_len] * window
    norm[:win_len] += window

    prev_src = 0
    out_pos = hs
    step = 1
    max_start = x.size - win_len

    while out_pos < out_len:
        target_src = int(round(step * ha))
        if target_src >= max_start:
            break

        ref_start = prev_src + hs
        if ref_start + win_len <= x.size:
            ref = x[ref_start : ref_start + win_len]
            s_min = max(0, target_src - delta)
            s_max = min(max_start, target_src + delta)

            if s_max > s_min:
                seg = x[s_min : s_max + win_len]
                num_cand = s_max - s_min + 1
                cand = np.lib.stride_tricks.as_strided(
                    seg,
                    shape=(num_cand, win_len),
                    strides=(seg.strides[0], seg.strides[0]),
                )
                ref_sub = ref[::2]
                cand_sub = cand[:, ::2]
                corr = cand_sub @ ref_sub
                energy = np.sqrt(np.sum(cand_sub * cand_sub, axis=1) + 1e-12)
                best_offset = int(np.argmax(corr / energy))
                best_src = s_min + best_offset
            else:
                best_src = target_src
        else:
            best_src = target_src

        frame = x[best_src : best_src + win_len]
        out[out_pos : out_pos + win_len] += frame * window
        norm[out_pos : out_pos + win_len] += window

        prev_src = best_src
        out_pos += hs
        step += 1

    valid_len = min(out_pos + hs, out.size)
    out = out[:valid_len]
    norm = norm[:valid_len]
    mask = norm > 1e-4
    out[mask] /= norm[mask]
    return np.clip(out, -1.0, 1.0).astype(np.float32)


def synthesize_pcm(
    model,
    yomi,
    text: str,
    voice: str,
    speed: float = 1.0,
    native_speed_param: str | None = None,
) -> tuple[bytes, float]:
    """Synthesize speech with chibi-tts and return (24 kHz 16-bit mono PCM bytes, elapsed_ms)."""
    cleaned = text.strip()
    if not cleaned:
        return b"", 0.0

    t0 = time.monotonic()
    kwargs: dict = {}
    use_wsola = abs(speed - 1.0) >= 1e-3
    if use_wsola and native_speed_param is not None:
        if native_speed_param == "length_scale":
            kwargs["length_scale"] = 1.0 / speed
        else:
            kwargs[native_speed_param] = speed
        use_wsola = False

    try:
        with torch.inference_mode():
            wave, _ = speak_tts(model, yomi, cleaned, voice, **kwargs)
    except _EMPTY_SPEECH_ERRORS:
        _LOGGER.debug("Nothing to read/say for input: %r", cleaned)
        return b"", (time.monotonic() - t0) * 1000.0

    if hasattr(wave, "detach"):
        audio = wave.detach().cpu().numpy()
    else:
        audio = np.asarray(wave)

    audio = np.squeeze(audio).astype(np.float32)
    if audio.size == 0:
        return b"", (time.monotonic() - t0) * 1000.0

    if use_wsola:
        audio = wsola_time_stretch(audio, speed=speed, sample_rate=SAMPLE_RATE)

    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    return pcm.tobytes(), elapsed_ms


class ChibiTtsEventHandler(AsyncEventHandler):
    """Handle Wyoming events for chibi-tts."""

    def __init__(
        self,
        wyoming_info: Info,
        model,
        yomi,
        voices: list[str],
        default_voice: str,
        speed: float,
        native_speed_param: str | None,
        synth_lock: asyncio.Lock,
        *args,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.wyoming_info = wyoming_info
        self.model = model
        self.yomi = yomi
        self.voices = voices
        self.default_voice = default_voice
        self.speed = speed
        self.native_speed_param = native_speed_param
        self.synth_lock = synth_lock

    async def handle_event(self, event: Event) -> bool:
        if Describe.is_type(event.type):
            await self.write_event(self.wyoming_info.event())
            return True

        if Ping.is_type(event.type):
            ping = Ping.from_event(event)
            await self.write_event(Pong(text=ping.text).event())
            return True

        if not Synthesize.is_type(event.type):
            return True

        request = Synthesize.from_event(event)
        requested_voice = (
            request.voice.name
            if request.voice and request.voice.name
            else self.default_voice
        )
        voice = requested_voice if requested_voice in self.voices else self.default_voice

        async with self.synth_lock:
            pcm, elapsed_ms = await asyncio.to_thread(
                synthesize_pcm,
                self.model,
                self.yomi,
                request.text,
                voice,
                self.speed,
                self.native_speed_param,
            )

        audio_sec = (len(pcm) / SAMPLE_WIDTH) / SAMPLE_RATE if pcm else 0.0
        _LOGGER.info(
            "Synthesized (%s, speed=%.2f) %.2fs audio in %.0fms: %s",
            voice,
            self.speed,
            audio_sec,
            elapsed_ms,
            request.text,
        )

        await self.write_event(
            AudioStart(
                rate=SAMPLE_RATE,
                width=SAMPLE_WIDTH,
                channels=CHANNELS,
            ).event()
        )

        if not pcm:
            pcm = bytes((SAMPLE_RATE // 10) * SAMPLE_WIDTH)

        for i in range(0, len(pcm), CHUNK_BYTES):
            await self.write_event(
                AudioChunk(
                    rate=SAMPLE_RATE,
                    width=SAMPLE_WIDTH,
                    channels=CHANNELS,
                    audio=pcm[i : i + CHUNK_BYTES],
                ).event()
            )

        await self.write_event(AudioStop().event())
        return True


async def main() -> None:
    data_dir = resolve_data_dir()
    options_path = resolve_options_path(data_dir)
    opts, mode = load_config(
        DEFAULT_OPTIONS,
        env_specs=ENV_SPECS,
        options_path=options_path,
        logger=_LOGGER,
    )
    host, port = resolve_bind_host_port(DEFAULT_PORT)
    custom_words_path = resolve_tts_custom_words_path(mode)

    debug = bool(opts.get("debug", False))
    threads = max(1, min(16, int(opts.get("threads", 2))))
    speed = max(0.5, min(2.0, float(opts.get("speed", 1.0))))
    default_voice = str(opts.get("default_voice", "mio")).strip()
    if default_voice not in VOICES:
        default_voice = VOICES[0]

    os.environ["OMP_WAIT_POLICY"] = "PASSIVE"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    if debug:
        _LOGGER.setLevel(logging.DEBUG)
    for noisy in ("httpcore", "httpcore2", "httpx", "httpx2", "filelock"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    torch.set_num_threads(threads)

    tts_dir, yomi_dir, words_path = ensure_models(data_dir, custom_words_path)
    _LOGGER.info("Loading chibi-tts (%s) and chibi-yomi (%s) ...", tts_dir, yomi_dir)
    model = load_tts_model(str(tts_dir))
    yomi = load_yomi_reader(str(yomi_dir), str(words_path))

    native_speed_param = detect_native_speed_param()
    speed_mode = (
        "bypass"
        if abs(speed - 1.0) < 1e-3
        else (f"native:{native_speed_param}" if native_speed_param else "wsola")
    )

    _LOGGER.info(
        "Warming up model with voice '%s' (speed=%.2f, mode=%s) ...",
        default_voice,
        speed,
        speed_mode,
    )
    _, warmup_ms = synthesize_pcm(
        model,
        yomi,
        "準備が完了しました。",
        default_voice,
        speed=speed,
        native_speed_param=native_speed_param,
    )
    _LOGGER.info("Warmup completed in %.0fms", warmup_ms)

    attribution = Attribution(
        name="Simulacra Inc. (chibi-tts)",
        url="https://github.com/simulacra-inc/chibi-tts",
    )
    wyoming_info = Info(
        tts=[
            TtsProgram(
                name="chibi-tts",
                description="Small Japanese TTS (chibi-tts + chibi-yomi, 24 kHz)",
                attribution=attribution,
                installed=True,
                version=SERVICE_VERSION,
                voices=[
                    TtsVoice(
                        name=v,
                        description=f"chibi-tts ({v})",
                        attribution=attribution,
                        installed=True,
                        version=SERVICE_VERSION,
                        languages=["ja", "ja_JP"],
                    )
                    for v in VOICES
                ],
            )
        ]
    )

    uri = f"tcp://{host}:{port}"
    synth_lock = asyncio.Lock()
    server = AsyncServer.from_uri(uri)
    discovery_task = asyncio.create_task(
        register_supervisor_discovery(port, mode=mode, logger=_LOGGER)
    )

    _LOGGER.info(
        "Ready on %s (mode=%s, data_dir=%s, custom_words=%s, voices=%s, default=%s, "
        "speed=%.2f [%s], threads=%d)",
        uri,
        mode,
        data_dir,
        custom_words_path,
        VOICES,
        default_voice,
        speed,
        speed_mode,
        threads,
    )
    run_task = asyncio.create_task(
        server.run(
            partial(
                ChibiTtsEventHandler,
                wyoming_info,
                model,
                yomi,
                VOICES,
                default_voice,
                speed,
                native_speed_param,
                synth_lock,
            )
        )
    )
    loop = asyncio.get_running_loop()

    def _request_shutdown(sig_name: str) -> None:
        _LOGGER.info("Received %s, shutting down...", sig_name)
        if not run_task.done():
            run_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
        except NotImplementedError:
            pass

    try:
        await run_task
    except asyncio.CancelledError:
        pass
    finally:
        discovery_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await discovery_task
        if hasattr(server, "stop"):
            with contextlib.suppress(Exception):
                await server.stop()


if __name__ == "__main__":
    asyncio.run(main())
