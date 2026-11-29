"""Claude (Opus) does the creative work: reads the source ad (transcript, frames, image)
and writes the localized clone plan as structured output."""
from __future__ import annotations

import base64
from pathlib import Path
from typing import List, Literal

import anthropic
from pydantic import BaseModel

from . import config

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AIError(RuntimeError):
    pass


# ---------- structured output schemas ----------

class AdCopy(BaseModel):
    primary_text: str
    headline: str
    description: str
    cta: str


class CaptionBox(BaseModel):
    present: bool          # are there burned-in captions/subtitles to cover?
    x_pct: float           # left edge, % of frame width
    y_pct: float           # top edge, % of frame height
    w_pct: float
    h_pct: float
    style: Literal["bold_upper", "clean"]
    highlight_color: str   # hex, e.g. "#ff8bc3"


class VideoPlan(BaseModel):
    source_language: str
    voiceover: str
    ad_copy: AdCopy
    captions: CaptionBox
    end_card_lines: List[str]
    end_card_cta: str
    changes: List[str]


class TextBlock(BaseModel):
    original: str
    translated: str
    x0: int
    y0: int
    x1: int
    y1: int
    color: str
    weight: Literal["regular", "medium", "bold", "black"]
    align: Literal["left", "center", "right"]
    uppercase: bool


class ImagePlan(BaseModel):
    blocks: List[TextBlock]
    ad_copy: AdCopy
    changes: List[str]


# ---------- prompts ----------

def _rules(opts: dict) -> str:
    lang = opts.get("language", "Danish")
    brand = (opts.get("brand") or "").strip()
    offer = (opts.get("offer") or "").strip()
    if opts.get("mode") in ("build", "generate"):
        lines = [f"You are a direct-response creative strategist and video editor making Meta ads in {lang} "
                 + ("from a seller's own raw product footage." if opts.get("mode") == "build" else
                    "with newly generated footage of the seller's product. The ad must be original: never copy "
                    "another brand's wording, shots, people or look."),
                 f"Write natively in {lang}: natural, spoken, persuasive."
                 + (f' The brand is "{brand}".' if brand else "")]
        if offer:
            lines.append(f"The seller's offer is: {offer}. Do not invent other prices, discounts, guarantees or shipping terms.")
        else:
            lines.append("No offer was given: do not invent prices, discounts, guarantees or shipping terms.")
        if opts.get("safe_claims", True):
            lines.append("Avoid claims a regulator or Meta's ad review would reject: unverifiable numbers, medical or "
                         "health cures, guaranteed results, before/after promises. Phrase benefits as appearance or feel.")
        return "\n".join(lines)
    lines = [
        f"You localize a competitor's winning Meta ad into {lang} for a different seller who sells a similar product.",
        f"Write natively in {lang} for that market: natural, spoken, persuasive, same structure, hook, pacing, angle and offer mechanics as the source. Do not translate word for word.",
        "Never mention the source brand, its website, or its product name. "
        + (f"Use the brand name \"{brand}\" where the source names its brand." if brand else
           "Where the source names its brand, use a neutral description of the product instead."),
    ]
    if offer:
        lines.append(f"The seller's real offer is: {offer}. Use it instead of the source offer wherever the source states an offer, price, discount, guarantee or shipping terms.")
    else:
        lines.append("Keep the source's offer mechanics (e.g. buy one get one, discount, shipping, guarantee); the seller will verify them.")
    if opts.get("safe_claims", True):
        lines.append("Drop or soften claims a regulator or Meta's ad review would reject: unverifiable numbers, medical/health cures, 'patented'/'world first', guaranteed results, weight-loss or calorie claims, before/after promises. Keep the benefit, phrase it as appearance or feel. List each change you made in `changes`.")
    lines.append("List in `changes` every brand removal, offer swap or claim edit, in English, one short line each.")
    return "\n".join(lines)


def _client() -> anthropic.Anthropic:
    key = config.get("ANTHROPIC_API_KEY")
    if not key:
        raise AIError("ANTHROPIC_API_KEY is not set (Settings tab).")
    return anthropic.Anthropic(api_key=key)


def _img_block(path: Path, media_type: str = "image/jpeg") -> dict:
    data = base64.standard_b64encode(path.read_bytes()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def _parse(content: list, schema, opts: dict):
    client = _client()
    try:
        resp = client.beta.messages.parse(
            model=config.get("CLAUDE_MODEL"),
            max_tokens=16000,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            output_config={"effort": "high"},
            system=_rules(opts),
            messages=[{"role": "user", "content": content}],
            output_format=schema,
        )
    except anthropic.AuthenticationError as e:
        raise AIError("Anthropic API key was rejected.") from e
    except anthropic.RateLimitError as e:
        raise AIError("Anthropic rate limit hit; try again in a minute.") from e
    except anthropic.APIStatusError as e:
        raise AIError(f"Anthropic API error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise AIError("Could not reach the Anthropic API.") from e
    if resp.stop_reason == "refusal":
        raise AIError("Claude declined this ad.")
    if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
        raise AIError("Claude's answer was cut off; try again.")
    return resp.parsed_output


def plan_video(transcript: str, frames: list[Path], src_copy: dict, duration: float, opts: dict) -> VideoPlan:
    words = len(transcript.split())
    content = [_img_block(p) for p in frames]
    content.append({"type": "text", "text": f"""These are {len(frames)} evenly spaced frames of a {duration:.1f}s vertical video ad (in order).

Spoken voiceover transcript (auto-transcribed, may contain errors):
<transcript>
{transcript or "(no speech detected)"}
</transcript>

Ad post copy:
<copy>
primary text: {src_copy.get('primary_text', '')}
headline: {src_copy.get('headline', '')}
description: {src_copy.get('description', '')}
call to action: {src_copy.get('cta', '')}
</copy>

Produce the clone plan:
- voiceover: the full localized voiceover script, roughly {max(words, 20)} words so it fits the same {duration:.0f} seconds when read at a natural, energetic pace. Plain text only, no stage directions or emojis.
- ad_copy: localized post copy (primary text keeps the source's line breaks and emoji style; cta is the button label in the target language).
- captions: where the burned-in captions/subtitles sit in the frames. Give the box that covers every caption position you see, as percentages of frame width/height, with a little margin. style "bold_upper" if they are bold uppercase/stroked, else "clean". highlight_color: the accent colour used on captions (or "#ffffff"). If there are no burned-in captions, present=false.
- end_card_lines: 2-4 short lines for a closing offer card (largest first), end_card_cta: short button text.
- source_language: language of the source ad."""})
    return _parse(content, VideoPlan, opts)


def plan_image(image: Path, width: int, height: int, src_copy: dict, opts: dict) -> ImagePlan:
    media = "image/png" if image.suffix.lower() == ".png" else "image/jpeg"
    content = [_img_block(image, media), {"type": "text", "text": f"""This is a static image ad, exactly {width}x{height} pixels.

Ad post copy:
<copy>
primary text: {src_copy.get('primary_text', '')}
headline: {src_copy.get('headline', '')}
description: {src_copy.get('description', '')}
call to action: {src_copy.get('cta', '')}
</copy>

1. blocks: every piece of overlaid marketing text in the image (headlines, benefit labels, offer badges, prices). Not text that is printed on the product or packaging itself. One block per visually separate text group (a 2-line label is one block, lines joined with "\\n").
   For each: original text, translated text (keep line breaks; similar length, shorter is better), and a tight pixel bounding box x0,y0,x1,y1 in this {width}x{height} image that covers all of the original glyphs. color = text colour hex, weight, align, uppercase as in the original.
   Text that is just the source brand name: translate to the seller's brand, or a short product descriptor.
2. ad_copy: localized post copy.
3. changes: as instructed."""}]
    return _parse(content, ImagePlan, opts)


# ---------- build an ad from the user's own clips ----------

class ClipInfo(BaseModel):
    id: int
    description: str       # what is visible, one short sentence
    shows: Literal["product_closeup", "product_in_use", "person_talking", "result", "unboxing", "lifestyle", "other"]
    has_burned_text: bool  # captions/logos/watermarks baked into the footage
    text_x_pct: float      # box around that burned-in text, % of the frame (all 0 if none)
    text_y_pct: float
    text_w_pct: float
    text_h_pct: float
    usable: bool           # false for blurry, black, or irrelevant footage


class ClipLibrary(BaseModel):
    product_summary: str
    clips: List[ClipInfo]


class BuildScript(BaseModel):
    voiceover: str
    ad_copy: AdCopy
    end_card_lines: List[str]
    end_card_cta: str
    changes: List[str]


class Assignment(BaseModel):
    segment: int
    clip_ids: List[int]


class Matching(BaseModel):
    assignments: List[Assignment]


def describe_clips(clips: list[dict], thumbs_dir: Path, product: str, opts: dict) -> ClipLibrary:
    content = []
    for c in clips:
        content.append({"type": "text", "text": f"Clip {c['id']} ({c['dur']:.1f}s, from {c['file']}):"})
        content.append(_img_block(thumbs_dir / c["thumb"]))
    content.append({"type": "text", "text": f"""Above is one frame from each of {len(clips)} clips cut from a seller's raw product videos.
Product notes from the seller: {product or "(none given)"}

For every clip id, say what is visible (in English, one short concrete sentence an editor could match to a script line), classify it, and mark unusable footage. If captions, subtitles or other overlaid text are burned into the frame, set has_burned_text and give one box (percent of frame width/height, with a small margin) that covers where such text sits so it can be blurred out; use 0 for all four numbers when there is none. Text printed on the product itself is not burned-in text. Then summarise the product in one or two sentences: what it is and what it does, judging from the footage and the notes. Return every clip id exactly once."""})
    return _parse(content, ClipLibrary, opts)


def write_build_script(library: dict, product: str, script: str, previous: list[str], opts: dict) -> BuildScript:
    lang = opts.get("language", "Danish")
    clip_lines = "\n".join(f"- {c['description']} ({c['shows']})" for c in library["clips"] if c.get("usable", True))
    if script.strip():
        task = f"""The seller supplied this script. Use it as the voiceover: keep its content and order, translate it into {lang} if it is in another language, and only fix what the rules require.
<script>
{script.strip()}
</script>"""
    else:
        task = f"""Write the voiceover for a 25-35 second vertical UGC-style ad in {lang}: a scroll-stopping hook in the first sentence, the problem, how the product solves it, 2-3 concrete benefits that the footage can show, the offer if one is given, and a short call to action. Short spoken sentences. Plain text, no stage directions or emojis. Only claim what the footage and notes support."""
        if previous:
            task += "\nEarlier scripts for this product (write a clearly different hook and angle):\n" + "\n".join(f"<earlier>{p}</earlier>" for p in previous[-3:])
    content = [{"type": "text", "text": f"""Product: {library.get('product_summary', '')}
Seller's notes: {product or "(none)"}

Footage available (the ad will be cut from these clips, so write lines that these shots can illustrate):
{clip_lines}

{task}

Also return: ad_copy for the Meta post in {lang} (primary text, headline, description, button label), end_card_lines (2-4 short lines for the closing offer card, largest first), end_card_cta (short button text), and changes (anything you altered or left out because of the rules; empty if nothing)."""}]
    return _parse(content, BuildScript, opts)


def match_clips(segs: list[dict], clips: list[dict], opts: dict) -> Matching:
    seg_lines = "\n".join(f"{s['i']}: ({s['dur']:.1f}s) {s['text']}" for s in segs)
    clip_lines = "\n".join(f"{c['id']}: ({c['dur']:.1f}s, {c.get('shows', 'other')}"
                           f"{', has burned-in text' if c.get('has_burned_text') else ''}) {c.get('description', '')}"
                           for c in clips if c.get("usable", True))
    content = [{"type": "text", "text": f"""You are editing a short vertical product ad. Pick footage for each voiceover beat.

Voiceover beats (index: duration, text):
{seg_lines}

Clips (id: duration, type, what it shows):
{clip_lines}

For every beat return clip_ids: the clip that best illustrates what is being said, plus more clips if one is shorter than the beat (their durations should add up to at least the beat's duration). Rules: the first beat gets the most eye-catching clip; show the product in use when a benefit is described; do not reuse a clip unless you run out; prefer clips without burned-in text; keep variety by not putting look-alike clips back to back. Return every beat index exactly once."""}]
    return _parse(content, Matching, opts)


# ---------- generate a new ad (new footage from Gemini + Higgsfield) ----------

class Brief(BaseModel):
    """Step 1 of the ad clone system: the STRUCTURE of a reference ad, rebuilt for the seller's product."""
    medium: Literal["video", "image"]
    product: str               # one line: what the product is and does
    aspect_ratio: Literal["9:16", "1:1", "4:5", "16:9"]
    visual_style: str          # UGC phone footage / studio product shot / cinematic / lifestyle / ...
    lighting: str
    hook_mechanism: str        # what stops the scroll, as a mechanism (not the reference's words)
    angle: str                 # the core selling angle
    structure: List[str]       # beat by beat, each "name (seconds): what happens" for the NEW ad
    visual_language: str       # camera, pacing, energy, palette
    target_viewer: str
    creator: str               # ONE original on-camera person: age, look, hair, exact clothes
    setting: str               # ONE original location, described so every shot can reuse it
    style_line: str            # one sentence of style direction appended to every shot prompt
    layout: str                # image ads: where product and text space sit
    text_position: Literal["top", "bottom"]


class Shot(BaseModel):
    segment: int
    image_prompt: str     # the first frame, as a photo description
    motion_prompt: str    # what moves in the clip
    shows_product: bool
    has_person: bool      # the creator is visible (hands alone do not count)


class ShotList(BaseModel):
    shots: List[Shot]


class ImageAd(BaseModel):
    image_prompt: str
    headline: str
    subline: str
    cta: str
    ad_copy: AdCopy
    changes: List[str]


def _photo_blocks(photos: list[Path]) -> list:
    out = []
    for p in photos[:4]:
        media = "image/png" if p.suffix.lower() == ".png" else "image/webp" if p.suffix.lower() == ".webp" else "image/jpeg"
        out.append(_img_block(p, media))
    return out


def _brief_text(brief: dict | None) -> str:
    if not brief:
        return ""
    return f"""Creative brief (follow it):
- Hook mechanism: {brief['hook_mechanism']}
- Angle: {brief['angle']}
- Structure: {' | '.join(brief['structure'])}
- Style: {brief['visual_style']}; {brief['lighting']}; {brief['visual_language']}
- Viewer: {brief['target_viewer']}
- On-camera creator (the SAME person in every shot): {brief['creator']}
- Setting (the SAME place in every shot): {brief['setting']}
"""


def extract_brief(ref_images: list[Path], ref_is_video: bool, transcript: str, src_copy: dict, product: str,
                  audience: str, platform: str, photos: list[Path], want: str, opts: dict) -> Brief:
    """Analyse a reference ad (or, without one, pick a proven structure) and rebuild it as a NEW brief."""
    offer = (opts.get("offer") or "").strip() or "(none given: do not invent one)"
    content = []
    if ref_images:
        content.append({"type": "text", "text": "REFERENCE AD (" + ("frames of a video, in order" if ref_is_video else "a static image ad") + "):"})
        content += [_img_block(p, "image/png" if p.suffix.lower() == ".png" else "image/jpeg") for p in ref_images[:6]]
        ref = f"""Analyze this reference ad. Do NOT copy it. Clone its STRUCTURE, not its content. Extract:
1. FORMAT & MEDIUM: static image or video; aspect ratio; visual style (UGC phone footage / studio product shot / cinematic / lifestyle photo / before-after split / meme-style); lighting and color mood; for an image, the layout (where product, headline and CTA sit).
2. HOOK (first 1-3 seconds, or the headline/focal point of an image): what stops the scroll. Describe the MECHANISM, not the exact words.
3. ANGLE: the core selling angle (pain point, desire, curiosity, social proof, FOMO, comparison, transformation, us-vs-them).
4. STRUCTURE: beat-by-beat flow with rough timing (hook, problem, demo, proof, offer, CTA).
5. VISUAL LANGUAGE: camera style, pacing, energy, color palette.
6. TARGET VIEWER: who it speaks to and what they feel at each beat.

Voiceover transcript of the reference (may contain errors): {transcript or "(none)"}
Reference post copy: {src_copy.get('primary_text', '')} | {src_copy.get('headline', '')} | {src_copy.get('description', '')}
"""
    else:
        ref = "There is no reference ad. Choose a proven direct-response UGC structure (hook, problem, demo, proof, offer, CTA) that fits this product.\n"
    content.append({"type": "text", "text": "SELLER'S PRODUCT PHOTOS:"})
    content += _photo_blocks(photos)
    content.append({"type": "text", "text": f"""{ref}
NOW rebuild this as a NEW creative brief for the seller's product. Keep the same hook mechanism, angle, structure and format, but with 100% original visuals, wording, scenario and character.

- Product: {product}
- Audience: {audience or "(decide from the product)"}
- Offer / CTA: {offer}
- Platform and length: {platform or "Reels/TikTok, about 20 seconds"}
- Requested medium: {want} (if "auto", use the reference's medium, or video when there is no reference)

Return the brief:
- product: one line saying what the product is and does (from the seller's description; if there is none, work it out from the reference ad and the photos). Never include the reference advertiser's brand name.
- medium and aspect_ratio; visual_style; lighting; hook_mechanism; angle; visual_language; target_viewer.
- structure: the beats of the NEW ad, each as "name (seconds): what happens".
- creator: ONE original on-camera person, different from anyone in the reference: age, look, hair, and exact clothes, precise enough to repeat in every shot.
- setting: ONE original location, precise enough to repeat in every shot.
- style_line: one sentence of style direction for every shot. For UGC: "Authentic, slightly imperfect, looks filmed on a phone, not polished studio; bright, high-energy." Adjust it to the format you found (for a studio ad: clean studio lighting, slow elegant camera moves, premium feel).
- layout and text_position: for an image ad, where the product sits and whether the clean empty space for the headline is at the top or the bottom. For video, layout can be "n/a"."""})
    return _parse(content, Brief, opts)


def write_gen_script(product: str, photos: list[Path], script: str, previous: list[str], opts: dict,
                     brief: dict | None = None) -> BuildScript:
    lang = opts.get("language", "Danish")
    if script.strip():
        task = f"""The seller supplied this script (it may be the script of an ad they liked). Keep its structure and angle, write it natively in {lang}, remove any other brand's name, and fix only what the rules require.
<script>
{script.strip()}
</script>"""
    else:
        task = f"""Write the voiceover for a 20-30 second vertical UGC-style ad in {lang}: a scroll-stopping hook in the first sentence, the problem, how the product solves it, 2-3 concrete benefits that can be SHOWN on camera, the offer if one is given, and a short call to action."""
        if previous:
            task += "\nEarlier scripts for this product (write a clearly different hook and angle):\n" + "\n".join(f"<earlier>{p}</earlier>" for p in previous[-4:])
    content = _photo_blocks(photos) + [{"type": "text", "text": f"""The images above are the seller's product photos.
Seller's notes about the product: {product or "(none)"}
Audience: {opts.get("audience") or "(decide from the product)"}
Platform and length: {opts.get("platform") or "Reels/TikTok, about 20 seconds"}

{_brief_text(brief)}
{task}

Every sentence becomes one video shot, so write short spoken sentences of at most 12 words each: 4-5 sentences for a 15-second ad, 6-9 for a 30-second ad. The first sentence is the hook and must use the brief's hook mechanism in new words. Plain text, no stage directions or emojis. Only claim what the photos and notes support.

Also return: ad_copy for the Meta post in {lang} (primary text, headline, description, button label), end_card_lines (2-4 short lines for the closing offer card, largest first), end_card_cta (short button text), and changes (anything you altered or left out because of the rules; empty if nothing)."""}]
    return _parse(content, BuildScript, opts)


def plan_shots(segs: list[dict], product: str, photos: list[Path], opts: dict, brief: dict | None = None) -> ShotList:
    beats = "\n".join(f"{s['i']}: ({s['dur']:.1f}s) {s['text']}" for s in segs)
    content = _photo_blocks(photos) + [{"type": "text", "text": f"""The images above are the seller's product photos. Product notes: {product or "(none)"}

Plan one video shot for every voiceover beat of a vertical 9:16 UGC-style ad. Each shot is made in two steps: an image model renders the first frame from your image_prompt (it also receives the product photos as reference), then a video model animates that frame using your motion_prompt.

{_brief_text(brief)}
Voiceover beats (index: duration, text):
{beats}

For every beat return:
- image_prompt (English, 50-90 words): a realistic smartphone photo that illustrates the line. Say who or what is in frame, the framing, the setting, the light. When the product is in the shot, describe it exactly as it looks in the product photos and write "the product from the reference image". End with: "Vertical 9:16, natural light, authentic UGC look. No text, no captions, no logos, no watermark."
- motion_prompt (English, 20-40 words): one simple, physically plausible action plus slight handheld camera movement. Nobody speaks to camera. End with "No text, no captions."
- shows_product: true if the product is visible.
- has_person: true if the creator's face or body is in frame (hands alone do not count).

Continuity: there is ONE creator and ONE setting for the whole ad. In every image_prompt where a person appears, repeat the creator description and the setting from the brief word for word (same person, same clothes, same room), so the shots cut together as one continuous video. Shot 1 is the hook: an energetic, thumb-stopping first frame.

Rules: the first shot must stop the scroll; a "problem" line shows the problem WITHOUT the product; vary framing between neighbours (close-up, half body, hands, product alone, lifestyle); keep the same product look in every shot; use ordinary-looking adults; no brand names, no on-screen text, no medical or before/after imagery. Return every beat index exactly once."""}]
    return _parse(content, ShotList, opts)


def plan_image_ad(brief: dict, product: str, photos: list[Path], opts: dict) -> ImageAd:
    """Step 2B: a static image ad. The image carries no text; Cloner draws the headline and CTA on top."""
    lang = opts.get("language", "Danish")
    content = _photo_blocks(photos) + [{"type": "text", "text": f"""The images above are the seller's product photos. Product notes: {product or "(none)"}

{_brief_text(brief)}
Layout from the brief: {brief['layout']}. The clean empty space for the headline is at the {brief['text_position']} of the frame.

Write a static image ad:
- image_prompt (English, 70-110 words): a {brief['visual_style']} of "the product from the reference image" in a NEW original scene that recreates the brief's layout, energy and emotional angle. Original composition, props, model and setting. State the layout, and say: "leave clean, empty, uncluttered space at the {brief['text_position']} third of the frame for a headline". One clean focal point: the product is the hero. Describe the product's real look (colours, shape, material) from the photos.
- headline in {lang}: at most 6 words, using the hook mechanism.
- subline in {lang}: at most 9 words (may be empty).
- cta in {lang}: 2-3 words for a button.
- ad_copy for the Meta post in {lang}, and changes (anything left out because of the rules)."""}]
    return _parse(content, ImageAd, opts)
