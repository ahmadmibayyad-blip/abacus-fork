"""Cloner web server: http://127.0.0.1:8765/"""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

from . import config, gen, jobs, media, sources

app = FastAPI(title="Cloner")


@app.on_event("startup")
def _startup() -> None:
    jobs.start_worker()


class JobIn(BaseModel):
    url: str = ""                 # older single-link form
    urls: List[str] = []          # page links (top N each) and/or single-ad links (?id=...)
    count: int = 3
    language: str = "Danish"
    brand: str = ""
    offer: str = ""
    safe_claims: bool = True
    voice_id: str = ""
    model_id: str = ""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return (config.STATIC / "index.html").read_text(encoding="utf-8")


@app.get("/api/health")
def health() -> dict:
    return {"tools": media.check_tools(), "settings": config.public_view(),
            "languages": list(jobs.LANGUAGES), "hyperframes_local": (config.ROOT / "node_modules" / ".bin" / "hyperframes").exists()}


@app.get("/api/settings")
def get_settings() -> dict:
    return config.public_view()


@app.post("/api/settings")
def post_settings(values: dict) -> dict:
    vals = {k: (v or "").strip() for k, v in values.items() if isinstance(v, str)}
    el = vals.get("ELEVENLABS_API_KEY")
    if el and not el.startswith("sk_"):
        raise HTTPException(400, "That ElevenLabs value is a Key ID, not the API key. Use the secret key that "
                                 "starts with sk_ (elevenlabs.io/app/settings/api-keys; it is shown once when "
                                 "the key is created).")
    if vals.get("IMAGE_PROVIDER") and vals["IMAGE_PROVIDER"] not in ("gemini", "higgsfield"):
        raise HTTPException(400, "Image provider must be gemini or higgsfield.")
    for k in ("HF_IMAGE_PARAMS", "HF_VIDEO_PARAMS"):
        if vals.get(k):
            try:
                if not isinstance(json.loads(vals[k]), dict):
                    raise ValueError
            except ValueError:
                raise HTTPException(400, f"{k} must be a JSON object, like {{\"aspect_ratio\": \"9:16\"}}.") from None
    if "seedance" in (vals.get("HF_VIDEO_MODEL") or "").lower():
        raise HTTPException(400, "Seedance is switched off in Cloner. Use Hailuo 2.3 or Kling 3.0.")
    if vals.get("VIDEO_MODEL_CHOICE") and vals["VIDEO_MODEL_CHOICE"] not in ("hailuo", "kling", "grok", "custom"):
        raise HTTPException(400, "Video model must be hailuo, kling, grok or custom.")
    if vals.get("GEN_MAX_USD"):
        try:
            float(vals["GEN_MAX_USD"])
        except ValueError:
            raise HTTPException(400, "Max cost per ad must be a number.") from None
    an = vals.get("ANTHROPIC_API_KEY")
    if an and not an.startswith("sk-ant-"):
        raise HTTPException(400, "Anthropic API keys start with sk-ant- (platform.claude.com/settings/keys).")
    config.save(vals)
    return config.public_view()


@app.get("/api/voices")
def voices() -> list:
    from . import voice
    try:
        return voice.list_voices()
    except voice.VoiceError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/jobs")
def list_jobs() -> list:
    return jobs.list_jobs()


@app.post("/api/jobs")
def create_job(body: JobIn) -> dict:
    if not 1 <= body.count <= 10:
        raise HTTPException(400, "Number of ads must be between 1 and 10.")
    if body.language not in jobs.LANGUAGES:
        raise HTTPException(400, "Unsupported language.")
    links = [u.strip() for u in (body.urls or [body.url]) if u.strip()]
    if not 1 <= len(links) <= 10:
        raise HTTPException(400, "Add between 1 and 10 Ad Library links.")
    try:
        sources.classify(links)
    except sources.SourceError as e:
        raise HTTPException(400, str(e)) from e
    missing = [k for k in ("APIFY_TOKEN", "ANTHROPIC_API_KEY", "ELEVENLABS_API_KEY") if not config.get(k)]
    if missing:
        raise HTTPException(400, "Missing keys: " + ", ".join(missing) + " (Settings tab).")
    opts = body.model_dump()
    opts["urls"], opts["url"] = links, links[0]
    return jobs.create_from_library(opts)


@app.post("/api/jobs/regen")
async def create_regen_job(urls: str = Form("[]"), count: int = Form(3), ads: List[UploadFile] = File([]),
                           photos: List[UploadFile] = File([]), product: str = Form(""), language: str = Form("Danish"),
                           brand: str = Form(""), offer: str = Form(""), safe_claims: bool = Form(True),
                           voice_id: str = Form(""), model_id: str = Form(""), caption_style: str = Form("bold_upper"),
                           audience: str = Form(""), video_model: str = Form("")) -> dict:
    """Clone with new footage: each competitor ad is only the reference for a newly generated ad."""
    if language not in jobs.LANGUAGES:
        raise HTTPException(400, "Unsupported language.")
    if not 1 <= count <= 10:
        raise HTTPException(400, "Number of ads must be between 1 and 10.")
    try:
        links = [str(u).strip() for u in json.loads(urls) if str(u).strip()]
    except (ValueError, TypeError) as e:
        raise HTTPException(400, "Bad list of links.") from e
    ad_files = [(f.filename or "ad", await f.read()) for f in ads[:10] if f.filename]
    if not links and not ad_files:
        raise HTTPException(400, "Add an Ad Library link or upload an ad.")
    if len(links) > 10:
        raise HTTPException(400, "Add between 1 and 10 Ad Library links.")
    need = ["ANTHROPIC_API_KEY", "ELEVENLABS_API_KEY"]
    if links and not ad_files:
        try:
            sources.classify(links)
        except sources.SourceError as e:
            raise HTTPException(400, str(e)) from e
        need.insert(0, "APIFY_TOKEN")
    missing = [k for k in need if not config.get(k)] + gen.missing_keys()
    if missing:
        raise HTTPException(400, "Missing keys: " + ", ".join(missing) + " (Settings tab).")
    if video_model and video_model not in ("hailuo", "kling", "grok", "custom"):
        raise HTTPException(400, "Unknown video model.")
    try:
        gen.video_spec(video_model or None)
    except gen.GenError as e:
        raise HTTPException(400, str(e)) from e
    opts = {"url": links[0] if links else "", "urls": links, "count": count, "language": language, "brand": brand,
            "offer": offer, "safe_claims": safe_claims, "voice_id": voice_id, "model_id": model_id,
            "product": product.strip(), "script": "", "audience": audience.strip(), "platform": "", "ref_url": "",
            "format": "auto", "video_model": video_model,
            "caption_style": caption_style if caption_style in ("bold_upper", "clean", "none") else "bold_upper"}
    return jobs.create_regen(opts, [(f.filename or "photo.jpg", await f.read()) for f in photos[:4] if f.filename], ad_files)


@app.post("/api/jobs/upload")
async def create_upload_job(files: List[UploadFile] = File(...), language: str = Form("Danish"),
                            brand: str = Form(""), offer: str = Form(""), safe_claims: bool = Form(True),
                            voice_id: str = Form(""), model_id: str = Form("")) -> dict:
    if language not in jobs.LANGUAGES:
        raise HTTPException(400, "Unsupported language.")
    missing = [k for k in ("ANTHROPIC_API_KEY", "ELEVENLABS_API_KEY") if not config.get(k)]
    if missing:
        raise HTTPException(400, "Missing keys: " + ", ".join(missing) + " (Settings tab).")
    data = [(f.filename or "upload", await f.read()) for f in files[:10]]
    opts = {"url": "", "count": len(data), "language": language, "brand": brand, "offer": offer,
            "safe_claims": safe_claims, "voice_id": voice_id, "model_id": model_id}
    return jobs.create_from_uploads(opts, data)


@app.post("/api/jobs/build")
async def create_build_job(files: List[UploadFile] = File(...), language: str = Form("Danish"),
                           brand: str = Form(""), offer: str = Form(""), safe_claims: bool = Form(True),
                           voice_id: str = Form(""), model_id: str = Form(""),
                           product: str = Form(""), script: str = Form(""),
                           caption_style: str = Form("bold_upper")) -> dict:
    """Build one ad from the user's own product videos."""
    if language not in jobs.LANGUAGES:
        raise HTTPException(400, "Unsupported language.")
    missing = [k for k in ("ANTHROPIC_API_KEY", "ELEVENLABS_API_KEY") if not config.get(k)]
    if missing:
        raise HTTPException(400, "Missing keys: " + ", ".join(missing) + " (Settings tab).")
    data = [(f.filename or "video.mp4", await f.read()) for f in files[:12]]
    opts = {"url": "", "urls": [], "count": 1, "language": language, "brand": brand, "offer": offer,
            "safe_claims": safe_claims, "voice_id": voice_id, "model_id": model_id,
            "product": product.strip(), "script": script.strip(),
            "caption_style": caption_style if caption_style in ("bold_upper", "clean", "none") else "bold_upper"}
    return jobs.create_build(opts, data)


@app.post("/api/jobs/generate")
async def create_generate_job(files: List[UploadFile] = File(...), language: str = Form("Danish"),
                              brand: str = Form(""), offer: str = Form(""), safe_claims: bool = Form(True),
                              voice_id: str = Form(""), model_id: str = Form(""),
                              product: str = Form(""), script: str = Form(""),
                              caption_style: str = Form("bold_upper"), variations: int = Form(1),
                              audience: str = Form(""), platform: str = Form(""), fmt: str = Form("auto"),
                              video_model: str = Form(""), ref_url: str = Form(""),
                              reference: Optional[UploadFile] = File(None)) -> dict:
    """New ads with generated footage of the seller's product (no competitor footage)."""
    if language not in jobs.LANGUAGES:
        raise HTTPException(400, "Unsupported language.")
    if not 1 <= variations <= 5:
        raise HTTPException(400, "Number of ads must be between 1 and 5.")
    missing = [k for k in ("ANTHROPIC_API_KEY", "ELEVENLABS_API_KEY") if not config.get(k)] + gen.missing_keys()
    if missing:
        raise HTTPException(400, "Missing keys: " + ", ".join(missing) + " (Settings tab).")
    if not product.strip():
        raise HTTPException(400, "Say what the product is.")
    ref_url = ref_url.strip()
    if ref_url:
        try:
            sources.classify([ref_url])
        except sources.SourceError as e:
            raise HTTPException(400, str(e)) from e
        if not config.get("APIFY_TOKEN"):
            raise HTTPException(400, "A reference ad link needs the Apify token (Settings tab). Or upload the ad file.")
    if video_model and video_model not in ("hailuo", "kling", "grok", "custom"):
        raise HTTPException(400, "Unknown video model.")
    try:
        gen.video_spec(video_model or None)
    except gen.GenError as e:
        raise HTTPException(400, str(e)) from e
    ref_file = (reference.filename or "reference", await reference.read()) if reference is not None and reference.filename else None
    data = [(f.filename or "photo.jpg", await f.read()) for f in files[:4]]
    opts = {"url": "", "urls": [], "count": variations, "language": language, "brand": brand, "offer": offer,
            "safe_claims": safe_claims, "voice_id": voice_id, "model_id": model_id,
            "product": product.strip(), "script": script.strip(),
            "caption_style": caption_style if caption_style in ("bold_upper", "clean", "none") else "bold_upper",
            "audience": audience.strip(), "platform": platform.strip(), "ref_url": ref_url,
            "format": fmt if fmt in ("auto", "video", "image") else "auto", "video_model": video_model}
    return jobs.create_generate(opts, data, variations, ref_file)


def _job_or_404(job_id: str) -> dict:
    if not (jobs.job_dir(job_id) / "job.json").exists() or "/" in job_id or ".." in job_id:
        raise HTTPException(404, "Job not found.")
    return jobs.load(job_id)


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    return _job_or_404(job_id)


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str) -> dict:
    job = _job_or_404(job_id)
    if job["status"] in ("queued", "running"):
        raise HTTPException(409, "Job is still running.")
    jobs.delete(job_id)
    return {"ok": True}


class RerenderIn(BaseModel):
    voiceover: Optional[str] = None
    end_card_lines: Optional[List[str]] = None
    end_card_cta: Optional[str] = None
    blocks: Optional[list] = None
    ad_copy: Optional[dict] = None
    new_script: Optional[bool] = None
    new_take: Optional[bool] = None       # record the voiceover again
    swaps: Optional[dict] = None          # {beat index: clip id}
    caption_style: Optional[str] = None   # bold_upper | clean | none
    regen_shots: Optional[List[int]] = None   # generate mode: make these shots again
    shot_prompts: Optional[dict] = None       # generate mode: {shot index: new image prompt}
    overlay: Optional[dict] = None            # generated image ad: headline, subline, cta, text_position, image_prompt


@app.post("/api/jobs/{job_id}/ads/{idx}/rerender")
def rerender(job_id: str, idx: int, body: RerenderIn) -> dict:
    job = _job_or_404(job_id)
    if not 0 <= idx < len(job["ads"]):
        raise HTTPException(404, "Ad not found.")
    if job["ads"][idx]["status"] in ("queued", "running"):
        raise HTTPException(409, "This ad is already being processed.")
    try:
        jobs.queue_rerender(job_id, idx, body.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return jobs.load(job_id)


@app.get("/files/{job_id}/{path:path}")
def files(job_id: str, path: str):
    _job_or_404(job_id)
    root = jobs.job_dir(job_id).resolve()
    p = (root / path).resolve()
    if root not in p.parents or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p)


def _copy_md(ad: dict) -> str:
    c = ad.get("ad_copy") or {}
    lines = [f"## Ad {ad['idx'] + 1} ({ad['kind']})", "",
             f"**Primary text**\n\n{c.get('primary_text', '')}", "",
             f"**Headline:** {c.get('headline', '')}", f"**Description:** {c.get('description', '')}",
             f"**CTA:** {c.get('cta', '')}", ""]
    if ad["kind"] == "video" and ad.get("plan"):
        lines += ["**Voiceover**", "", ad["plan"].get("voiceover", ""), ""]
    if ad.get("changes"):
        lines += ["**Changes from the original**", ""] + [f"- {x}" for x in ad["changes"]] + [""]
    return "\n".join(lines)


@app.get("/api/jobs/{job_id}/zip")
def zip_job(job_id: str):
    job = _job_or_404(job_id)
    root = jobs.job_dir(job_id)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        md = [f"# Cloner job {job_id}", "", f"Language: {job['input'].get('language')}", ""]
        for ad in job["ads"]:
            if ad.get("output"):
                src = root / ad["output"]
                z.write(src, f"ad{ad['idx'] + 1}_{job['input'].get('lang_code', '')}{src.suffix}")
            md.append(_copy_md(ad))
        z.writestr("ad_copy.md", "\n".join(md))
        z.writestr("job.json", json.dumps(job, indent=2, ensure_ascii=False))
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="cloner-{job_id}.zip"'})
