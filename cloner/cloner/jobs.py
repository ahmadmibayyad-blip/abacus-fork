"""Job store + the clone pipeline. One worker thread runs jobs in order (HyperFrames
renders one at a time per machine anyway)."""
from __future__ import annotations

import json
import queue
import shutil
import threading
import time
import traceback
import uuid
from pathlib import Path

from PIL import Image

from concurrent.futures import ThreadPoolExecutor
import math

from . import ai, builder, compose, config, gen, imagetext, media, sources, voice
from .config import JOBS_DIR

LANGUAGES = {
    "Danish": "da", "Swedish": "sv", "Norwegian": "no", "Finnish": "fi", "German": "de",
    "Dutch": "nl", "English": "en", "French": "fr", "Spanish": "es", "Italian": "it",
    "Portuguese": "pt", "Polish": "pl",
}

_lock = threading.RLock()
_q: "queue.Queue[tuple]" = queue.Queue()


# ---------- persistence ----------

def job_dir(job_id: str) -> Path:
    return JOBS_DIR / job_id


def load(job_id: str) -> dict:
    with _lock:
        return json.loads((job_dir(job_id) / "job.json").read_text(encoding="utf-8"))


def save(job: dict) -> None:
    with _lock:
        p = job_dir(job["id"]) / "job.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)


def update(job_id: str, fn) -> dict:
    with _lock:
        job = load(job_id)
        fn(job)
        job["updated"] = time.time()
        save(job)
        return job


def set_ad(job_id: str, idx: int, **kw) -> None:
    update(job_id, lambda j: j["ads"][idx].update(kw))


def list_jobs() -> list[dict]:
    out = []
    for d in sorted(JOBS_DIR.iterdir(), reverse=True):
        f = d / "job.json"
        if f.exists():
            j = json.loads(f.read_text(encoding="utf-8"))
            out.append({k: j.get(k) for k in ("id", "created", "status", "error", "input")} |
                       {"ads": len(j.get("ads", [])), "done": sum(a.get("status") == "done" for a in j.get("ads", []))})
    out.sort(key=lambda j: j["created"], reverse=True)
    return out


def delete(job_id: str) -> None:
    shutil.rmtree(job_dir(job_id), ignore_errors=True)


# ---------- creation ----------

def _new(opts: dict, ads: list[dict] | None = None) -> dict:
    job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    job_dir(job_id).mkdir(parents=True)
    opts["lang_code"] = LANGUAGES.get(opts.get("language", "Danish"), "da")
    job = {"id": job_id, "created": time.time(), "updated": time.time(), "status": "queued",
           "step": "Waiting", "error": None, "input": opts, "ads": ads or []}
    save(job)
    return job


def create_from_library(opts: dict) -> dict:
    job = _new(opts)
    _q.put(("library", job["id"]))
    return job


def create_from_uploads(opts: dict, files: list[tuple[str, bytes]]) -> dict:
    job = _new(opts)
    ads = []
    for i, (name, data) in enumerate(files):
        ext = Path(name).suffix.lower() or ".bin"
        d = job_dir(job["id"]) / f"ad{i + 1}"
        d.mkdir()
        p = d / f"source{ext}"
        p.write_bytes(data)
        kind = "video" if ext in (".mp4", ".mov", ".webm", ".m4v") else "image"
        ads.append(_ad_record(i, {"ad_id": name, "kind": kind, "media_url": None, "page_name": "",
                                  "copy": {"primary_text": "", "headline": "", "description": "", "cta": ""},
                                  "library_url": ""}, source=f"ad{i + 1}/source{ext}"))
    update(job["id"], lambda j: j.update(ads=ads))
    _q.put(("process", job["id"]))
    return load(job["id"])


def create_regen(opts: dict, photos: list[tuple[str, bytes]], ad_files: list[tuple[str, bytes]]) -> dict:
    """Clone ads the clean way: every competitor ad (Ad Library links or uploaded files) is only the
    REFERENCE for a brand-new ad made with the prompt system. No original footage is reused, so nothing
    has to be blurred or covered."""
    opts.update(mode="generate", regen=True)
    job = _new(opts)
    root = job_dir(job["id"])
    pd = root / "product"
    pd.mkdir(parents=True)
    n = 0
    for name, data in photos:
        ext = Path(name).suffix.lower()
        if ext in IMAGE_EXT and n < 4:
            n += 1
            (pd / f"photo_{n:02d}{ext}").write_bytes(data)
    if not ad_files:
        _q.put(("library", job["id"]))
        return job
    ads = []
    for i, (name, data) in enumerate(ad_files):
        ext = Path(name).suffix.lower() or ".bin"
        d = root / f"ad{i + 1}"
        d.mkdir()
        (d / f"source{ext}").write_bytes(data)
        rec = _ad_record(i, {"ad_id": name, "kind": "video" if ext in builder.VIDEO_EXT else "image", "media_url": None,
                             "page_name": "", "library_url": "",
                             "copy": {"primary_text": "", "headline": "", "description": "", "cta": ""}},
                         source=f"ad{i + 1}/source{ext}")
        rec.update(mode="generate", shots=[], scripts=[])
        if ext not in builder.VIDEO_EXT and ext not in IMAGE_EXT:
            rec.update(status="error", error="Not a video or image file.")
        ads.append(rec)
    update(job["id"], lambda j: j.update(ads=ads))
    _q.put(("process", job["id"]))
    return load(job["id"])


def _photos(job_id: str, i: int) -> list[Path]:
    """The seller's product photos; without any, frames taken from this ad's reference."""
    root = job_dir(job_id)
    return sorted((root / "product").glob("photo_*")) or sorted((root / f"ad{i + 1}" / "refphotos").glob("photo_*"))


def _photo_urls(job_id: str, i: int, photos: list[Path]) -> list[str]:
    own = not sorted((job_dir(job_id) / "product").glob("photo_*"))      # per-ad reference frames
    j = load(job_id)
    cached = j["ads"][i].get("product_urls") if own else j.get("product_urls")
    if cached:
        return cached
    urls = [gen.hf_upload(x) for x in photos]
    if own:
        set_ad(job_id, i, product_urls=urls)
    else:
        update(job_id, lambda jj: jj.update(product_urls=urls))
    return urls


def _product(opts: dict, brief: dict) -> str:
    return (opts.get("product") or "").strip() or brief.get("product", "")


def create_build(opts: dict, files: list[tuple[str, bytes]]) -> dict:
    """One ad built from the user's own product videos."""
    opts["mode"] = "build"
    job = _new(opts)
    d = job_dir(job["id"]) / "ad1" / "footage"
    d.mkdir(parents=True)
    names = []
    for n, (name, data) in enumerate(files):
        ext = Path(name).suffix.lower()
        if ext not in builder.VIDEO_EXT:
            continue
        fn = f"video_{n + 1:02d}{ext}"
        (d / fn).write_bytes(data)
        names.append(fn)
    rec = _ad_record(0, {"ad_id": "My clips", "kind": "video", "media_url": None, "page_name": "", "library_url": "",
                         "copy": {"primary_text": "", "headline": "", "description": "", "cta": ""}})
    rec.update(mode="build", footage=names, clips=[], scripts=[])
    if not names:
        rec.update(status="error", error="No video files were uploaded (mp4, mov, webm, m4v, mkv).")
    update(job["id"], lambda j: j.update(ads=[rec]))
    _q.put(("process", job["id"]))
    return load(job["id"])


IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")


def create_generate(opts: dict, files: list[tuple[str, bytes]], n_ads: int = 1,
                    reference: tuple[str, bytes] | None = None) -> dict:
    """Ads with newly generated footage (Gemini/Higgsfield images, Higgsfield video) of the seller's product."""
    opts["mode"] = "generate"
    job = _new(opts)
    pd = job_dir(job["id"]) / "product"
    pd.mkdir(parents=True)
    if reference and reference[1]:
        rd = job_dir(job["id"]) / "reference"
        rd.mkdir()
        ext = Path(reference[0]).suffix.lower()
        if ext in builder.VIDEO_EXT or ext in IMAGE_EXT:
            (rd / f"source{ext}").write_bytes(reference[1])
    n = 0
    for name, data in files:
        ext = Path(name).suffix.lower()
        if ext in IMAGE_EXT and n < 4:
            n += 1
            (pd / f"photo_{n:02d}{ext}").write_bytes(data)
    ads = []
    for k in range(max(1, min(n_ads, 5))):
        rec = _ad_record(k, {"ad_id": f"Variation {k + 1}", "kind": "video", "media_url": None, "page_name": "",
                             "library_url": "", "copy": {"primary_text": "", "headline": "", "description": "", "cta": ""}})
        rec.update(mode="generate", shots=[], scripts=[])
        if not n:
            rec.update(status="error", error="Upload at least one product photo (jpg, png or webp).")
        ads.append(rec)
    update(job["id"], lambda j: j.update(ads=ads))
    _q.put(("process", job["id"]))
    return load(job["id"])


MAX_ADS = 20


def _placeholder(ad_id: str, link: str) -> dict:
    return {"ad_id": ad_id, "kind": "unknown", "media_url": None, "page_name": "", "library_url": link,
            "copy": {"primary_text": "", "headline": "", "description": "", "cta": ""}}


def _ad_record(i: int, ad: dict, source: str | None = None) -> dict:
    return {"idx": i, "ad_id": ad["ad_id"], "kind": ad["kind"], "page_name": ad.get("page_name", ""),
            "library_url": ad.get("library_url", ""), "media_url": ad.get("media_url"),
            "src_copy": ad["copy"], "source": source, "thumb": None, "status": "queued", "step": "Waiting",
            "progress": 0, "error": None, "plan": None, "output": None, "ad_copy": None, "changes": []}


def queue_rerender(job_id: str, idx: int, payload: dict) -> None:
    def fn(j):
        a = j["ads"][idx]
        if not a.get("source") and a.get("mode") not in ("build", "generate"):
            raise ValueError("This ad has no downloaded media to re-render.")
        p = payload if a.get("plan") else {}
        if a.get("mode") == "generate" and a.get("shots"):
            for k, text in (p.get("shot_prompts") or {}).items():
                k = int(k)
                if 0 <= k < len(a["shots"]) and text.strip() and text.strip() != a["shots"][k]["image_prompt"]:
                    a["shots"][k].update(image_prompt=text.strip(), image=None, clip=None)
            for k in p.get("regen_shots") or []:
                if 0 <= int(k) < len(a["shots"]):
                    a["shots"][int(k)].update(image=None, clip=None)
        if a.get("mode") == "generate" and a["kind"] == "image" and a.get("plan"):
            ov = p.get("overlay") or {}
            for key in ("headline", "subline", "cta"):
                if key in ov:
                    a["plan"][key] = str(ov[key])
            if ov.get("text_position") in ("top", "bottom"):
                a["plan"]["text_position"] = ov["text_position"]
            if ov.get("image_prompt") and ov["image_prompt"].strip() != a["plan"]["image_prompt"]:
                a["plan"]["image_prompt"] = ov["image_prompt"].strip()
                a["base_image"] = None
            if p.get("regen_shots"):
                a["base_image"] = None
        if a.get("mode") in ("build", "generate") and a.get("plan"):
            a["new_script"] = bool(p.get("new_script"))
            changed = "voiceover" in p and p["voiceover"].strip() != (a["plan"].get("voiceover") or "").strip()
            a["redo_voice"] = bool(a["new_script"] or p.get("new_take") or changed)
            if p.get("caption_style") in ("bold_upper", "clean", "none"):
                a["plan"]["captions"]["style"] = p["caption_style"]
            ids = {c["id"] for c in a.get("clips") or []}
            for beat, clip in (p.get("swaps") or {}).items():
                if int(clip) in ids:
                    a.setdefault("swaps", {})[str(int(beat))] = int(clip)
        if a["kind"] == "video" and "voiceover" in p:
            a["plan"]["voiceover"] = p["voiceover"]
            if "end_card_lines" in p:
                a["plan"]["end_card_lines"] = p["end_card_lines"]
            if "end_card_cta" in p:
                a["plan"]["end_card_cta"] = p["end_card_cta"]
        if a["kind"] == "image" and "blocks" in p:
            a["plan"]["blocks"] = p["blocks"]
        if "ad_copy" in p:
            a["ad_copy"] = p["ad_copy"]
        a.update(status="queued", step="Waiting to re-render", error=None, progress=0)
    update(job_id, fn)
    _q.put(("rerender", job_id, idx))


# ---------- pipeline ----------

def _run_library(job_id: str) -> None:
    job = load(job_id)
    update(job_id, lambda j: j.update(status="running", step="Fetching ads from the Ad Library"))
    inp = job["input"]
    links = sources.classify(inp.get("urls") or [inp.get("url", "")])
    count = int(inp.get("count", 3))
    root = job_dir(job_id)

    # single-ad links: one Apify run for all of them
    ids = [l["id"] for l in links if l["type"] == "ad"]
    singles = sources.fetch_single_ads(ids, raw_path=root / "apify_single_ads.json") if ids else {}

    ads, errors = [], []          # errors[i] is the error for ads[i] (None if fine)
    for n, l in enumerate(links):
        if l["type"] == "ad":
            if l["id"] in singles:
                ads.append(singles[l["id"]]); errors.append(None)
            else:
                ads.append(_placeholder(l["id"], l["link"]))
                errors.append(f"Ad {l['id']} was not found in the Ad Library (removed, restricted, or the link is wrong).")
        else:
            try:
                for a in sources.fetch_ads(l["url"], count, raw_path=root / f"apify_page_{n + 1}.json"):
                    ads.append(a); errors.append(None)
            except sources.SourceError as e:
                ads.append(_placeholder("", l["link"])); errors.append(str(e))
    ads, errors = ads[:MAX_ADS], errors[:MAX_ADS]

    records = [_ad_record(i, a) for i, a in enumerate(ads)]
    if inp.get("regen"):
        for r in records:
            r.update(mode="generate", shots=[], scripts=[])
    for r, err in zip(records, errors):
        if err:
            r.update(status="error", error=err, step="Failed")
    update(job_id, lambda j: j.update(ads=records))
    for i, a in enumerate(records):
        if a["status"] == "error":
            continue
        if not a["media_url"]:
            set_ad(job_id, i, status="error", error="No image or video found on this ad.")
            continue
        d = job_dir(job_id) / f"ad{i + 1}"
        d.mkdir(exist_ok=True)
        ext = ".mp4" if a["kind"] == "video" else ".jpg"
        set_ad(job_id, i, step="Downloading media")
        try:
            sources.download(a["media_url"], d / f"source{ext}")
            set_ad(job_id, i, source=f"ad{i + 1}/source{ext}")
        except Exception as e:  # noqa: BLE001 - surface any download failure on the card
            set_ad(job_id, i, status="error", error=str(e))
    _run_process(job_id)


def _run_process(job_id: str) -> None:
    update(job_id, lambda j: j.update(status="running", step="Cloning ads"))
    job = load(job_id)
    for i, a in enumerate(job["ads"]):
        if a["status"] == "error" or (not a.get("source") and a.get("mode") not in ("build", "generate")):
            continue
        try:
            if a.get("mode") == "generate":
                _generate(job_id, i, fresh=True)
            elif a.get("mode") == "build":
                _build(job_id, i, fresh=True)
            elif a["kind"] == "video":
                _video(job_id, i, fresh=True)
            else:
                _image(job_id, i, fresh=True)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            set_ad(job_id, i, status="error", error=str(e), step="Failed")
    _finish(job_id)


def _finish(job_id: str) -> None:
    def fn(j):
        states = [a["status"] for a in j["ads"]]
        j["status"] = "done" if states and all(s in ("done", "error") for s in states) else j["status"]
        if states and all(s == "error" for s in states):
            j["status"] = "error"
            j["error"] = j.get("error") or "Every ad failed; open an ad card for the reason."
        j["step"] = "Finished"
    update(job_id, fn)


def _image(job_id: str, i: int, fresh: bool) -> None:
    job = load(job_id)
    a, opts = job["ads"][i], job["input"]
    root = job_dir(job_id)
    src = root / a["source"]
    d = src.parent
    set_ad(job_id, i, status="running", thumb=a["source"], progress=10)
    im = Image.open(src).convert("RGB")
    W, H = im.size
    scale = min(1.0, 1092 / max(W, H))
    if fresh or not a.get("plan"):
        set_ad(job_id, i, step="Claude is reading the image and writing the translation")
        small = d / "analysis.jpg"
        im.resize((int(W * scale), int(H * scale))).save(small, quality=90)
        plan = ai.plan_image(small, int(W * scale), int(H * scale), a["src_copy"], opts).model_dump()
        for b in plan["blocks"]:
            for k in ("x0", "y0", "x1", "y1"):
                b[k] = int(round(b[k] / scale))
        set_ad(job_id, i, plan=plan, ad_copy=plan["ad_copy"], changes=plan["changes"], progress=60)
        a = load(job_id)["ads"][i]
    set_ad(job_id, i, step="Replacing the text on the image", progress=75)
    out = d / f"clone_{int(time.time())}.jpg"
    imagetext.render(src, out, a["plan"]["blocks"])
    set_ad(job_id, i, status="done", step="Done", progress=100, output=str(out.relative_to(root)))


def _video(job_id: str, i: int, fresh: bool) -> None:
    job = load(job_id)
    a, opts = job["ads"][i], job["input"]
    root = job_dir(job_id)
    src = root / a["source"]
    d = src.parent
    info = media.probe(src)
    if not info["width"]:
        raise media.MediaError("Could not read the video.")
    thumb = d / "thumb.jpg"
    if not thumb.exists():
        media.thumbnail(src, thumb)
    last = media.last_frame(src, d / "last.jpg")
    set_ad(job_id, i, status="running", thumb=str(thumb.relative_to(root)), progress=5)

    if fresh or not a.get("plan"):
        transcript = ""
        if info["has_audio"]:
            set_ad(job_id, i, step="Transcribing the original voiceover")
            t = voice.transcribe(media.extract_audio(src, d / "audio.wav"))
            transcript = t["text"]
            (d / "transcript.json").write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")
        set_ad(job_id, i, step="Claude is watching the ad and writing the new script", progress=15)
        frames = media.sample_frames(src, d / "frames", n=6)
        plan = ai.plan_video(transcript, frames, a["src_copy"], info["duration"], opts).model_dump()
        plan["source_transcript"] = transcript
        set_ad(job_id, i, plan=plan, ad_copy=plan["ad_copy"], changes=plan["changes"], progress=30)
        a = load(job_id)["ads"][i]
    plan = a["plan"]

    set_ad(job_id, i, step="Recording the new voiceover", progress=35)
    raw = d / "vo_raw.mp3"
    words = voice.speak(plan["voiceover"], raw, voice_id=opts.get("voice_id") or None,
                        model_id=opts.get("model_id") or None)
    if not words:
        raise voice.VoiceError("The voiceover came back without timings.")
    start, end = max(words[0][0] - 0.05, 0), words[-1][1] + 0.2
    vo = media.cut_audio(raw, d / "vo_cut.wav", start, end)
    words = [[w0 - start, w1 - start, t] for w0, w1, t in words]
    length = end - start
    target = info["duration"] + 1.5
    if length > target:                       # too long for the footage: speed up a little
        f = min(length / target, 1.2)
        vo = media.tempo(vo, d / "vo_fit.wav", f)
        words = [[w0 / f, w1 / f, t] for w0, w1, t in words]

    set_ad(job_id, i, step="Building the HyperFrames composition", progress=45)
    proj = d / "hyperframes"
    meta = compose.build(proj, src_video=src, last_jpg=last, vo_audio=vo, words=words, probe=info,
                         plan=plan, lang_code=opts.get("lang_code", "da"))
    set_ad(job_id, i, step="Rendering with HyperFrames", progress=50, render=meta)
    raw_out = d / "render_raw.mp4"
    compose.render(proj, raw_out, on_progress=lambda p: set_ad(job_id, i, progress=50 + int(p * 0.45)))
    set_ad(job_id, i, step="Compressing", progress=96)
    out = d / f"clone_{int(time.time())}.mp4"
    media.compress(raw_out, out)
    raw_out.unlink(missing_ok=True)
    set_ad(job_id, i, status="done", step="Done", progress=100, output=str(out.relative_to(root)))


def _build(job_id: str, i: int, fresh: bool) -> None:
    """Ad from the user's own footage: scenes -> descriptions -> script -> voice -> matched montage -> render.
    Later runs redo only what changed: a clip swap or caption style keeps the voiceover."""
    job = load(job_id)
    a, opts = job["ads"][i], job["input"]
    root = job_dir(job_id)
    d = root / "ad1"
    footage, thumbs = d / "footage", d / "clips"
    set_ad(job_id, i, status="running", progress=3)

    if not a.get("clips"):
        set_ad(job_id, i, step="Cutting your videos into scenes")
        clips = builder.split_scenes([footage / f for f in a["footage"]], thumbs)
        if not clips:
            raise media.MediaError("No usable scenes were found in the uploaded videos.")
        set_ad(job_id, i, step=f"Claude is looking at {len(clips)} clips", progress=10,
               clips=[dict(c, thumb=f"ad1/clips/{c['thumb']}") for c in clips])
        lib = ai.describe_clips(clips, thumbs, opts.get("product", ""), opts).model_dump()
        info = {c["id"]: c for c in lib["clips"]}
        for c in clips:
            c.update({k: v for k, v in info.get(c["id"], {}).items() if k != "id"})
            c.setdefault("description", ""); c.setdefault("usable", True); c.setdefault("shows", "other")
            c["thumb"] = f"ad1/clips/{c['thumb']}"
        set_ad(job_id, i, clips=clips, product_summary=lib["product_summary"], progress=22,
               thumb=clips[0]["thumb"])
        a = load(job_id)["ads"][i]
    clips = a["clips"]

    if fresh or a.get("new_script") or not a.get("plan"):
        set_ad(job_id, i, step="Claude is writing the script", progress=25)
        given = "" if a.get("new_script") else opts.get("script", "")
        lib = {"product_summary": a.get("product_summary", ""), "clips": clips}
        plan = ai.write_build_script(lib, opts.get("product", ""), given, a.get("scripts") or [], opts).model_dump()
        style = (a.get("plan") or {}).get("captions", {}).get("style") or opts.get("caption_style") or "bold_upper"
        plan["captions"] = {"present": False, "x_pct": 0, "y_pct": 0, "w_pct": 0, "h_pct": 0,
                            "style": style, "highlight_color": "#ff8bc3"}
        set_ad(job_id, i, plan=plan, ad_copy=plan["ad_copy"], changes=plan["changes"], new_script=False,
               redo_voice=True, scripts=(a.get("scripts") or []) + [plan["voiceover"]], progress=32)
        a = load(job_id)["ads"][i]
    plan = a["plan"]

    vo, words_file = d / "vo_cut.wav", d / "words.json"
    if fresh or a.get("redo_voice") or not (vo.exists() and words_file.exists() and a.get("assign")):
        set_ad(job_id, i, step="Recording the voiceover", progress=36)
        raw = d / "vo_raw.mp3"
        words = voice.speak(plan["voiceover"], raw, voice_id=opts.get("voice_id") or None,
                            model_id=opts.get("model_id") or None)
        if not words:
            raise voice.VoiceError("The voiceover came back without timings.")
        start, end = max(words[0][0] - 0.05, 0), words[-1][1] + 0.2
        media.cut_audio(raw, vo, start, end)
        words = [[w0 - start, w1 - start, t] for w0, w1, t in words]
        words_file.write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")

        set_ad(job_id, i, step="Claude is matching clips to the script", progress=44)
        segs = builder.segments(words)
        match = ai.match_clips(segs, clips, opts).model_dump()
        assign = {str(m["segment"]): m["clip_ids"] for m in match["assignments"]}
        set_ad(job_id, i, assign=assign, swaps={}, redo_voice=False)     # new beats: earlier swaps no longer apply
        a = load(job_id)["ads"][i]
    words = json.loads(words_file.read_text(encoding="utf-8"))
    segs = builder.segments(words)
    segs[0]["dur"] = round(segs[0]["dur"] + 0.15, 2)   # the voiceover starts 0.15 s into the video

    assign = {int(k): v for k, v in (a.get("assign") or {}).items()}
    for beat, clip in (a.get("swaps") or {}).items():
        assign[int(beat)] = [int(clip)]
    cuts = builder.plan_cuts(segs, clips, assign)
    set_ad(job_id, i, step="Cutting the montage", progress=50, cuts=cuts,
           beats=[dict(sg, clips=[c["clip"] for c in cuts if c["seg"] == sg["i"]]) for sg in segs])
    src = builder.montage(cuts, footage, d / "parts", d / "montage.mp4")
    info = media.probe(src)
    last = media.last_frame(src, d / "last.jpg")

    set_ad(job_id, i, step="Building the HyperFrames composition", progress=58)
    proj = d / "hyperframes"
    meta = compose.build(proj, src_video=src, last_jpg=last, vo_audio=vo, words=words, probe=info,
                         plan=plan, lang_code=opts.get("lang_code", "da"))
    set_ad(job_id, i, step="Rendering with HyperFrames", progress=60, render=meta)
    raw_out = d / "render_raw.mp4"
    compose.render(proj, raw_out, on_progress=lambda p: set_ad(job_id, i, progress=60 + int(p * 0.36)))
    set_ad(job_id, i, step="Compressing", progress=97)
    out = d / f"ad_{int(time.time())}.mp4"
    media.compress(raw_out, out)
    raw_out.unlink(missing_ok=True)
    set_ad(job_id, i, status="done", step="Done", progress=100, output=str(out.relative_to(root)))


def _ensure_brief(job_id: str, i: int) -> dict:
    """Step 1: analyse the reference ad and rebuild its structure as a new brief. When the ad itself is
    the reference (clone with new footage) the brief belongs to that ad, otherwise to the whole job."""
    job = load(job_id)
    a, opts, root = job["ads"][i], job["input"], job_dir(job_id)
    per_ad = bool(a.get("source"))
    if per_ad and a.get("brief"):
        return a["brief"]
    if not per_ad and job.get("brief"):
        return job["brief"]
    src_copy = {"primary_text": "", "headline": "", "description": ""}
    if per_ad:
        rd, ref = root / f"ad{i + 1}" / "reference", root / a["source"]
        src_copy = a.get("src_copy") or src_copy
    else:
        rd = root / "reference"
        ref = next(iter(sorted(rd.glob("source.*"))), None)
    rd.mkdir(parents=True, exist_ok=True)
    if not ref and opts.get("ref_url"):
        set_ad(job_id, i, step="Fetching the reference ad", progress=2)
        link = sources.classify([opts["ref_url"]])[0]
        if link["type"] == "ad":
            found = sources.fetch_single_ads([link["id"]], raw_path=rd / "apify.json")
            ad = found.get(link["id"])
        else:
            ad = (sources.fetch_ads(link["url"], 1, raw_path=rd / "apify.json") or [None])[0]
        if not ad or not ad.get("media_url"):
            raise sources.SourceError("The reference ad was not found or has no image or video.")
        src_copy = ad["copy"]
        ref = sources.download(ad["media_url"], rd / ("source.mp4" if ad["kind"] == "video" else "source.jpg"))
    images, is_video, transcript, platform = [], False, "", opts.get("platform", "")
    if ref:
        set_ad(job_id, i, step="Claude is analysing the reference ad", progress=3)
        if ref.suffix.lower() in builder.VIDEO_EXT:
            is_video = True
            info = media.probe(ref)
            images = media.sample_frames(ref, rd / "frames", n=6)
            if not platform:
                platform = f"Reels/TikTok, about {min(max(info['duration'], 8), 30):.0f} seconds (like the reference)"
            if info["has_audio"]:
                try:
                    transcript = voice.transcribe(media.extract_audio(ref, rd / "audio.wav"))["text"]
                except voice.VoiceError:
                    transcript = ""        # the frames are enough for the structure
        else:
            small = rd / "analysis.jpg"
            im = Image.open(ref).convert("RGB")
            im.thumbnail((1092, 1092))
            im.save(small, quality=90)
            images = [small]
    product = opts.get("product", "")
    if per_ad and images and not sorted((root / "product").glob("photo_*")):
        # no product photos were given: frames of the reference show the model what the product looks like
        rp = root / f"ad{i + 1}" / "refphotos"
        rp.mkdir(exist_ok=True)
        for n, src in enumerate(images[1:5:2] if len(images) > 2 else images[:1]):
            Image.open(src).convert("RGB").save(rp / f"photo_{n + 1:02d}.jpg", quality=92)
        product = (product + " " if product else "") + ("(No separate product photos were supplied: the product photos "
                   "below are frames of the reference ad. Use them only to learn what the product looks like; ignore "
                   "any text, people and scenes in them.)")
    photos = _photos(job_id, i)
    brief = ai.extract_brief(images, is_video, transcript, src_copy, product, opts.get("audience", ""),
                             platform, photos, opts.get("format") or "auto", opts).model_dump()
    if opts.get("format") in ("video", "image"):
        brief["medium"] = opts["format"]
    brief["had_reference"] = bool(ref)
    if per_ad:
        set_ad(job_id, i, brief=brief)
    else:
        update(job_id, lambda j: j.update(brief=brief))
    return brief


def _generate_image(job_id: str, i: int, fresh: bool, brief: dict) -> None:
    """Step 2B: a static image ad. The picture is generated without any text; the headline and
    button are drawn on top afterwards, so text is always sharp and appears once."""
    job = load(job_id)
    a, opts = job["ads"][i], job["input"]
    root = job_dir(job_id)
    d = root / f"ad{i + 1}"
    d.mkdir(exist_ok=True)
    photos = _photos(job_id, i)
    set_ad(job_id, i, status="running", kind="image", progress=10)
    if fresh or a.get("new_script") or not a.get("plan"):
        set_ad(job_id, i, step="Claude is writing the image ad", progress=15)
        plan = ai.plan_image_ad(brief, _product(opts, brief), photos, opts).model_dump()
        plan["text_position"] = brief.get("text_position", "top")
        set_ad(job_id, i, plan=plan, ad_copy=plan["ad_copy"], changes=plan["changes"], new_script=False,
               base_image=None, progress=30)
        a = load(job_id)["ads"][i]
    plan = a["plan"]
    base = a.get("base_image") and (root / a["base_image"])
    if not base or not base.exists():
        aspect = brief["aspect_ratio"] if brief["aspect_ratio"] in ("1:1", "4:5", "9:16") else "1:1"
        limit = float(config.get("GEN_MAX_USD") or 0)
        if config.get("IMAGE_PROVIDER") != "gemini":
            est = gen.hf_estimate(config.get("HF_IMAGE_MODEL"), dict({"prompt": plan["image_prompt"]}, **gen._json_setting("HF_IMAGE_PARAMS")))
            set_ad(job_id, i, est_usd=est)
            if est is not None and limit and est > limit:
                raise gen.GenError(f"This image would cost about ${est:.2f}, above your limit of ${limit:.2f}.")
        set_ad(job_id, i, step="Generating the image (no text in it)", progress=45)
        ref_urls = []
        if config.get("IMAGE_PROVIDER") != "gemini":
            ref_urls = _photo_urls(job_id, i, photos)
        base = gen.image(plan["image_prompt"], photos, ref_urls, d / f"base_{int(time.time())}.jpg", aspect)
        set_ad(job_id, i, base_image=str(base.relative_to(root)), thumb=str(base.relative_to(root)))
    set_ad(job_id, i, step="Adding the headline and button", progress=85)
    out = d / f"ad_{int(time.time())}.jpg"
    imagetext.overlay_ad_text(base, out, plan.get("headline", ""), plan.get("subline", ""), plan.get("cta", ""),
                              plan.get("text_position", "top"))
    set_ad(job_id, i, status="done", step="Done", progress=100, output=str(out.relative_to(root)))


def _generate(job_id: str, i: int, fresh: bool) -> None:
    """New ad with generated footage: script -> voice -> one shot per spoken line (image, then video)
    -> montage -> captions and end card. Later runs redo only what changed."""
    job = load(job_id)
    a, opts = job["ads"][i], job["input"]
    root = job_dir(job_id)
    d = root / f"ad{i + 1}"
    (d / "shots").mkdir(parents=True, exist_ok=True)
    (d / "footage").mkdir(exist_ok=True)
    photos = _photos(job_id, i)
    set_ad(job_id, i, status="running", progress=1)
    choice = opts.get("video_model") or config.get("VIDEO_MODEL_CHOICE")
    brief = _ensure_brief(job_id, i)
    photos = _photos(job_id, i)       # the brief step may have taken reference frames as product photos
    if brief["medium"] == "image":
        return _generate_image(job_id, i, fresh, brief)
    gen.video_spec(choice)            # fail early on a model that is not allowed (Seedance)

    if fresh or a.get("new_script") or not a.get("plan"):
        set_ad(job_id, i, step="Claude is writing the script", progress=5)
        given = "" if (a.get("new_script") or i > 0) else opts.get("script", "")
        earlier = [sc for other in load(job_id)["ads"] for sc in (other.get("scripts") or [])]
        plan = ai.write_gen_script(_product(opts, brief), photos, given, earlier, opts, brief).model_dump()
        style = (a.get("plan") or {}).get("captions", {}).get("style") or opts.get("caption_style") or "bold_upper"
        plan["captions"] = {"present": False, "x_pct": 0, "y_pct": 0, "w_pct": 0, "h_pct": 0,
                            "style": style, "highlight_color": "#ff8bc3"}
        set_ad(job_id, i, plan=plan, ad_copy=plan["ad_copy"], changes=plan["changes"], new_script=False,
               redo_voice=True, scripts=(a.get("scripts") or []) + [plan["voiceover"]], progress=10)
        a = load(job_id)["ads"][i]
    plan = a["plan"]

    vo, words_file = d / "vo_cut.wav", d / "words.json"
    if fresh or a.get("redo_voice") or not (vo.exists() and words_file.exists() and a.get("shots")):
        set_ad(job_id, i, step="Recording the voiceover", progress=12)
        raw = d / "vo_raw.mp3"
        words = voice.speak(plan["voiceover"], raw, voice_id=opts.get("voice_id") or None,
                            model_id=opts.get("model_id") or None)
        if not words:
            raise voice.VoiceError("The voiceover came back without timings.")
        start, end = max(words[0][0] - 0.05, 0), words[-1][1] + 0.2
        media.cut_audio(raw, vo, start, end)
        words = [[w0 - start, w1 - start, t] for w0, w1, t in words]
        words_file.write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
        set_ad(job_id, i, step="Claude is planning the shots", progress=16)
        segs = builder.segments(words, max_len=4.2)
        planned = {sh["segment"]: sh for sh in ai.plan_shots(segs, _product(opts, brief), photos, opts, brief).model_dump()["shots"]}
        shots = []
        for sg in segs:
            sh = planned.get(sg["i"])
            if not sh:
                raise ai.AIError("Claude did not plan a shot for every line; press Re-render.")
            shots.append({"i": sg["i"], "text": sg["text"], "dur": sg["dur"], "image_prompt": sh["image_prompt"],
                          "motion_prompt": sh["motion_prompt"], "shows_product": sh["shows_product"],
                          "has_person": sh.get("has_person", False),
                          "image": None, "clip": None})
        set_ad(job_id, i, shots=shots, redo_voice=False, progress=20)
        a = load(job_id)["ads"][i]
    words = json.loads(words_file.read_text(encoding="utf-8"))
    segs = builder.segments(words, max_len=4.2)
    segs[0]["dur"] = round(segs[0]["dur"] + 0.15, 2)
    shots = a["shots"]
    todo = [sh["i"] for sh in shots if not sh.get("clip") or not (root / sh["clip"]).exists()]

    style_line = brief.get("style_line", "")

    if todo:
        # cost check before spending anything
        spec = gen.video_spec(choice)
        per = gen.hf_estimate(spec["model"], gen.video_body(shots[todo[0]]["motion_prompt"],
                              "https://example.com/first-frame.jpg", shots[todo[0]]["dur"] + 0.4, choice))
        est = round(per * len(todo), 2) if per is not None else None
        if est is not None and config.get("IMAGE_PROVIDER") != "gemini":
            img_usd = gen.hf_estimate(config.get("HF_IMAGE_MODEL"), dict({"prompt": shots[todo[0]]["image_prompt"]},
                                      **gen._json_setting("HF_IMAGE_PARAMS")))
            n_img = sum(1 for k in todo if not shots[k].get("image"))
            est = round(est + (img_usd or 0) * n_img, 2)
        limit = float(config.get("GEN_MAX_USD") or 0)
        set_ad(job_id, i, est_usd=est, video_model=spec["label"])
        if est is not None and limit and est > limit:
            raise gen.GenError(f"The shots for this ad would cost about ${est:.2f}, above your limit of "
                               f"${limit:.2f} (Settings: 'Max cost per ad'). Raise the limit and press Re-render.")
        ref_urls = []
        if config.get("IMAGE_PROVIDER") != "gemini":
            ref_urls = _photo_urls(job_id, i, photos)
        done = [0]
        anchor: dict = {}       # the first frame that shows the creator: reference for every later shot

        def make_image(k: int) -> Path:
            sh = load(job_id)["ads"][i]["shots"][k]
            img = sh.get("image") and (root / sh["image"])
            if img and img.exists():
                return img
            refs, urls = (list(photos), list(ref_urls)) if sh["shows_product"] else ([], [])
            prompt = f"{sh['image_prompt']} {style_line}"
            if sh.get("has_person") and anchor.get("path") and anchor.get("k") != k:
                refs.append(anchor["path"])
                if anchor.get("url"):
                    urls.append(anchor["url"])
                prompt += (" The person is the SAME person as in the last reference image: same face, hair and "
                           "clothes, in the same room.")
            img = gen.image(prompt, refs, urls, d / "shots" / f"s{k:02d}_{int(time.time() * 1000)}.jpg")
            update(job_id, lambda j: j["ads"][i]["shots"][k].update(image=str(img.relative_to(root))))
            return img

        def make(k: int) -> None:
            sh = load(job_id)["ads"][i]["shots"][k]
            img = make_image(k)
            clip = gen.video(f"{sh['motion_prompt']} {style_line}", gen.hf_upload(img), sh["dur"] + 0.4,
                             d / "footage" / f"s{k:02d}_{int(time.time() * 1000)}.mp4", choice)
            done[0] += 1
            def fn(j):
                j["ads"][i]["shots"][k].update(clip=str(clip.relative_to(root)))
                j["ads"][i].update(progress=20 + int(40 * done[0] / len(todo)),
                                   step=f"Generating shots ({done[0]} of {len(todo)} done)")
            update(job_id, fn)

        # same person in every shot: make (or reuse) the first frame with the creator before the rest
        people = [sh["i"] for sh in shots if sh.get("has_person")]
        if people:
            set_ad(job_id, i, step="Generating the creator's first frame", progress=20)
            k0 = people[0]
            p0 = make_image(k0)
            anchor.update(k=k0, path=p0, url=gen.hf_upload(p0) if config.get("IMAGE_PROVIDER") != "gemini" else None)

        set_ad(job_id, i, step=f"Generating {len(todo)} shots (image, then video)", progress=21)
        with ThreadPoolExecutor(max_workers=3) as pool:
            errors = [e for e in pool.map(lambda k: _try(make, k), todo) if e]
        if errors:
            raise gen.GenError(f"{len(errors)} of {len(todo)} shots failed. First error: {errors[0]} "
                               "Finished shots are kept; press Re-render to retry the rest.")
        a = load(job_id)["ads"][i]
        shots = a["shots"]

    set_ad(job_id, i, step="Cutting the montage", progress=62, thumb=shots[0]["image"])
    clips = []
    for sh in shots:
        f = root / sh["clip"]
        clips.append({"id": sh["i"], "file": f.name, "start": 0.1, "dur": round(media.probe(f)["duration"] - 0.2, 2),
                      "usable": True, "has_burned_text": False})
    cuts = builder.plan_cuts(segs, clips, {sh["i"]: [sh["i"]] for sh in shots})
    src = builder.montage(cuts, d / "footage", d / "parts", d / "montage.mp4")
    info = media.probe(src)
    last = media.last_frame(src, d / "last.jpg")
    set_ad(job_id, i, step="Building the HyperFrames composition", progress=66)
    proj = d / "hyperframes"
    meta = compose.build(proj, src_video=src, last_jpg=last, vo_audio=vo, words=words, probe=info,
                         plan=plan, lang_code=opts.get("lang_code", "da"))
    set_ad(job_id, i, step="Rendering with HyperFrames", progress=68, render=meta)
    raw_out = d / "render_raw.mp4"
    compose.render(proj, raw_out, on_progress=lambda p: set_ad(job_id, i, progress=68 + int(p * 0.29)))
    set_ad(job_id, i, step="Compressing", progress=98)
    out = d / f"ad_{int(time.time())}.mp4"
    media.compress(raw_out, out)
    raw_out.unlink(missing_ok=True)
    set_ad(job_id, i, status="done", step="Done", progress=100, output=str(out.relative_to(root)))


def _try(fn, arg) -> str | None:
    try:
        fn(arg)
        return None
    except Exception as e:  # noqa: BLE001 - collected and reported together
        traceback.print_exc()
        return str(e)


def _rerender(job_id: str, idx: int) -> None:
    update(job_id, lambda j: j.update(status="running"))
    try:
        a = load(job_id)["ads"][idx]
        if a.get("mode") == "generate":
            _generate(job_id, idx, fresh=False)
        elif a.get("mode") == "build":
            _build(job_id, idx, fresh=False)
        elif a["kind"] == "video":
            _video(job_id, idx, fresh=False)
        else:
            _image(job_id, idx, fresh=False)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        set_ad(job_id, idx, status="error", error=str(e), step="Failed")
    _finish(job_id)


def _worker() -> None:
    while True:
        task = _q.get()
        kind, job_id = task[0], task[1]
        try:
            if kind == "library":
                _run_library(job_id)
            elif kind == "process":
                _run_process(job_id)
            elif kind == "rerender":
                _rerender(job_id, task[2])
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            update(job_id, lambda j: j.update(status="error", error=str(e), step="Failed"))
        finally:
            _q.task_done()


def start_worker() -> None:
    # jobs interrupted by a restart are marked so the user can re-run them
    for d in JOBS_DIR.iterdir():
        f = d / "job.json"
        if f.exists():
            j = json.loads(f.read_text(encoding="utf-8"))
            if j.get("status") in ("queued", "running"):
                j["status"], j["error"] = "error", "Cloner was restarted while this job ran."
                for a in j.get("ads", []):
                    if a.get("status") in ("queued", "running"):
                        a["status"], a["error"] = "error", "Interrupted by restart; press Re-render."
                f.write_text(json.dumps(j, indent=2, ensure_ascii=False), encoding="utf-8")
    threading.Thread(target=_worker, daemon=True).start()
