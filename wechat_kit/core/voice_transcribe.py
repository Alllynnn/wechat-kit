"""微信语音离线转文字引擎（SILK v3 -> PCM -> faster-whisper-large-v3-turbo，零 API 依赖）。"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional

_MODEL_LOCK = threading.Lock()
_CACHED_MODEL: Any = None
_DEFAULT_MODEL_ID = "deepdml/faster-whisper-large-v3-turbo-ct2"
_DEFAULT_PROMPT = "以下是普通话或方言的微信语音消息，请使用简体中文和自然标点准确转写。"


def _get_whisper_model(model_id: str = _DEFAULT_MODEL_ID) -> Any:
    global _CACHED_MODEL
    if _CACHED_MODEL is not None:
        return _CACHED_MODEL
    with _MODEL_LOCK:
        if _CACHED_MODEL is not None:
            return _CACHED_MODEL
        from faster_whisper import WhisperModel  # type: ignore

        _CACHED_MODEL = WhisperModel(
            model_id,
            device="cpu",
            compute_type="int8",
            local_files_only=True,
        )
        return _CACHED_MODEL


def is_silk_file(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            head = f.read(16)
        return b"#!SILK_V3" in head
    except OSError:
        return False


def decode_audio_to_pcm16k(audio_path: str) -> bytes:
    """将 SILK v3 / WAV / MP3 / M4A / AMR 等音频统一解码为 16kHz 单声道 s16le PCM 字节。"""
    src = os.path.abspath(os.path.expanduser(audio_path))
    if not os.path.isfile(src):
        raise FileNotFoundError(f"音频文件不存在: {src}")

    with tempfile.TemporaryDirectory(prefix="wx-asr-") as tmp:
        tmp_dir = Path(tmp)
        if is_silk_file(src):
            import pilk  # type: ignore

            raw_pcm = tmp_dir / "silk24k.pcm"
            # pilk.decode 输出 24kHz 单声道 s16le PCM
            pilk.decode(src, str(raw_pcm), pcm_rate=24000)
            out_pcm = tmp_dir / "out16k.pcm"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "s16le",
                    "-ar",
                    "24000",
                    "-ac",
                    "1",
                    "-i",
                    str(raw_pcm),
                    "-f",
                    "s16le",
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    str(out_pcm),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            return out_pcm.read_bytes()

        out_pcm = tmp_dir / "out16k.pcm"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                src,
                "-f",
                "s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(out_pcm),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        return out_pcm.read_bytes()


def transcribe_audio_file(
    audio_path: str,
    *,
    language: str = "zh",
    model_id: str = _DEFAULT_MODEL_ID,
) -> Dict[str, Any]:
    """离线转写单个微信语音或音频文件，返回 {ok, text, duration_secs, language, path}。"""
    import numpy as np  # type: ignore

    pcm_bytes = decode_audio_to_pcm16k(audio_path)
    if len(pcm_bytes) < 640:
        return {
            "ok": True,
            "text": "",
            "duration_secs": round(len(pcm_bytes) / 32000.0, 2),
            "language": language,
            "path": os.path.abspath(audio_path),
        }

    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    model = _get_whisper_model(model_id)
    segments, info = model.transcribe(
        samples,
        language=language or None,
        beam_size=1,
        vad_filter=True,
        initial_prompt=_DEFAULT_PROMPT if (language or "zh").startswith("zh") else None,
    )
    text = "".join(seg.text for seg in segments).strip()
    return {
        "ok": True,
        "text": text,
        "duration_secs": round(float(getattr(info, "duration", len(samples) / 16000.0)), 2),
        "language": str(getattr(info, "language", language or "zh")),
        "path": os.path.abspath(audio_path),
    }


def transcribe_wechat_voice_message(
    app: Any,
    message_id: str,
    *,
    language: str = "zh",
    bridge_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """按微信 message_id 拉取语音并离线转写为文字。"""
    mid = str(message_id or "").strip()
    if not mid:
        return {"ok": False, "error": "empty_message_id"}

    audio_path = ""
    client = bridge_client or getattr(app, "bridge", None)
    if client is not None:
        try:
            resp = client.fetch_voice(mid)
            if isinstance(resp, dict):
                cand = (
                    resp.get("path")
                    or resp.get("file_path")
                    or resp.get("silk_path")
                    or (resp.get("data") or {}).get("path")
                    or (resp.get("data") or {}).get("file_path")
                )
                if cand and os.path.isfile(str(cand)):
                    audio_path = str(cand)
        except Exception:
            audio_path = ""

    if not audio_path and app is not None:
        try:
            from .media_receiver import fetch_wechat_file

            res = fetch_wechat_file(app, message_id=mid, kind="voice")
            if res.get("ok") and res.get("path") and os.path.isfile(str(res["path"])):
                audio_path = str(res["path"])
        except Exception:
            audio_path = ""

    if not audio_path:
        return {"ok": False, "message_id": mid, "error": "voice_file_not_found"}

    try:
        out = transcribe_audio_file(audio_path, language=language)
        out["message_id"] = mid
        return out
    except Exception as exc:
        return {"ok": False, "message_id": mid, "path": audio_path, "error": str(exc)}
