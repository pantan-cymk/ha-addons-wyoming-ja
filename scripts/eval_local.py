#!/usr/bin/env python3
"""One-command local evaluation harness for Wyoming Japanese Voice (Chibi TTS + Kanaria/Haas STT).

Zero third-party dependencies (Python 3.10+ stdlib only) so it runs directly on
Proxmox / Orange Pi 5 / developer hosts against `docker compose --profile all`.

Features:
- Probes Wyoming `describe` on reachable services (Chibi :10200, Kanaria :10300, Haas :10301).
- Synthesizes golden cases via Chibi TTS, records TTFA / total_ms / RTFx, checks waveform
  sanity (silence, NaN/Inf, clipping, plausible duration), and exports WAV files for listening.
- Feeds synthesized audio (resampled to 16 kHz mono PCM) into Kanaria and Haas STT for
  TTS -> STT round-trip Character Error Rate (CER) and latency comparison.
- Optionally evaluates local real-microphone WAV clips in `--wav-dir` (e.g. `eval_wavs/`).
- Writes `report.json` + `report.md` under `eval_out/<timestamp>/` and compares against
  `eval_out/latest.json` (or `--compare <path>`) to highlight regressions.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import struct
import sys
import time
import unicodedata
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CASES_PATH = REPO_ROOT / "tests" / "fixtures" / "eval_cases.json"
DEFAULT_OUT_DIR = REPO_ROOT / "eval_out"

_RE_CER_STRIP = re.compile(r"[\s。、，．.,？！?!…・「」『』【】（）()\[\]\"'`]+")


# ------------------------------------------------------------------------------
# Minimal pure-stdlib Wyoming wire client
# ------------------------------------------------------------------------------
async def write_wyoming_event(
    writer: asyncio.StreamWriter,
    event_type: str,
    data: dict[str, Any] | None = None,
    payload: bytes | None = None,
) -> None:
    header: dict[str, Any] = {"type": event_type}
    if data:
        header["data"] = data
    if payload:
        header["payload_length"] = len(payload)
    line = (json.dumps(header, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    writer.write(line)
    if payload:
        writer.write(payload)
    await writer.drain()


async def read_wyoming_event(
    reader: asyncio.StreamReader,
    *,
    timeout: float = 60.0,
) -> tuple[str, dict[str, Any], bytes] | None:
    raw_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
    if not raw_line:
        return None
    header = json.loads(raw_line.decode("utf-8"))
    event_type = str(header["type"])
    data: dict[str, Any] = dict(header.get("data") or {})

    data_length = int(header.get("data_length") or 0)
    if data_length > 0:
        extra_raw = await asyncio.wait_for(reader.readexactly(data_length), timeout=timeout)
        extra = json.loads(extra_raw.decode("utf-8"))
        if isinstance(extra, dict):
            data.update(extra)

    payload_length = int(header.get("payload_length") or 0)
    payload = b""
    if payload_length > 0:
        payload = await asyncio.wait_for(reader.readexactly(payload_length), timeout=timeout)

    return event_type, data, payload


async def wyoming_describe(host: str, port: int, timeout: float = 5.0) -> dict[str, Any] | None:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    except OSError:
        return None
    try:
        await write_wyoming_event(writer, "describe")
        resp = await read_wyoming_event(reader, timeout=timeout)
        if resp is None:
            return None
        ev_type, data, _ = resp
        return data if ev_type == "info" else None
    except Exception:
        return None
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def wyoming_tts_synthesize(
    host: str,
    port: int,
    text: str,
    *,
    voice: str = "",
    timeout: float = 60.0,
) -> dict[str, Any]:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=10.0)
    try:
        req_data: dict[str, Any] = {"text": text}
        if voice:
            req_data["voice"] = {"name": voice}

        t0 = time.monotonic()
        await write_wyoming_event(writer, "synthesize", data=req_data)

        rate, width, channels = 24000, 2, 1
        pcm = bytearray()
        ttfa_ms: float | None = None
        chunks = 0

        while True:
            ev = await read_wyoming_event(reader, timeout=timeout)
            if ev is None:
                break
            ev_type, data, payload = ev
            if ev_type == "audio-start":
                rate = int(data.get("rate", rate))
                width = int(data.get("width", width))
                channels = int(data.get("channels", channels))
            elif ev_type == "audio-chunk":
                if payload:
                    if ttfa_ms is None:
                        ttfa_ms = (time.monotonic() - t0) * 1000.0
                    pcm.extend(payload)
                    chunks += 1
            elif ev_type == "audio-stop":
                break

        total_ms = (time.monotonic() - t0) * 1000.0
        return {
            "pcm": bytes(pcm),
            "rate": rate,
            "width": width,
            "channels": channels,
            "chunks": chunks,
            "ttfa_ms": round(ttfa_ms if ttfa_ms is not None else total_ms, 1),
            "total_ms": round(total_ms, 1),
        }
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def wyoming_stt_transcribe(
    host: str,
    port: int,
    pcm_16k: bytes,
    *,
    rate: int = 16000,
    width: int = 2,
    channels: int = 1,
    chunk_bytes: int = 4096,
    timeout: float = 60.0,
) -> dict[str, Any]:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=10.0)
    try:
        t0 = time.monotonic()
        await write_wyoming_event(writer, "transcribe", data={"language": "ja"})
        await write_wyoming_event(
            writer,
            "audio-start",
            data={"rate": rate, "width": width, "channels": channels},
        )
        for i in range(0, len(pcm_16k), chunk_bytes):
            await write_wyoming_event(
                writer,
                "audio-chunk",
                data={"rate": rate, "width": width, "channels": channels},
                payload=pcm_16k[i : i + chunk_bytes],
            )
        await write_wyoming_event(writer, "audio-stop")

        transcript = ""
        while True:
            ev = await read_wyoming_event(reader, timeout=timeout)
            if ev is None:
                break
            ev_type, data, _ = ev
            if ev_type == "transcript":
                transcript = str(data.get("text", ""))
                break

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        return {"text": transcript, "elapsed_ms": round(elapsed_ms, 1)}
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


# ------------------------------------------------------------------------------
# Audio analysis, resampling, CER, and regression diff helpers (pure stdlib)
# ------------------------------------------------------------------------------
def analyze_pcm16_sanity(
    pcm: bytes,
    rate: int,
    channels: int,
    *,
    text: str,
    expect_audio: bool,
) -> dict[str, Any]:
    sample_count = len(pcm) // 2
    frame_count = sample_count // max(1, channels)
    duration_s = frame_count / float(max(1, rate))

    warnings: list[str] = []
    if sample_count == 0:
        if expect_audio:
            warnings.append("empty_pcm")
        return {
            "duration_s": 0.0,
            "rms": 0.0,
            "peak": 0.0,
            "clip_ratio": 0.0,
            "sanity_ok": len(warnings) == 0,
            "warnings": warnings,
        }

    samples = struct.unpack(f"<{sample_count}h", pcm[: sample_count * 2])
    sum_sq = 0.0
    peak_i = 0
    clipped = 0
    for s in samples:
        a = abs(s)
        if a > peak_i:
            peak_i = a
        if a >= 32760:
            clipped += 1
        norm = s / 32768.0
        sum_sq += norm * norm

    rms = math.sqrt(sum_sq / sample_count)
    peak = peak_i / 32768.0
    clip_ratio = clipped / sample_count

    if expect_audio:
        if rms < 0.005:
            warnings.append(f"too_quiet(rms={rms:.4f})")
        if clip_ratio > 0.01:
            warnings.append(f"clipping({clip_ratio:.2%})")
        char_len = max(1, len(_RE_CER_STRIP.sub("", text)))
        # Conservative bounds: 0.03s..0.75s per non-space char (accommodates kanji & long readings)
        if duration_s < max(0.15, char_len * 0.03):
            warnings.append(f"too_short({duration_s:.2f}s for {char_len} chars)")
        if duration_s > max(4.0, char_len * 0.75):
            warnings.append(f"too_long({duration_s:.2f}s for {char_len} chars)")
    else:
        # Boundary non-speech case: should return brief silence (<= 0.5s, near-zero RMS)
        if rms > 0.02:
            warnings.append(f"unexpected_speech_on_boundary(rms={rms:.4f})")
        if duration_s > 0.5:
            warnings.append(f"boundary_audio_too_long({duration_s:.2f}s)")

    return {
        "duration_s": round(duration_s, 3),
        "rms": round(rms, 4),
        "peak": round(peak, 4),
        "clip_ratio": round(clip_ratio, 5),
        "sanity_ok": len(warnings) == 0,
        "warnings": warnings,
    }


def resample_pcm16_to_16k_mono(pcm: bytes, src_rate: int, src_channels: int) -> bytes:
    """Resample 16-bit PCM to 16 kHz mono using simple box-filtered interpolation (pure stdlib)."""
    total_samples = len(pcm) // 2
    if total_samples == 0:
        return b""
    raw = struct.unpack(f"<{total_samples}h", pcm[: total_samples * 2])

    if src_channels > 1:
        frames = total_samples // src_channels
        mono = [
            sum(raw[i * src_channels : (i + 1) * src_channels]) / src_channels
            for i in range(frames)
        ]
    else:
        mono = list(raw)

    if src_rate == 16000 or len(mono) <= 1:
        out = [max(-32768, min(32767, int(round(v)))) for v in mono]
        return struct.pack(f"<{len(out)}h", *out)

    # Lightweight 3-tap low-pass [0.25, 0.5, 0.25] before downsampling to suppress aliasing
    if src_rate > 16000 and len(mono) >= 3:
        filtered = [mono[0]] + [
            0.25 * mono[i - 1] + 0.5 * mono[i] + 0.25 * mono[i + 1]
            for i in range(1, len(mono) - 1)
        ] + [mono[-1]]
    else:
        filtered = mono

    dst_len = max(1, int(round(len(filtered) * 16000 / float(src_rate))))
    scale = (len(filtered) - 1) / float(max(1, dst_len - 1))
    out_samples: list[int] = []
    max_idx = len(filtered) - 1
    for j in range(dst_len):
        pos = j * scale
        lo = int(pos)
        hi = min(max_idx, lo + 1)
        frac = pos - lo
        val = filtered[lo] * (1.0 - frac) + filtered[hi] * frac
        out_samples.append(max(-32768, min(32767, int(round(val)))))
    return struct.pack(f"<{len(out_samples)}h", *out_samples)


def normalize_for_cer(text: str) -> str:
    s = unicodedata.normalize("NFKC", text).lower()
    return _RE_CER_STRIP.sub("", s)


def compute_cer(reference: str, hypothesis: str) -> float:
    ref = normalize_for_cer(reference)
    hyp = normalize_for_cer(hypothesis)
    if not ref:
        return 0.0 if not hyp else 1.0
    prev = list(range(len(hyp) + 1))
    for i, rc in enumerate(ref, 1):
        curr = [i]
        for j, hc in enumerate(hyp, 1):
            curr.append(min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + (rc != hc)))
        prev = curr
    return round(prev[-1] / len(ref), 4)


def save_wav(path: Path, pcm: bytes, rate: int, width: int, channels: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        wf.writeframes(pcm)


def load_wav_as_16k_mono(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wf:
        rate = wf.getframerate()
        width = wf.getsampwidth()
        channels = wf.getnchannels()
        frames = wf.readframes(wf.getnframes())
    if width != 2:
        raise ValueError(f"Only 16-bit PCM WAV supported ({path} has width={width})")
    return resample_pcm16_to_16k_mono(frames, rate, channels)


def compare_reports(current: dict[str, Any], previous: dict[str, Any]) -> list[str]:
    """Compare current run against previous JSON report and return human-readable regression alerts."""
    alerts: list[str] = []
    prev_tts = {item["id"]: item for item in previous.get("tts_cases", [])}
    for item in current.get("tts_cases", []):
        cid = item["id"]
        old = prev_tts.get(cid)
        if not old:
            continue
        if old.get("sanity_ok") and not item.get("sanity_ok"):
            alerts.append(f"[REGRESSION] {cid}: TTS sanity turned FAIL ({item.get('warnings')})")
        old_ttfa = float(old.get("ttfa_ms") or 0.0)
        new_ttfa = float(item.get("ttfa_ms") or 0.0)
        if old_ttfa >= 100.0 and new_ttfa > old_ttfa * 1.25 and (new_ttfa - old_ttfa) > 80.0:
            alerts.append(f"[SLOWDOWN] {cid}: TTS TTFA {old_ttfa:.0f}ms -> {new_ttfa:.0f}ms")

        for stt_name in ("kanaria", "haas"):
            new_rt = (item.get("roundtrip") or {}).get(stt_name)
            old_rt = (old.get("roundtrip") or {}).get(stt_name)
            if new_rt and old_rt and "cer" in new_rt and "cer" in old_rt:
                delta_cer = float(new_rt["cer"]) - float(old_rt["cer"])
                if delta_cer > 0.05:
                    alerts.append(
                        f"[CER+{delta_cer:.1%}] {cid} ({stt_name}): "
                        f"{old_rt['cer']:.1%} -> {new_rt['cer']:.1%} "
                        f"({old_rt.get('text')!r} -> {new_rt.get('text')!r})"
                    )
    return alerts


def render_markdown_report(report: dict[str, Any]) -> str:
    lines: list[str] = [
        f"# Local Evaluation Report ({report['timestamp']})",
        "",
        "## Reachable Services",
        "",
    ]
    for name, info in report.get("services", {}).items():
        status = "OK" if info.get("reachable") else "UNREACHABLE"
        lines.append(f"- **{name}** (`{info['host']}:{info['port']}`): {status}")

    lines.extend([
        "",
        "## TTS & Round-trip Results",
        "",
        "| Case | Sanity | Dur(s) | TTFA(ms) | Total(ms) | Kanaria CER / ms | Haas CER / ms |",
        "| :--- | :---: | ---: | ---: | ---: | :--- | :--- |",
    ])
    for item in report.get("tts_cases", []):
        sanity = "OK" if item.get("sanity_ok") else f"WARN: {','.join(item.get('warnings', []))}"
        rt = item.get("roundtrip") or {}
        k = rt.get("kanaria")
        h = rt.get("haas")
        k_str = f"{k['cer']:.1%} ({k['elapsed_ms']:.0f}ms)" if k else "-"
        h_str = f"{h['cer']:.1%} ({h['elapsed_ms']:.0f}ms)" if h else "-"
        lines.append(
            f"| `{item['id']}` | {sanity} | {item['duration_s']:.2f} | "
            f"{item['ttfa_ms']:.0f} | {item['total_ms']:.0f} | {k_str} | {h_str} |"
        )

    if report.get("wav_cases"):
        lines.extend([
            "",
            "## Real WAV STT Evaluation",
            "",
            "| File | Expected | Kanaria | Haas |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for w in report["wav_cases"]:
            k = (w.get("stt") or {}).get("kanaria")
            h = (w.get("stt") or {}).get("haas")
            k_str = f"{k['text']} ({k['elapsed_ms']:.0f}ms)" if k else "-"
            h_str = f"{h['text']} ({h['elapsed_ms']:.0f}ms)" if h else "-"
            lines.append(f"| `{w['file']}` | {w.get('expected', '')} | {k_str} | {h_str} |")

    alerts = report.get("diff_alerts") or []
    lines.extend(["", "## Diff vs Previous Run", ""])
    if alerts:
        for a in alerts:
            lines.append(f"- {a}")
    else:
        lines.append("- No regressions detected (or no previous baseline).")
    lines.append("")
    return "\n".join(lines)


def _parse_host_port(spec: str) -> tuple[str, int]:
    host, _, port_s = spec.rpartition(":")
    if not host:
        return "127.0.0.1", int(port_s)
    return host, int(port_s)


async def run_eval(args: argparse.Namespace) -> int:
    chibi_hp = _parse_host_port(args.chibi)
    kanaria_hp = _parse_host_port(args.kanaria)
    haas_hp = _parse_host_port(args.haas)

    probes = {
        "chibi": await wyoming_describe(*chibi_hp),
        "kanaria": await wyoming_describe(*kanaria_hp),
        "haas": await wyoming_describe(*haas_hp),
    }
    services_summary = {
        "chibi": {"host": chibi_hp[0], "port": chibi_hp[1], "reachable": probes["chibi"] is not None},
        "kanaria": {"host": kanaria_hp[0], "port": kanaria_hp[1], "reachable": probes["kanaria"] is not None},
        "haas": {"host": haas_hp[0], "port": haas_hp[1], "reachable": probes["haas"] is not None},
    }

    if args.require_all and not all(s["reachable"] for s in services_summary.values()):
        print("ERROR: --require-all set, but not all services are reachable:", services_summary, file=sys.stderr)
        return 1

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_root = Path(args.out_dir)
    run_dir = out_root / timestamp
    wavs_dir = run_dir / "wavs"
    run_dir.mkdir(parents=True, exist_ok=True)

    cases_payload = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    cases = cases_payload.get("cases", [])

    tts_results: list[dict[str, Any]] = []
    any_sanity_fail = False

    if services_summary["chibi"]["reachable"]:
        for case in cases:
            cid = case["id"]
            text = case["text"]
            expect_audio = bool(case.get("expect_audio", True))
            do_roundtrip = bool(case.get("roundtrip", False))

            synth = await wyoming_tts_synthesize(
                chibi_hp[0], chibi_hp[1], text, voice=args.voice
            )
            sanity = analyze_pcm16_sanity(
                synth["pcm"],
                synth["rate"],
                synth["channels"],
                text=text,
                expect_audio=expect_audio,
            )
            if not sanity["sanity_ok"]:
                any_sanity_fail = True

            wav_rel = ""
            if synth["pcm"]:
                wav_path = wavs_dir / f"{cid}.wav"
                save_wav(wav_path, synth["pcm"], synth["rate"], synth["width"], synth["channels"])
                wav_rel = str(wav_path.relative_to(run_dir))

            roundtrip: dict[str, Any] = {}
            if do_roundtrip and synth["pcm"]:
                pcm_16k = resample_pcm16_to_16k_mono(synth["pcm"], synth["rate"], synth["channels"])
                for stt_name, hp in (("kanaria", kanaria_hp), ("haas", haas_hp)):
                    if not services_summary[stt_name]["reachable"]:
                        continue
                    stt_res = await wyoming_stt_transcribe(hp[0], hp[1], pcm_16k)
                    roundtrip[stt_name] = {
                        "text": stt_res["text"],
                        "elapsed_ms": stt_res["elapsed_ms"],
                        "cer": compute_cer(text, stt_res["text"]),
                    }

            rtfx = (
                round(sanity["duration_s"] / (synth["total_ms"] / 1000.0), 2)
                if synth["total_ms"] > 0 and sanity["duration_s"] > 0
                else 0.0
            )
            tts_results.append({
                "id": cid,
                "category": case.get("category", ""),
                "text": text,
                "wav": wav_rel,
                "ttfa_ms": synth["ttfa_ms"],
                "total_ms": synth["total_ms"],
                "rtfx": rtfx,
                **sanity,
                "roundtrip": roundtrip,
            })

    wav_results: list[dict[str, Any]] = []
    if args.wav_dir:
        wav_dir = Path(args.wav_dir)
        if wav_dir.is_dir():
            expected_map: dict[str, str] = {}
            manifest = wav_dir / "manifest.jsonl"
            if manifest.is_file():
                for raw in manifest.read_text(encoding="utf-8").splitlines():
                    if raw.strip():
                        row = json.loads(raw)
                        expected_map[str(row["file"])] = str(row.get("expected", ""))
            for wav_file in sorted(wav_dir.glob("*.wav")):
                pcm_16k = load_wav_as_16k_mono(wav_file)
                expected = expected_map.get(wav_file.name, "")
                stt_out: dict[str, Any] = {}
                for stt_name, hp in (("kanaria", kanaria_hp), ("haas", haas_hp)):
                    if not services_summary[stt_name]["reachable"]:
                        continue
                    res = await wyoming_stt_transcribe(hp[0], hp[1], pcm_16k)
                    entry = {"text": res["text"], "elapsed_ms": res["elapsed_ms"]}
                    if expected:
                        entry["cer"] = compute_cer(expected, res["text"])
                    stt_out[stt_name] = entry
                wav_results.append({
                    "file": wav_file.name,
                    "expected": expected,
                    "stt": stt_out,
                })

    report: dict[str, Any] = {
        "timestamp": timestamp,
        "voice": args.voice or "default",
        "services": services_summary,
        "tts_cases": tts_results,
        "wav_cases": wav_results,
        "diff_alerts": [],
    }

    compare_path = Path(args.compare) if args.compare else (out_root / "latest.json")
    if compare_path.is_file():
        try:
            prev = json.loads(compare_path.read_text(encoding="utf-8"))
            report["diff_alerts"] = compare_reports(report, prev)
        except Exception as err:
            report["diff_alerts"] = [f"[WARN] Could not parse previous report {compare_path}: {err}"]

    report_json = run_dir / "report.json"
    report_md = run_dir / "report.md"
    report_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_text = render_markdown_report(report)
    report_md.write_text(md_text, encoding="utf-8")
    (out_root / "latest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(md_text)
    print(f"Saved report -> {report_md} (WAVs in {wavs_dir})")

    if args.strict and (any_sanity_fail or any(a.startswith("[REGRESSION]") for a in report["diff_alerts"])):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chibi", default="127.0.0.1:10200", help="Chibi TTS host:port")
    parser.add_argument("--kanaria", default="127.0.0.1:10300", help="Kanaria STT host:port")
    parser.add_argument("--haas", default="127.0.0.1:10301", help="Haas STT host:port")
    parser.add_argument("--voice", default="", help="Optional TTS voice override (e.g. mio, yamato)")
    parser.add_argument("--cases", default=str(DEFAULT_CASES_PATH), help="Path to eval_cases.json")
    parser.add_argument("--wav-dir", default="", help="Optional folder of real 16-bit WAV clips (e.g. eval_wavs)")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="Output directory (gitignored)")
    parser.add_argument("--compare", default="", help="Optional previous report.json to diff against")
    parser.add_argument("--require-all", action="store_true", help="Exit 1 if any of the 3 services is unreachable")
    parser.add_argument("--strict", action="store_true", help="Exit 1 on any waveform sanity failure or regression")
    args = parser.parse_args(argv)
    return asyncio.run(run_eval(args))


if __name__ == "__main__":
    raise SystemExit(main())
