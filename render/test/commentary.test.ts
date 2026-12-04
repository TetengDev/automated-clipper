// CommentaryShort (CLP-148a): props validation and the pure timing/layout helpers.
// fixtures/commentary/plan.json is the Python plan of tests/fixtures/commentary (a test in
// tests/test_commentary_render_plan.py keeps it in sync); it holds one face zoom and an
// upper-slot callout (CLP-148b). Regenerate with:
//   uv run python -c "import json; from tests.test_commentary_render_plan import _fixture_plan; \
//     print(json.dumps(_fixture_plan().props.model_dump(mode='json'), indent=2, sort_keys=True))" \
//     > render/test/fixtures/commentary/plan.json
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { BACKDROP_FALLOFF_PX, backdropBox } from "../src/backdrop";
import {
  CALLOUT_CENTER_Y_PX,
  CALLOUT_MAX_FONT_PX,
  CALLOUT_SAFE_BOTTOM_PX,
  CALLOUT_SAFE_TOP_PX,
  CAPTION_BOTTOM_PX,
  CAPTION_MAX_FONT_PX,
  CAPTION_MAX_ROWS,
  calloutExtent,
  END_CARD_BOTTOM_PX,
  END_CARD_TOP_PX,
  WATERMARK_ROW_PX,
  WATERMARK_SPOTS,
  WINDOW_H,
  WINDOW_TOP,
  WINDOW_W,
} from "../src/commentary/layout";
import {
  activeCaption,
  captionColor,
  duckVolume,
  segmentFrames,
  totalFrames,
  watermarkAt,
} from "../src/commentary/timeline";
import { CommentaryValidationError, parseCommentaryProps } from "../src/commentary/validate";
import { FPS, HEIGHT, WIDTH } from "../src/types";

const plan = (): Record<string, unknown> =>
  JSON.parse(readFileSync(join(import.meta.dirname, "fixtures/commentary/plan.json"), "utf8"));

describe("parseCommentaryProps", () => {
  it("accepts the Python plan unchanged", () => {
    const raw = plan();
    expect(parseCommentaryProps(raw)).toEqual(raw);
  });

  it.each([
    ["a gap between segments", (p: any) => (p.segments[1].at_s += 0.5), "follow each other"],
    ["segments short of the runtime", (p: any) => (p.duration_s = 30), "fill the Short"],
    ["an unknown field", (p: any) => (p.music = "x.mp3"), "additional properties"],
    ["a path out of the public dir", (p: any) => (p.narration = "a/../x.wav"), "'..'"],
    ["overlapping captions", (p: any) => (p.captions[1].start_s = 0.2), "must not overlap"],
    ["an end card before the end", (p: any) => (p.end_card.start_s = 3), "end card"],
    ["a string for a number", (p: any) => (p.duration_s = "28"), "must be number"],
  ])("rejects %s", (_name, change, message) => {
    const raw = plan();
    change(raw);
    expect(() => parseCommentaryProps(raw)).toThrow(CommentaryValidationError);
    expect(() => parseCommentaryProps(raw)).toThrow(message);
  });

  it("names the error on one line for the Python side", () => {
    const raw = plan();
    raw.duration_s = 30;
    try {
      parseCommentaryProps(raw);
    } catch (err) {
      expect(String(err)).toMatch(/^CommentaryValidationError: invalid commentary props: /);
      expect(String(err)).not.toContain("\n");
    }
  });
});

describe("timeline", () => {
  it("cuts the segments on whole frames that add up to the runtime", () => {
    const props = parseCommentaryProps(plan());
    const frames = segmentFrames(props.segments, FPS);
    expect(frames.map((f) => [f.from, f.durationInFrames])).toEqual([
      [0, 420],
      [420, 60],
      [480, 360],
    ]);
    expect(totalFrames(props, FPS)).toBe(840);
    frames.forEach((f, i) => {
      if (i > 0) expect(f.from).toBe(frames[i - 1]!.from + frames[i - 1]!.durationInFrames);
    });
  });

  it("ducks the clip audio under a span, with a short attack and release", () => {
    const spans = [{ start_s: 2, end_s: 4 }];
    expect(duckVolume(1, spans, 0.25)).toBe(1);
    expect(duckVolume(3, spans, 0.25)).toBeCloseTo(0.25);
    expect(duckVolume(1.94, spans, 0.25)).toBeGreaterThan(0.25);
    expect(duckVolume(1.94, spans, 0.25)).toBeLessThan(1);
    expect(duckVolume(4.1, spans, 0.25)).toBeGreaterThan(0.25);
    expect(duckVolume(5, spans, 0.25)).toBe(1);
  });

  it("shows one caption line at a time, ours in yellow and the streamer's in white", () => {
    const props = parseCommentaryProps(plan());
    expect(activeCaption(props.captions, 0.2)?.speaker).toBe("ours");
    expect(activeCaption(props.captions, 0.1)).toBeUndefined();
    expect(captionColor("ours")).toBe("#FFD400");
    expect(captionColor("streamer")).toBe("#FFFFFF");
  });

  it("moves the watermark every interval and keeps it whole at the edges", () => {
    const at = (s: number) => watermarkAt(Math.round(s * FPS), FPS, 8, 840);
    expect(at(0).spot).toEqual(WATERMARK_SPOTS[0]);
    expect(at(0).opacity).toBe(1);
    expect(at(8.5).spot).toEqual(WATERMARK_SPOTS[1]);
    expect(at(16.5).spot).toEqual(WATERMARK_SPOTS[2]);
    expect(at(24.5).spot).toEqual(WATERMARK_SPOTS[0]);
    expect(at(7.95).opacity).toBeLessThan(1); // fading out before a move
    expect(at(27.9).opacity).toBe(1); // the last spot never fades out
  });
});

describe("layout", () => {
  const pct = (px: number) => px / HEIGHT;

  it("keeps every watermark spot out of 55-78 % of the height", () => {
    for (const spot of WATERMARK_SPOTS) {
      const top = pct(spot.y);
      const bottom = pct(spot.y + WATERMARK_ROW_PX);
      expect(bottom <= 0.55 || top >= 0.78).toBe(true);
    }
  });

  it("puts the captions inside 55-70 % of the height", () => {
    const bottom = HEIGHT - CAPTION_BOTTOM_PX;
    const top = bottom - CAPTION_MAX_ROWS * CAPTION_MAX_FONT_PX * 1.08;
    expect(pct(bottom)).toBeLessThanOrEqual(0.7);
    expect(pct(top)).toBeGreaterThanOrEqual(0.55);
  });

  it("keeps the end card clear of the captions", () => {
    expect(pct(END_CARD_TOP_PX)).toBeGreaterThan(0.12);
    expect(pct(END_CARD_BOTTOM_PX)).toBeLessThan(0.55);
  });

  it("matches the studio v5 landscape window: 1040 px of 16:9 from 470 px", () => {
    expect([WINDOW_W, WINDOW_H, WINDOW_TOP]).toEqual([1040, 585, 470]);
    // The captions (55-70 %) start below the window, over the blurred fill.
    const captionTop = HEIGHT - CAPTION_BOTTOM_PX - CAPTION_MAX_ROWS * CAPTION_MAX_FONT_PX * 1.08;
    expect(WINDOW_TOP + WINDOW_H).toBeLessThanOrEqual(captionTop);
  });

  it("keeps a callout inside its safe area at its largest size and tilt", () => {
    // Safe area: inside the landscape window, and above 39 % where a stacked vertical
    // clip (facecam over gameplay) usually has its seam.
    expect(CALLOUT_SAFE_TOP_PX).toBeGreaterThanOrEqual(WINDOW_TOP);
    expect(CALLOUT_SAFE_BOTTOM_PX).toBeLessThanOrEqual(Math.min(WINDOW_TOP + WINDOW_H, HEIGHT * 0.39));
    for (const tilt of [-4, 4]) {
      const [top, bottom] = calloutExtent(CALLOUT_MAX_FONT_PX, tilt);
      expect(top).toBeGreaterThanOrEqual(CALLOUT_SAFE_TOP_PX);
      expect(bottom).toBeLessThanOrEqual(CALLOUT_SAFE_BOTTOM_PX);
    }
    expect(calloutExtent(CALLOUT_MAX_FONT_PX, 0)[0]).toBeLessThan(CALLOUT_CENTER_Y_PX);
  });
});

describe("blurred backdrop", () => {
  it("covers the whole frame with the blur's soft edge kept off-frame", () => {
    const box = backdropBox();
    expect(box.left).toBeLessThanOrEqual(-BACKDROP_FALLOFF_PX);
    expect(box.top).toBeLessThanOrEqual(-BACKDROP_FALLOFF_PX);
    expect(box.left + box.width).toBeGreaterThanOrEqual(WIDTH + BACKDROP_FALLOFF_PX);
    expect(box.top + box.height).toBeGreaterThanOrEqual(HEIGHT + BACKDROP_FALLOFF_PX);
  });
});
