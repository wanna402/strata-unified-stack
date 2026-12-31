#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视频理解预处理管线：把视频拆成「关键帧图片 + 语音转写 + 字幕」，再交给本地 Strata 网关上的视觉模型理解。

用法示例：
    python tools/video_understand.py demo.mp4
    python tools/video_understand.py demo.mp4 -q "视频里的秘密数字是多少？出现在第几秒？"
    python tools/video_understand.py demo.mp4 --profile muse-glimmer --frames 8
    python tools/video_understand.py demo.mp4 --dry-run          # 只抽帧/转写，不调用模型
    python tools/video_understand.py demo.mp4 --no-audio         # 跳过语音转写
    python tools/video_understand.py demo.mp4 --start 10 --end 30

依赖：
    - ffmpeg / ffprobe（必需，本机已通过 winget 安装）
    - faster-whisper（可选；未安装或转写失败时自动退化为仅画面理解）
    - 本地 Strata 网关（默认 http://127.0.0.1:8081，可用 --gateway 修改）
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

if sys.platform == "win32":
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

PROFILES = {
    "qwen4": "qwen4",
    "muse-glimmer": "muse-glimmer",
}
DEFAULT_QUESTION = "请完整描述这段视频的内容：画面里发生了什么，按时间顺序说明关键变化，并结合语音转写概括主要信息。"
MAX_FRAMES = 24


def log(msg: str) -> None:
    print(f"[video] {msg}", file=sys.stderr, flush=True)


def die(msg: str, code: int = 1):
    print(f"[video] 错误：{msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def _candidate_bins(name: str):
    yield name
    local = os.environ.get("LOCALAPPDATA") or ""
    if local:
        yield os.path.join(local, "Microsoft", "WinGet", "Links", name + ".exe")
    for base in (r"C:\ffmpeg\bin", r"C:\Program Files\ffmpeg\bin"):
        yield os.path.join(base, name + ".exe")


def find_tool(name: str) -> str | None:
    for cand in _candidate_bins(name):
        if os.path.isabs(cand):
            if os.path.isfile(cand):
                return cand
        else:
            p = shutil.which(cand)
            if p:
                return p
    return None


def run_cmd(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


def probe_video(ffprobe: str, video: str) -> dict:
    cp = run_cmd([ffprobe, "-v", "error", "-show_entries",
                  "format=duration,size",
                  "-show_entries", "stream=index,codec_type,codec_name,width,height",
                  "-of", "json", video], timeout=60)
    if cp.returncode != 0:
        raise RuntimeError(f"ffprobe 读取失败：{(cp.stderr or '').strip()[:300]}")
    data = json.loads(cp.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not vstream:
        raise RuntimeError("文件里没有视频流")
    duration = 0.0
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        raise RuntimeError("无法获取视频时长")
    return {
        "duration": duration,
        "size": int(fmt.get("size") or 0),
        "width": int(vstream.get("width") or 0),
        "height": int(vstream.get("height") or 0),
        "video_codec": vstream.get("codec_name") or "",
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "has_subtitle": any(s.get("codec_type") == "subtitle" for s in streams),
    }


def make_timestamps(start: float, end: float, count: int) -> list[float]:
    dur = max(0.0, end - start)
    if count <= 0:
        return []
    if dur <= 0:
        return [start]
    # 均匀取帧，端点内缩半个步长，避免首尾黑帧/越界
    step = dur / count
    return [round(start + (i + 0.5) * step, 3) for i in range(count)]


def extract_frames(ffmpeg: str, video: str, workdir: str, start: float, end: float,
                   count: int, max_width: int) -> list[dict]:
    frames_dir = os.path.join(workdir, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    vf = f"scale='min({int(max_width)},iw)':-2:flags=lanczos"
    timestamps = make_timestamps(start, end, count)
    frames = []
    seen_hashes = {}
    for idx, ts in enumerate(timestamps, 1):
        out = os.path.join(frames_dir, f"frame_{idx:02d}_{ts:.2f}s.jpg")
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
               "-ss", f"{ts:.3f}", "-i", video, "-frames:v", "1", "-vf", vf,
               "-q:v", "3", out]
        cp = run_cmd(cmd, timeout=120)
        if cp.returncode != 0 or not os.path.isfile(out) or os.path.getsize(out) == 0:
            err = (cp.stderr or "").strip().splitlines()
            log(f"第 {idx} 帧 @{ts:.2f}s 抽取失败，跳过：{err[-1] if err else '未知错误'}")
            continue
        with open(out, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        if digest in seen_hashes:
            # 内容完全相同的帧只保留第一次出现，节省视觉 token
            os.remove(out)
            log(f"第 {idx} 帧 @{ts:.2f}s 与 @{seen_hashes[digest]:.2f}s 画面完全相同，已去重")
            continue
        seen_hashes[digest] = ts
        frames.append({"index": len(frames) + 1, "ts": ts, "path": out,
                       "size": os.path.getsize(out)})
    log(f"抽取关键帧：{len(frames)}/{len(timestamps)} 张（区间 {start:.2f}s ~ {end:.2f}s）")
    return frames


def extract_audio(ffmpeg: str, video: str, workdir: str, start: float, end: float) -> str | None:
    wav = os.path.join(workdir, "audio_16k.wav")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", video,
           "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav]
    cp = run_cmd(cmd, timeout=300)
    if cp.returncode != 0 or not os.path.isfile(wav) or os.path.getsize(wav) <= 128:
        err = (cp.stderr or "").strip().splitlines()
        log(f"音频抽取失败，跳过：{err[-1] if err else '无音轨'}")
        return None
    return wav


def parse_srt(srt_text: str, limit: int = 200) -> list[dict]:
    segs = []
    blocks = re.split(r"\r?\n\r?\n+", srt_text.replace("\r\n", "\n"))
    ts_re = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[.,](\d{3})")
    for blk in blocks:
        lines = [ln.strip() for ln in blk.split("\n") if ln.strip()]
        if not lines:
            continue
        m = None
        ts_idx = -1
        for i, ln in enumerate(lines[:2]):
            m = ts_re.search(ln)
            if m:
                ts_idx = i
                break
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(x) for x in m.groups())
        st = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
        en = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
        text = " ".join(lines[ts_idx + 1:])
        text = re.sub(r"<[^>]+>", "", text).strip()
        if text:
            segs.append({"start": st, "end": en, "text": text})
            if len(segs) >= limit:
                break
    return segs


def extract_subtitles(ffmpeg: str, video: str, workdir: str, start: float, end: float) -> list[dict]:
    srt = os.path.join(workdir, "subtitles.srt")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", video,
           "-map", "0:s:0", "-f", "srt", srt]
    cp = run_cmd(cmd, timeout=120)
    if cp.returncode != 0 or not os.path.isfile(srt) or os.path.getsize(srt) == 0:
        return []
    try:
        text = open(srt, "r", encoding="utf-8", errors="replace").read()
    except OSError:
        return []
    segs = parse_srt(text)
    if not segs:
        return []
    # 按所选区间裁剪（若用户截取了片段）
    if start > 0 or end < 1e9:
        segs = [s for s in segs if s["end"] >= start and s["start"] <= end]
        for s in segs:
            s["start"] = max(0.0, s["start"] - start)
            s["end"] = max(0.0, s["end"] - start)
    log(f"内嵌字幕：{len(segs)} 条")
    return segs


def transcribe_audio(wav: str, model_name: str, device: str, language: str | None,
                     start_offset: float, workdir: str) -> list[dict]:
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except Exception as e:  # noqa: BLE001
        log(f"未安装 faster-whisper，跳过语音转写（{type(e).__name__}: {e}）")
        return []
    compute_type = "float16" if device == "cuda" else "int8"
    # 模型缓存放在固定共享目录，避免每个视频的工作目录各自重复下载
    cache_dir = os.path.join(tempfile.gettempdir(), "strata_video_understand", "_whisper_models")
    os.makedirs(cache_dir, exist_ok=True)
    try:
        t0 = time.time()
        log(f"加载 Whisper 模型 {model_name}（device={device}, compute={compute_type}）...")
        model = WhisperModel(model_name, device=device, compute_type=compute_type,
                             download_root=cache_dir)
        segments, info = model.transcribe(wav, language=language, vad_filter=True,
                                           beam_size=5, condition_on_previous_text=False)
        out = []
        for seg in segments:
            text = (seg.text or "").strip()
            if text:
                out.append({
                    "start": round(start_offset + float(seg.start), 2),
                    "end": round(start_offset + float(seg.end), 2),
                    "text": text,
                })
        log(f"语音转写完成：{len(out)} 段，语言={getattr(info, 'language', '?')}，"
            f"耗时 {time.time() - t0:.1f}s")
        return out
    except Exception as e:  # noqa: BLE001
        log(f"语音转写失败，退化为仅画面理解：{type(e).__name__}: {e}")
        if "download" in str(e).lower() or "connection" in str(e).lower() or "http" in str(e).lower():
            log("提示：若 HuggingFace 无法访问，可先设置环境变量 HF_ENDPOINT=https://hf-mirror.com 再重试")
        return []


def encode_images(frames: list[dict]) -> list[dict]:
    out = []
    for fr in frames:
        with open(fr["path"], "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        out.append({**fr, "data_url": f"data:image/jpeg;base64,{b64}"})
    return out


def fmt_ts(sec: float) -> str:
    m = int(sec // 60)
    s = sec - m * 60
    if m:
        return f"{m}分{s:04.1f}秒"
    return f"{s:.1f}秒"


def build_messages(frames: list[dict], transcript: list[dict], subtitles: list[dict],
                   question: str, info: dict, start: float, end: float) -> list[dict]:
    duration = end - start
    lines = [
        "你收到的是一段视频的预处理材料：带时间戳的关键帧图片、可选的语音转写文字、以及可选的内嵌字幕。",
        "请严格依据这些材料回答，不要把猜测当成事实；信息不足时请直接说明。",
        f"视频信息：时长 {duration:.1f} 秒（截取区间 {start:.1f}s ~ {end:.1f}s），"
        f"分辨率 {info['width']}x{info['height']}，音轨：{'有' if info['has_audio'] else '无'}，"
        f"共 {len(frames)} 张关键帧。",
    ]
    content: list[dict] = [{"type": "text", "text": "\n".join(lines)}]
    for fr in frames:
        content.append({"type": "text", "text": f"【画面帧 {fr['index']} @ {fmt_ts(fr['ts'])}】"})
        content.append({"type": "image_url", "image_url": {"url": fr["data_url"]}})
    if subtitles:
        st_lines = [f"[{s['start']:.1f}s-{s['end']:.1f}s] {s['text']}" for s in subtitles]
        content.append({"type": "text",
                        "text": "【内嵌字幕】\n" + "\n".join(st_lines)[:12000]})
    if transcript:
        tr_lines = [f"[{s['start']:.1f}s-{s['end']:.1f}s] {s['text']}" for s in transcript]
        content.append({"type": "text",
                        "text": "【语音转写（含时间戳，可能有识别误差）】\n" + "\n".join(tr_lines)[:12000]})
    elif info["has_audio"]:
        content.append({"type": "text", "text": "【语音转写】无（未启用或识别失败），仅凭画面作答。"})
    content.append({"type": "text", "text": f"【用户问题】{question}"})
    system = ("你是一个视频理解助手。你会收到视频的关键帧图片及其时间戳、语音转写和字幕，"
              "需要结合画面与文字按时间顺序分析，并准确回答用户问题。")
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": content},
    ]


def html_to_text(html: str) -> str:
    if "<" not in html:
        return html
    text = re.sub(r"(?is)<(script|style).*?</\1>", "", html)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    import html as _html
    return _html.unescape(text).strip()


def call_gateway(gateway: str, api_key: str, model: str, messages: list[dict],
                 max_tokens: int, temperature: float, timeout: int) -> dict:
    url = gateway.rstrip("/") + "/v1/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "temperature": float(temperature),
        "stream": False,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "strata-video-understand/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:800]
        except Exception:
            pass
        raise RuntimeError(f"网关返回 HTTP {e.code}：{detail or e.reason}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接网关 {url}：{e.reason}（请确认 start_strata.bat 已启动）")
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"网关响应不是合法 JSON：{str(e)[:200]}")
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"网关响应没有 choices：{json.dumps(data, ensure_ascii=False)[:500]}")
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    content = html_to_text(str(content or ""))
    return {
        "content": content,
        "finish_reason": choices[0].get("finish_reason"),
        "usage": data.get("usage") or {},
        "model": data.get("model") or model,
    }


def save_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="视频理解预处理管线：ffmpeg 抽帧 + faster-whisper 语音转写 -> 本地 Strata 视觉模型。")
    ap.add_argument("video", help="本地视频文件路径（mp4/mkv/mov/webm 等）")
    ap.add_argument("-q", "--question", default=DEFAULT_QUESTION, help="针对视频的问题")
    ap.add_argument("--profile", choices=sorted(PROFILES), default="qwen4",
                    help="使用哪个模型：qwen4 或 muse-glimmer（默认 qwen4）")
    ap.add_argument("--model", default="", help="直接指定网关模型名/别名，覆盖 --profile")
    ap.add_argument("--gateway", default="http://127.0.0.1:8081", help="本地 Strata 网关地址")
    ap.add_argument("--api-key", default=os.environ.get("STRATA_API_KEY", ""),
                    help="API Key（本机访问可留空，也可用环境变量 STRATA_API_KEY）")
    ap.add_argument("--frames", type=int, default=8,
                    help=f"抽帧数量（默认 8，范围 1~{MAX_FRAMES}）")
    ap.add_argument("--max-width", type=int, default=1280, help="抽帧后图片最大宽度（默认 1280）")
    ap.add_argument("--start", type=float, default=0.0, help="起始时间（秒，默认 0）")
    ap.add_argument("--end", type=float, default=0.0,
                    help="结束时间（秒，默认 0 表示视频结尾）")
    ap.add_argument("--no-audio", action="store_true", help="跳过语音转写")
    ap.add_argument("--asr-model", default="small",
                    help="faster-whisper 模型名或本地路径（默认 small；可选 tiny/base/small/medium/large-v3 等）")
    ap.add_argument("--asr-device", choices=["cpu", "cuda"], default="cpu",
                    help="语音转写设备（默认 cpu，使用 int8 量化）")
    ap.add_argument("--language", default="", help="语音语言代码（如 zh/en，默认自动检测）")
    ap.add_argument("--max-tokens", type=int, default=2048, help="模型最大输出 token（默认 2048）")
    ap.add_argument("--temperature", type=float, default=0.2, help="采样温度（默认 0.2）")
    ap.add_argument("--timeout", type=int, default=900, help="网关请求超时秒数（默认 900）")
    ap.add_argument("--workdir", default="", help="中间产物目录（默认临时目录下按视频命名）")
    ap.add_argument("--dry-run", action="store_true", help="只做抽帧和转写，不调用模型")
    ap.add_argument("--out", default="", help="把最终问答结果另存为 Markdown/文本文件")
    args = ap.parse_args()

    video = os.path.abspath(args.video)
    if not os.path.isfile(video):
        die(f"视频文件不存在：{video}")
    ffmpeg = find_tool("ffmpeg")
    ffprobe = find_tool("ffprobe")
    if not ffmpeg or not ffprobe:
        die("找不到 ffmpeg/ffprobe，请先安装并加入 PATH（winget install Gyan.FFmpeg）")

    frames_n = max(1, min(MAX_FRAMES, int(args.frames)))
    try:
        info = probe_video(ffprobe, video)
    except Exception as e:  # noqa: BLE001
        die(str(e))
    duration = info["duration"]
    start = max(0.0, float(args.start))
    end = float(args.end) if args.end and args.end > 0 else duration
    end = min(end, duration)
    if end <= start:
        die(f"截取区间无效：start={start} end={end} duration={duration}")
    clip_len = end - start
    if args.frames == 8 and clip_len < 10:
        # 默认 8 帧时，短视频自动降低帧数，避免重复画面与 token 浪费（显式 --frames 不干预）
        auto_n = max(2, min(frames_n, int(round(clip_len * 1.2)) + 1))
        if auto_n < frames_n:
            log(f"视频仅 {clip_len:.1f}s，自动将抽帧数从 {frames_n} 调整为 {auto_n}（可用 --frames 指定）")
            frames_n = auto_n

    stem = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "_", os.path.splitext(os.path.basename(video))[0])[:40] or "video"
    tag = hashlib.sha1((video + f"|{start}|{end}|{frames_n}").encode("utf-8")).hexdigest()[:8]
    workdir = os.path.abspath(args.workdir) if args.workdir else os.path.join(
        tempfile.gettempdir(), "strata_video_understand", f"{stem}_{tag}")
    os.makedirs(workdir, exist_ok=True)
    log(f"视频：{video}")
    log(f"元信息：{duration:.2f}s, {info['width']}x{info['height']}, "
        f"音轨={'有' if info['has_audio'] else '无'}, 字幕={'有' if info['has_subtitle'] else '无'}, "
        f"大小={info['size'] / 1048576:.2f} MiB")
    log(f"中间产物目录：{workdir}")

    frames = extract_frames(ffmpeg, video, workdir, start, end, frames_n, int(args.max_width))
    if not frames:
        die("未能抽取到任何关键帧")
    subtitles = extract_subtitles(ffmpeg, video, workdir, start, end) if info["has_subtitle"] else []
    transcript: list[dict] = []
    if info["has_audio"] and not args.no_audio:
        wav = extract_audio(ffmpeg, video, workdir, start, end)
        if wav:
            transcript = transcribe_audio(wav, args.asr_model, args.asr_device,
                                          args.language or None, start, workdir)
    elif not info["has_audio"]:
        log("视频没有音轨，仅做画面理解")

    frames = encode_images(frames)
    messages = build_messages(frames, transcript, subtitles, args.question, info, start, end)
    model = args.model or PROFILES[args.profile]
    meta = {
        "video": video,
        "duration": duration,
        "clip": [start, end],
        "resolution": [info["width"], info["height"]],
        "frames": [{"index": f["index"], "ts": f["ts"], "size": f["size"], "path": f["path"]} for f in frames],
        "transcript": transcript,
        "subtitles": subtitles,
        "question": args.question,
        "model": model,
        "gateway": args.gateway,
    }
    save_json(os.path.join(workdir, "meta.json"), meta)
    # 保存纯文本版 prompt，便于排查
    prompt_lines = [m["content"] if isinstance(m["content"], str) else
                    "\n".join(p.get("text", "[image]") if p.get("type") == "text" else "[image]"
                              for p in m["content"])
                    for m in messages]
    with open(os.path.join(workdir, "prompt.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n\n".join(prompt_lines))

    if args.dry_run:
        log("dry-run：已生成抽帧、转写和 prompt，不调用模型")
        print(json.dumps({
            "workdir": workdir, "frames": len(frames),
            "transcript_segments": len(transcript), "subtitles": len(subtitles),
            "model": model, "prompt_file": os.path.join(workdir, "prompt.txt"),
        }, ensure_ascii=False, indent=2))
        return 0

    log(f"调用本地网关 {args.gateway}，模型={model}，图片 {len(frames)} 张 ...")
    t0 = time.time()
    try:
        resp = call_gateway(args.gateway, args.api_key, model, messages,
                            args.max_tokens, args.temperature, args.timeout)
    except Exception as e:  # noqa: BLE001
        die(str(e))
    elapsed = time.time() - t0
    answer = resp["content"]
    usage = resp.get("usage") or {}
    log(f"完成：耗时 {elapsed:.1f}s，finish_reason={resp.get('finish_reason')}，"
        f"usage={json.dumps(usage, ensure_ascii=False)}")

    report = (
        f"# 视频理解结果\n\n"
        f"- 视频：`{video}`\n"
        f"- 截取区间：{start:.2f}s ~ {end:.2f}s（原长 {duration:.2f}s）\n"
        f"- 模型：`{model}`\n"
        f"- 关键帧：{len(frames)} 张；语音转写：{len(transcript)} 段；字幕：{len(subtitles)} 条\n"
        f"- 问题：{args.question}\n\n"
        f"## 回答\n\n{answer}\n"
    )
    with open(os.path.join(workdir, "result.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(report)
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as f:
            f.write(report)
    result_data = {**meta, "answer": answer, "usage": usage, "elapsed_s": round(elapsed, 2),
                   "finish_reason": resp.get("finish_reason"), "workdir": workdir}
    save_json(os.path.join(workdir, "result.json"), result_data)
    print(answer)
    print(f"\n[artifacts] {workdir}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
