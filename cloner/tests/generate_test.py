"""Offline test of "Generate new ad". Claude, ElevenLabs, Higgsfield and Gemini are stubbed;
the job logic, montage and HyperFrames render run for real.

    python tests/generate_test.py
"""
import base64
import io
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ["CLONER_DATA"] = tempfile.mkdtemp(prefix="cloner-gen-")
os.environ["CLONER_SETTINGS"] = os.path.join(os.environ["CLONER_DATA"], "settings.json")
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from PIL import Image  # noqa: E402

from cloner import ai, config, gen, jobs, voice  # noqa: E402
from cloner.config import JOBS_DIR  # noqa: E402


def jpg(color) -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (540, 960), color).save(b, "JPEG")
    return b.getvalue()


# ---------- 1. the request code, against fake HTTP ----------
config.save({"HIGGSFIELD_KEY_ID": "kid", "HIGGSFIELD_KEY_SECRET": "sec", "GEMINI_API_KEY": "gk"})
calls = []
state = {"polls": 0}


def fake_request(method, url, **kw):
    calls.append((method, url, kw))
    req = httpx.Request(method, url)
    if url.endswith("/files/generate-upload-url"):
        return httpx.Response(200, json={"public_url": "https://cdn/in.jpg", "upload_url": "https://store/put",
                                         "upload_headers": {"Content-Type": "image/jpeg", "x-amz-tagging": "t"}}, request=req)
    if url == "https://store/put":
        return httpx.Response(200, request=req)
    if "/estimate/" in url:
        return httpx.Response(200, json={"usd": "0.12"}, request=req)
    if url.endswith("/status"):
        state["polls"] += 1
        if state["polls"] < 2:
            return httpx.Response(200, json={"status": "in_progress"}, request=req)
        return httpx.Response(200, json={"status": "completed", "video": {"url": "https://cdn/out.mp4"}}, request=req)
    if "generativelanguage" in url:
        return httpx.Response(200, json={"id": "x", "steps": [{"content": [{"type": "text", "text": "ok"}, {
            "type": "image", "mime_type": "image/jpeg", "data": base64.b64encode(jpg("red")).decode()}]}]}, request=req)
    return httpx.Response(200, json={"status": "queued", "request_id": "r1"}, request=req)


real_request, real_sleep = httpx.request, time.sleep
httpx.request = fake_request
gen.time.sleep = lambda s: None
tmp = Path(os.environ["CLONER_DATA"])
(tmp / "p.jpg").write_bytes(jpg("teal"))

assert gen.hf_upload(tmp / "p.jpg") == "https://cdn/in.jpg"
put = [c for c in calls if c[0] == "PUT"][0]
assert put[2]["headers"]["x-amz-tagging"] == "t" and "Authorization" not in put[2]["headers"]   # no key sent to storage
assert gen.hf_estimate("xai/grok-imagine-image-2.0", {"prompt": "x"}) == 0.12
# default model is Hailuo 2.3: one shot per request, 6 or 10 seconds, strict rules in every prompt
assert gen.video_spec(None)["model"] == "minimax/hailuo-2.3/standard/image-to-video"
st = gen.hf_run(gen.video_spec(None)["model"], gen.video_body("move", "https://cdn/in.jpg", 4.2))
sub = [c for c in calls if c[1].endswith("/hailuo-2.3/standard/image-to-video")][0]
assert sub[2]["headers"]["Authorization"] == "Key kid:sec" and sub[2]["headers"]["Idempotency-Key"]
assert sub[2]["json"] == {"prompt": "move " + gen.VIDEO_RULES, "image_url": "https://cdn/in.jpg", "duration": 6}, sub[2]["json"]
assert gen.video_body("m", "u", 7)["duration"] == 10
k = gen.video_body("m", "u", 4.2, "kling")
assert k["duration"] == 5 and k["sound"] == "off" and gen.video_spec("kling")["model"] == "kling-video/v3.0/std/image-to-video"
g5 = gen.video_body("m", "u", 4.2, "grok")
assert g5["duration"] == 5 and g5["resolution"] == "720p" and g5["aspect_ratio"] == "9:16"
config.save({"VIDEO_MODEL_CHOICE": "custom", "HF_VIDEO_MODEL": "bytedance/seedance-2/image-to-video"})
try:
    gen.video_spec(None)
    raise AssertionError("Seedance was allowed")
except gen.GenError as e:
    assert "Seedance" in str(e)
config.save({"VIDEO_MODEL_CHOICE": "hailuo", "HF_VIDEO_MODEL": config.DEFAULTS["HF_VIDEO_MODEL"]})
assert gen._first_url(st, ("video", "videos")) == "https://cdn/out.mp4" and state["polls"] == 2
out = gen._gemini_image("a photo", [tmp / "p.jpg"], tmp / "g.jpg")
g = [c for c in calls if "generativelanguage" in c[1]][0][2]
assert g["headers"]["x-goog-api-key"] == "gk" and g["json"]["model"] == "gemini-nano-banana-2.1"
assert g["json"]["input"][1]["type"] == "image" and g["json"]["response_format"]["aspect_ratio"] == "9:16"
assert Image.open(out).size == (540, 960)
assert config.get("IMAGE_PROVIDER") == "higgsfield" and gen.missing_keys() == []
assert gen.hf_credential() == "kid:sec"
config.save({"HIGGSFIELD_KEY_ID": "Key abc:xyz", "HIGGSFIELD_KEY_SECRET": ""})
assert gen.hf_credential() == "abc:xyz" and gen.missing_keys() == []          # one combined string
config.save({"HIGGSFIELD_KEY_ID": "abc"})
assert gen.missing_keys() == ["Higgsfield API key and secret"]                 # key without its secret
config.save({"HIGGSFIELD_KEY_ID": "kid", "HIGGSFIELD_KEY_SECRET": "sec"})
for status, expect in ((402, "balance"), (401, "API key")):
    httpx.request = lambda m, u, **kw: httpx.Response(status, json={}, request=httpx.Request(m, u))
    try:
        gen.hf_run("x/y", {})
        raise AssertionError("no error")
    except gen.GenError as e:
        assert expect in str(e), str(e)
httpx.request = real_request
gen.time.sleep = real_sleep
print("request code OK")

# ---------- 2. the whole job, with the services stubbed ----------
made = {"image": 0, "video": 0, "speak": 0, "script": 0, "shots": 0}
seen = {"brief": [], "image_refs": {}, "video": [], "aspects": []}
COLORS = ["navy", "teal", "maroon", "olive", "purple", "gray", "orange"]


def fake_image(prompt, refs, ref_urls, dest, aspect="9:16"):
    made["image"] += 1
    seen["image_refs"][prompt.split(" STYLE")[0]] = [Path(r).name for r in refs]
    seen["aspects"].append(aspect)
    if aspect == "1:1":
        Image.new("RGB", (1024, 1024), "teal").save(dest)
        return dest
    Image.new("RGB", (540, 960), COLORS[made["image"] % len(COLORS)]).save(dest)
    return dest


def fake_video(prompt, image_url, need, dest, choice=None, on_wait=None):
    made["video"] += 1
    seen["video"].append((choice, prompt))
    duration = gen.fit_seconds(choice, need)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc2=s=360x640:d={duration}:r=30",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(dest)], check=True)
    return dest


def fake_brief(ref_images, ref_is_video, transcript, src_copy, product, audience, platform, photos, want, opts):
    seen["brief"].append({"n_ref": len(ref_images), "video": ref_is_video, "audience": audience, "platform": platform, "want": want})
    seen["brief_photos"] = [Path(x).name for x in photos]
    seen["brief_product"] = product
    medium = want if want in ("video", "image") else ("video" if (ref_is_video or not ref_images) else "image")
    return ai.Brief(medium=medium, product=product if product and "(" not in product else "shaping leggings", aspect_ratio="9:16" if medium == "video" else "1:1", visual_style="UGC phone footage",
                    lighting="daylight", hook_mechanism="surprise", angle="pain point", structure=["hook", "problem", "demo", "CTA"],
                    visual_language="handheld", target_viewer="women 25-45", creator="a woman in her 30s, grey hoodie",
                    setting="a bright bedroom", style_line="STYLE: phone-filmed, natural light.", layout="product centre",
                    text_position="top")


def fake_image_ad(brief, product, photos, opts):
    return ai.ImageAd(image_prompt="product on a bed", headline="Bløde leggings", subline="Høj talje", cta="Shop nu",
                      ad_copy=ai.AdCopy(primary_text="Ny", headline="H", description="D", cta="Shop nu"), changes=[])


def fake_script(product, photos, script, previous, opts, brief=None):
    assert brief and brief["style_line"], "the brief must reach the script writer"
    made["script"] += 1
    assert photos, "product photos must reach Claude"
    vo = script or f"Variant {len(previous) + 1}. Stoffet er blødt. Høj talje. Bestil i dag."
    return ai.BuildScript(voiceover=vo, ad_copy=ai.AdCopy(primary_text="Ny", headline="H", description="D", cta="Shop nu"),
                          end_card_lines=["LEGGINGS", "Bestil i dag"], end_card_cta="SHOP NU", changes=[])


def fake_shots(segs, product, photos, opts, brief=None):
    made["shots"] += 1
    return ai.ShotList(shots=[ai.Shot(segment=s["i"], image_prompt=f"photo for beat {s['i']}", motion_prompt="slow move",
                                      shows_product=s["i"] != 0, has_person=s["i"] in (0, 1)) for s in segs])


def fake_speak(text, out_mp3, voice_id=None, model_id=None):
    made["speak"] += 1
    ws = text.split()
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={0.45 * len(ws) + 0.6:.2f}",
                    "-c:a", "libmp3lame", str(out_mp3)], check=True)
    return [[0.3 + 0.45 * i, 0.3 + 0.45 * i + 0.38, w] for i, w in enumerate(ws)]


gen.image, gen.video, gen.hf_upload = fake_image, fake_video, lambda p: "https://cdn/" + Path(p).name
gen.hf_estimate = lambda model, body: 0.10
ai.write_gen_script, ai.plan_shots, voice.speak = fake_script, fake_shots, fake_speak
ai.extract_brief, ai.plan_image_ad = fake_brief, fake_image_ad


def wait(job_id):
    t0 = time.time()
    while time.time() - t0 < 900:
        j = jobs.load(job_id)
        if j["status"] in ("done", "error") and all(a["status"] in ("done", "error") for a in j["ads"]):
            return j
        time.sleep(2)
    return jobs.load(job_id)


jobs.start_worker()
opts = {"url": "", "urls": [], "count": 2, "language": "Danish", "brand": "", "offer": "", "safe_claims": True,
        "product": "3D leggings", "script": "", "caption_style": "bold_upper", "audience": "women 25-45",
        "platform": "TikTok, 15 seconds", "format": "auto", "video_model": "", "ref_url": ""}
job = jobs.create_generate(dict(opts), [("a.jpg", jpg("teal")), ("b.png", jpg("teal")), ("notes.txt", b"x")], 2)
j = wait(job["id"])
ok = j["status"] == "done" and len(j["ads"]) == 2
for a in j["ads"]:
    print(a["status"], a.get("error"), a.get("output"), "| shots:", len(a["shots"]), "| est $", a.get("est_usd"))
    ok &= a["status"] == "done" and bool(a.get("output")) and (JOBS_DIR / j["id"] / a["output"]).exists()
    ok &= len(a["shots"]) == 4 and all(sh["image"] and sh["clip"] for sh in a["shots"])
ok &= j["ads"][0]["plan"]["voiceover"] != j["ads"][1]["plan"]["voiceover"]          # variations differ
ok &= made == {"image": 8, "video": 8, "speak": 2, "script": 2, "shots": 2}
print(made)
# Step 1 ran once for the job; every clip used Hailuo with the style line; the creator's first frame
# (shot 1) was the reference for the other shot with a person, and for no shot without one
ok &= len(seen["brief"]) == 1 and seen["brief"][0] == {"n_ref": 0, "video": False, "audience": "women 25-45",
                                                        "platform": "TikTok, 15 seconds", "want": "auto"}
ok &= bool(j.get("brief")) and j["ads"][0].get("video_model") == "Hailuo 2.3"
ok &= all(c in (None, "", "hailuo") and "STYLE: phone-filmed" in pr for c, pr in seen["video"])
r1 = seen["image_refs"]["photo for beat 1"]
ok &= any(n.startswith("s00_") for n in r1) and "photo_01.jpg" in r1
ok &= seen["image_refs"]["photo for beat 0"] == [] and not any(n.startswith("s00_") for n in seen["image_refs"]["photo for beat 2"])
print("brief + continuity:", ok)

# redo one shot with a new description: only that shot is generated again, the voiceover is kept
a0 = j["ads"][0]
old_out, old_img = a0["output"], a0["shots"][2]["image"]
jobs.queue_rerender(j["id"], 0, {"voiceover": a0["plan"]["voiceover"], "shot_prompts": {"2": "a different photo"},
                                  "regen_shots": [], "caption_style": "clean"})
time.sleep(1)
j = wait(j["id"])
a0 = j["ads"][0]
print(a0["status"], a0.get("error"), "| redo:", made)
ok &= a0["status"] == "done" and a0["output"] != old_out and a0["shots"][2]["image"] != old_img
ok &= a0["shots"][2]["image_prompt"] == "a different photo" and a0["plan"]["captions"]["style"] == "clean"
ok &= made == {"image": 9, "video": 9, "speak": 2, "script": 2, "shots": 2}

# cost limit: nothing is generated when the estimate is above the limit
config.save({"GEN_MAX_USD": "0.05"})
job2 = jobs.create_generate(dict(opts, count=1), [("a.jpg", jpg("teal"))], 1)
j2 = wait(job2["id"])
a = j2["ads"][0]
print(a["status"], (a.get("error") or "")[:70])
ok &= a["status"] == "error" and "above your limit" in a["error"] and made["image"] == 9 and made["video"] == 9
config.save({"GEN_MAX_USD": "5"})

# image ad (Step 2B) from an uploaded reference image: text-free picture, headline drawn on top
n_img, n_vid = made["image"], made["video"]
job3 = jobs.create_generate(dict(opts, count=1), [("a.jpg", jpg("teal"))], 1, ("competitor.jpg", jpg("maroon")))
j3 = wait(job3["id"])
a = j3["ads"][0]
print("image ad:", a["status"], a.get("error"), a.get("output"))
ok &= a["status"] == "done" and a["kind"] == "image" and a["output"].endswith(".jpg") and made["video"] == n_vid
ok &= made["image"] == n_img + 1 and seen["aspects"][-1] == "1:1" and seen["brief"][-1]["n_ref"] == 1
base, out3 = JOBS_DIR / j3["id"] / a["base_image"], JOBS_DIR / j3["id"] / a["output"]
ok &= Image.open(out3).size == (1024, 1024) and Image.open(base).convert("RGB").tobytes() != Image.open(out3).convert("RGB").tobytes()
# changing only the headline redraws the text and keeps the picture
jobs.queue_rerender(j3["id"], 0, {"overlay": {"headline": "Ny overskrift", "text_position": "bottom"}})
time.sleep(1)
a2 = wait(j3["id"])["ads"][0]
ok &= a2["status"] == "done" and a2["output"] != a["output"] and a2["base_image"] == a["base_image"] and made["image"] == n_img + 1
ok &= a2["plan"]["headline"] == "Ny overskrift" and a2["plan"]["text_position"] == "bottom"
print("image ad redraw:", a2["status"], a2.get("error"), ok)

# a video reference with format forced to video and Kling chosen
ref_mp4 = tmp / "ref.mp4"
subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=360x640:d=4:r=30",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(ref_mp4)], check=True)
seen["video"].clear()
job4 = jobs.create_generate(dict(opts, count=1, video_model="kling", format="video"), [("a.jpg", jpg("teal"))], 1,
                            ("ref.mp4", ref_mp4.read_bytes()))
a = wait(job4["id"])["ads"][0]
print("video reference + Kling:", a["status"], a.get("error"), a.get("video_model"))
ok &= a["status"] == "done" and a["kind"] == "video" and a.get("video_model") == "Kling 3.0"
ok &= seen["brief"][-1]["video"] and seen["brief"][-1]["n_ref"] >= 3 and all(c == "kling" for c, _ in seen["video"])

# clone with new footage: uploaded competitor ads are only references; no product photos given
seen["video"].clear()
n_brief = len(seen["brief"])
ro = dict(opts, count=2, product="", platform="")
job5 = jobs.create_regen(dict(ro), [], [("their_ad.mp4", ref_mp4.read_bytes()), ("their_image.jpg", jpg("maroon"))])
j5 = wait(job5["id"])
for a in j5["ads"]:
    print("regen:", a["status"], a.get("error"), a["kind"], a.get("output"))
v, im = j5["ads"]
ok &= v["status"] == "done" and v["kind"] == "video" and "clone_" not in v["output"] and len(v["shots"]) == 4
ok &= im["status"] == "done" and im["kind"] == "image" and im["output"].endswith(".jpg")
ok &= len(seen["brief"]) == n_brief + 2 and bool(v.get("brief")) and bool(im.get("brief")) and not j5.get("brief")
ok &= "frames of the reference" in seen["brief_product"] and seen["brief_photos"] == ["photo_01.jpg"]
ok &= len(list((JOBS_DIR / j5["id"] / "ad1" / "refphotos").glob("photo_*"))) == 2
ok &= "like the reference" in seen["brief"][n_brief]["platform"]

# the same from Ad Library links, with the seller's own photos
from cloner import sources  # noqa: E402
sources.fetch_single_ads = lambda ids, raw_path=None: {i: {"ad_id": i, "kind": "video", "media_url": "https://x/v.mp4",
    "page_name": "Them", "library_url": "", "copy": {"primary_text": "p", "headline": "h", "description": "", "cta": ""}} for i in ids}
sources.download = lambda url, dest: (Path(dest).write_bytes(ref_mp4.read_bytes()), Path(dest))[1]
job6 = jobs.create_regen(dict(ro, urls=["https://www.facebook.com/ads/library/?id=1139014535679515"], count=1),
                         [("mine.jpg", jpg("teal"))], [])
a = wait(job6["id"])["ads"][0]
print("regen from link:", a["status"], a.get("error"), a.get("output"))
ok &= a["status"] == "done" and a["mode"] == "generate" and "clone_" not in a["output"] and seen["brief_photos"] == ["photo_01.jpg"]
ok &= "frames of the reference" not in seen["brief_product"]
print("PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
