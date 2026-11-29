"""Generate new visuals instead of reusing a competitor's footage.

Images: Google Gemini image models ("Nano Banana") or a Higgsfield image model.
Videos: a Higgsfield image-to-video model (default: Grok Imagine Video 1.5).

Higgsfield API (docs.higgsfield.ai): POST https://api.higgsfield.ai/<model path> with
"Authorization: Key <id>:<secret>", then poll /requests/<id>/status. Local files go through
/files/generate-upload-url. Costs come out of the Higgsfield Console balance (USD), which
is separate from the credits of the Higgsfield web app.
"""
from __future__ import annotations

import base64
import json
import mimetypes
import time
import uuid
from pathlib import Path

import httpx

from . import config

HF = "https://api.higgsfield.ai"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/interactions"
GEMINI_REVISION = "2026-05-20"


class GenError(RuntimeError):
    pass


def _json_setting(key: str) -> dict:
    raw = config.get(key)
    if not raw:
        return {}
    try:
        v = json.loads(raw)
    except json.JSONDecodeError as e:
        raise GenError(f"{key} in Settings is not valid JSON.") from e
    if not isinstance(v, dict):
        raise GenError(f"{key} in Settings must be a JSON object.")
    return v


def hf_credential() -> str:
    """'<key id>:<secret>'. The console may show the two parts separately or as one string,
    so the key field also accepts the combined 'id:secret' form."""
    kid, sec = config.get("HIGGSFIELD_KEY_ID").strip(), config.get("HIGGSFIELD_KEY_SECRET").strip()
    if kid.lower().startswith("key "):
        kid = kid[4:].strip()
    if ":" in kid:                      # already the complete "id:secret" string
        return kid
    if kid and sec:
        return f"{kid}:{sec}"
    if kid:
        raise GenError("Higgsfield needs two parts: the API key (key ID) and its secret. The secret is shown once "
                       "when the key is created at console.higgsfield.ai. If you did not save it, create a new key "
                       "and paste both parts on the Settings tab.")
    raise GenError("The Higgsfield API key is not set (Settings tab). Create one at console.higgsfield.ai.")


def _hf_headers() -> dict:
    return {"Authorization": f"Key {hf_credential()}", "Content-Type": "application/json"}


def _req(method: str, url: str, what: str, **kw) -> httpx.Response:
    try:
        r = httpx.request(method, url, **kw)
    except httpx.HTTPError as e:
        raise GenError(f"Could not reach {what} ({type(e).__name__}).") from e
    if r.status_code in (401, 403):
        raise GenError(f"{what} rejected the API key ({r.status_code}). Check it on the Settings tab.")
    if r.status_code == 402:
        raise GenError(f"{what}: not enough balance. Add funds, then press Re-render.")
    if r.status_code >= 400:
        raise GenError(f"{what} error {r.status_code}: {r.text[:300]}")
    return r


# ---------- Higgsfield ----------

def hf_upload(path: Path) -> str:
    """Upload a local file; returns a public URL usable as image_url / image_urls."""
    ctype = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    up = _req("POST", f"{HF}/files/generate-upload-url", "Higgsfield", headers=_hf_headers(),
              json={"content_type": ctype}, timeout=60).json()
    headers = up.get("upload_headers") or {"Content-Type": ctype}
    _req("PUT", up["upload_url"], "Higgsfield upload", headers=headers, content=path.read_bytes(), timeout=300)
    return up["public_url"]


def hf_estimate(model: str, body: dict) -> float | None:
    """USD estimate for one request, or None when the estimate endpoint has no answer."""
    try:
        r = _req("POST", f"{HF}/estimate/{model.strip('/')}", "Higgsfield", headers=_hf_headers(),
                 json=body, timeout=60)
        return float(r.json().get("usd"))
    except (GenError, TypeError, ValueError):
        return None


def hf_run(model: str, body: dict, timeout_s: int = 900, on_wait=None) -> dict:
    """Submit a generation and wait for it. Returns the final status JSON."""
    headers = dict(_hf_headers(), **{"Idempotency-Key": str(uuid.uuid4())})
    sub = _req("POST", f"{HF}/{model.strip('/')}", "Higgsfield", headers=headers, json=body, timeout=120).json()
    rid = sub.get("request_id")
    if not rid:
        raise GenError(f"Higgsfield did not return a request id: {str(sub)[:200]}")
    t0, delay = time.time(), 3.0
    while True:
        st = _req("GET", f"{HF}/requests/{rid}/status", "Higgsfield", headers=_hf_headers(), timeout=60).json()
        status = (st.get("status") or "").lower()
        if status == "completed":
            return st
        if status == "nsfw":
            raise GenError("Higgsfield's content filter blocked this shot. Edit its prompt and regenerate it.")
        if status in ("failed", "canceled", "cancelled"):
            raise GenError(f"Higgsfield generation {status}: {str(st.get('error') or st)[:200]}")
        if time.time() - t0 > timeout_s:
            raise GenError("Higgsfield took too long; press Re-render to try again.")
        if on_wait:
            on_wait()
        time.sleep(delay)
        delay = min(delay * 1.3, 10)


def _first_url(st: dict, keys: tuple) -> str:
    for k in keys:
        v = st.get(k)
        if isinstance(v, dict) and v.get("url"):
            return v["url"]
        if isinstance(v, list) and v and isinstance(v[0], dict) and v[0].get("url"):
            return v[0]["url"]
    raise GenError(f"Higgsfield finished but returned no file: {str(st)[:200]}")


def _download(url: str, dest: Path) -> Path:
    with httpx.stream("GET", url, timeout=300, follow_redirects=True) as r:
        if r.status_code >= 400:
            raise GenError(f"Could not download the generated file ({r.status_code}).")
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    return dest


# ---------- images ----------

def _find_image_b64(obj) -> str | None:
    """Gemini's Interactions response nests the image; find the first base64 image block."""
    if isinstance(obj, dict):
        if obj.get("type") == "image" and isinstance(obj.get("data"), str) and len(obj["data"]) > 200:
            return obj["data"]
        for v in obj.values():
            hit = _find_image_b64(v)
            if hit:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = _find_image_b64(v)
            if hit:
                return hit
    return None


def _gemini_image(prompt: str, refs: list[Path], dest: Path, aspect: str = "9:16") -> Path:
    key = config.get("GEMINI_API_KEY").strip()
    if not key:
        raise GenError("Gemini API key is not set (Settings tab). Create one at aistudio.google.com.")
    inp = [{"type": "text", "text": prompt}]
    for p in refs[:4]:
        inp.append({"type": "image", "mime_type": mimetypes.guess_type(p.name)[0] or "image/jpeg",
                    "data": base64.b64encode(p.read_bytes()).decode()})
    body = {"model": config.get("GEMINI_IMAGE_MODEL"), "input": inp,
            "response_format": {"type": "image", "mime_type": "image/jpeg", "aspect_ratio": aspect, "image_size": "1K"}}
    r = _req("POST", GEMINI, "Gemini", headers={"x-goog-api-key": key, "Content-Type": "application/json",
                                                 "Api-Revision": GEMINI_REVISION}, json=body, timeout=300)
    data = _find_image_b64(r.json())
    if not data:
        raise GenError(f"Gemini returned no image (it may have declined the prompt): {r.text[:200]}")
    dest.write_bytes(base64.b64decode(data))
    return dest


def image(prompt: str, refs: list[Path], ref_urls: list[str], dest: Path, aspect: str = "9:16") -> Path:
    """One still without any text. `refs` are local reference photos, `ref_urls` the same on Higgsfield."""
    prompt = f"{prompt.strip()} {IMAGE_RULES}"
    if config.get("IMAGE_PROVIDER") == "gemini":
        return _gemini_image(prompt, refs, dest, aspect)
    body = dict({"prompt": prompt}, **_json_setting("HF_IMAGE_PARAMS"))
    body["aspect_ratio"] = aspect
    if ref_urls:
        body["image_urls"] = ref_urls[:4]
    st = hf_run(config.get("HF_IMAGE_MODEL"), body, timeout_s=600)
    return _download(_first_url(st, ("images", "image")), dest)


# ---------- video ----------

# One shot per generation, never one long clip. Seedance is never used.
VIDEO_PRESETS = {
    # UGC / product shots. Fixed 768p, follows the first frame's shape. 6 or 10 seconds.
    "hailuo": {"label": "Hailuo 2.3", "model": "minimax/hailuo-2.3/standard/image-to-video", "params": {}, "durations": [6, 10]},
    # People talking / more complex motion. Standard tier, 3-15 seconds, native sound off.
    "kling": {"label": "Kling 3.0", "model": "kling-video/v3.0/std/image-to-video", "params": {"sound": "off"}, "range": (3, 15)},
    "grok": {"label": "Grok Imagine Video 1.5", "model": "xai/grok-imagine-video/v1.5/reference-to-video",
             "params": {"resolution": "720p", "aspect_ratio": "9:16"}, "range": (1, 15)},
}

VIDEO_RULES = ("Do not render any text, captions, subtitles, letters, logos, watermarks or app interface. "
               "Do not blur, smudge or cover any area. Do not warp, melt or morph the product, packaging, hands or faces. "
               "Keep exactly the same person, clothes, setting and product look as in the first frame.")
IMAGE_RULES = ("STRICT: no text, no letters, no numbers, no logos, no watermarks anywhere in the image. "
               "No blurry patches, smudged areas or covered-up regions. No extra fingers, warped hands, melted packaging "
               "or distorted faces. The product must look exactly like the product in the reference photos.")


def video_spec(choice: str | None) -> dict:
    choice = (choice or config.get("VIDEO_MODEL_CHOICE") or "hailuo").lower()
    if choice in VIDEO_PRESETS:
        spec = dict(VIDEO_PRESETS[choice])
    else:
        spec = {"label": "Custom", "model": config.get("HF_VIDEO_MODEL"), "params": _json_setting("HF_VIDEO_PARAMS"), "range": (1, 15)}
    if "seedance" in spec["model"].lower():
        raise GenError("Seedance is switched off in Cloner. Choose Hailuo 2.3 or Kling 3.0 as the video model.")
    return spec


def fit_seconds(choice: str | None, need: float) -> int:
    """The shortest clip length the model offers that covers `need` seconds."""
    spec = video_spec(choice)
    if spec.get("durations"):
        return next((d for d in spec["durations"] if d >= need), spec["durations"][-1])
    lo, hi = spec.get("range", (3, 10))
    return int(min(max(-(-need // 1), lo), hi))


def video_body(prompt: str, image_url: str, need: float, choice: str | None = None) -> dict:
    spec = video_spec(choice)
    return dict({"prompt": f"{prompt.strip()} {VIDEO_RULES}", "image_url": image_url,
                 "duration": fit_seconds(choice, need)}, **spec["params"])


def video(prompt: str, image_url: str, need: float, dest: Path, choice: str | None = None, on_wait=None) -> Path:
    """Animate one first frame (public URL) into one clip."""
    st = hf_run(video_spec(choice)["model"], video_body(prompt, image_url, need, choice), on_wait=on_wait)
    return _download(_first_url(st, ("video", "videos")), dest)


def missing_keys() -> list[str]:
    missing = []
    try:
        hf_credential()
    except GenError:
        missing.append("Higgsfield API key and secret")
    if config.get("IMAGE_PROVIDER") == "gemini" and not config.get("GEMINI_API_KEY"):
        missing.append("Gemini API key")
    return missing
