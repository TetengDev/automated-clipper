// Face zooms (CLP-148b part 2): the pure transform maths of src/commentary/zoom.ts, the
// callout slots and the props rules. The zooms are the studio's approved ones
// (props_b1203-kai.json, props_b1203-speed.json), as clipper.commentary.face_zoom computes
// them (tests/test_commentary_face_zoom.py checks the same numbers on the Python side).
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import {
  CALLOUT_CENTER_Y_PX,
  CALLOUT_MAX_FONT_PX,
  CALLOUT_UPPER_CENTER_Y_PX,
  calloutCenterY,
  calloutExtent,
  WATERMARK_ROW_PX,
  WATERMARK_SPOTS,
  WINDOW_H,
  WINDOW_TOP,
  WINDOW_W,
} from "../src/commentary/layout";
import type { Zoom } from "../src/commentary/types";
import { CommentaryValidationError, parseCommentaryProps } from "../src/commentary/validate";
import { zoomContainer, zoomedBox, zoomStateAt, zoomTransform } from "../src/commentary/zoom";
import { HEIGHT, WIDTH } from "../src/types";

const plan = (): Record<string, any> =>
  JSON.parse(readFileSync(join(import.meta.dirname, "fixtures/commentary/plan.json"), "utf8"));

const KAI: Zoom = {
  start_frame: 300,
  duration_frames: 42,
  ease_in_frames: 8,
  ease_out_frames: 7,
  scale: 1.6,
  tx_px: -209.26,
  ty_px: -17.05,
  face: { x: 0.3078, y: 0.1723, w: 0.2516, h: 0.1415 },
};
const SPEED: Zoom = {
  ...KAI,
  start_frame: 135,
  duration_frames: 69,
  scale: 4.5,
  tx_px: 58.79,
  ty_px: -1112.99,
  face: { x: 0.0814, y: 0.4909, w: 0.0343, h: 0.061 },
};

const frames = (z: Zoom): number[] =>
  Array.from({ length: z.duration_frames }, (_, i) => z.start_frame + i);

describe("zoomStateAt", () => {
  it("is idle outside every zoom", () => {
    expect(zoomStateAt([KAI], KAI.start_frame - 1)).toBeNull();
    expect(zoomStateAt([KAI], KAI.start_frame + KAI.duration_frames)).toBeNull();
    expect(zoomStateAt([], 10)).toBeNull();
  });

  it("eases in over easeIn frames, holds, and eases out over easeOut frames", () => {
    const p = (f: number) => zoomStateAt([KAI], f)!.p;
    expect(p(300)).toBe(0);
    expect(p(304)).toBeGreaterThan(0);
    expect(p(304)).toBeLessThan(1);
    expect(p(308)).toBe(1);
    expect(p(334)).toBe(1);
    expect(p(341)).toBeGreaterThan(0);
    expect(p(341)).toBeLessThan(1);
    for (let f = 300; f < 308; f++) expect(p(f + 1)).toBeGreaterThanOrEqual(p(f));
    for (let f = 335; f < 341; f++) expect(p(f + 1)).toBeLessThanOrEqual(p(f));
  });

  it("finds the zoom on screen among several", () => {
    expect(zoomStateAt([SPEED, KAI], 320)!.scale).toBe(1.6);
    expect(zoomStateAt([SPEED, KAI], 150)!.scale).toBe(4.5);
  });
});

describe("zoom transform", () => {
  it("translates then scales from the top-left corner by one progress value", () => {
    expect(zoomTransform({ p: 0.5, scale: 1.6, tx: -200, ty: -20 })).toEqual({
      transformOrigin: "0 0",
      transform: "translate(-100.00px, -10.00px) scale(1.3000)",
    });
  });

  it("brings the studio's approved faces to 38 % of the height at the peak", () => {
    for (const [zoom, orientation] of [
      [KAI, "vertical"],
      [SPEED, "landscape"],
    ] as const) {
      const state = { p: 1, scale: zoom.scale, tx: zoom.tx_px, ty: zoom.ty_px };
      const [x0, y0, x1, y1] = zoomedBox(zoomContainer(orientation), zoom.face, state);
      expect((x0 + x1) / 2 / WIDTH).toBeCloseTo(0.5, 2);
      expect((y0 + y1) / 2 / HEIGHT).toBeCloseTo(0.38, 2);
    }
  });

  it("keeps a face that is inside at rest and at the peak inside at every frame", () => {
    for (const [zoom, orientation] of [
      [KAI, "vertical"],
      [SPEED, "landscape"],
    ] as const) {
      for (const f of frames(zoom)) {
        const [x0, y0, x1, y1] = zoomedBox(zoomContainer(orientation), zoom.face, zoomStateAt([zoom], f)!);
        expect(x0).toBeGreaterThanOrEqual(-0.5);
        expect(y0).toBeGreaterThanOrEqual(-0.5);
        expect(x1).toBeLessThanOrEqual(WIDTH + 0.5);
        expect(y1).toBeLessThanOrEqual(HEIGHT + 0.5);
      }
    }
  });

  it("keeps a full-frame clip covering the frame at every frame", () => {
    const whole = { x: 0, y: 0, w: 1, h: 1 };
    for (const f of frames(KAI)) {
      const [x0, y0, x1, y1] = zoomedBox(zoomContainer("vertical"), whole, zoomStateAt([KAI], f)!);
      expect(x0).toBeLessThanOrEqual(0);
      expect(y0).toBeLessThanOrEqual(0);
      expect(x1).toBeGreaterThanOrEqual(WIDTH);
      expect(y1).toBeGreaterThanOrEqual(HEIGHT);
    }
  });

  it("transforms the landscape window, not the frame", () => {
    expect(zoomContainer("landscape")).toEqual({
      x: (WIDTH - WINDOW_W) / 2,
      y: WINDOW_TOP,
      w: WINDOW_W,
      h: WINDOW_H,
    });
    expect(zoomContainer("vertical")).toEqual({ x: 0, y: 0, w: WIDTH, h: HEIGHT });
  });
});

describe("callout slots", () => {
  it("puts the upper slot at 20 % of the height, above the middle one", () => {
    expect(calloutCenterY("middle")).toBe(CALLOUT_CENTER_Y_PX);
    expect(calloutCenterY("upper")).toBe(CALLOUT_UPPER_CENTER_Y_PX);
    expect(CALLOUT_UPPER_CENTER_Y_PX).toBe(Math.round(HEIGHT * 0.2));
  });

  it("keeps an upper callout clear of the watermark's top row at its largest size", () => {
    const top = Math.max(...WATERMARK_SPOTS.filter((s) => s.y < HEIGHT * 0.3).map((s) => s.y));
    for (const tilt of [-4, 4]) {
      const [upperTop, upperBottom] = calloutExtent(CALLOUT_MAX_FONT_PX, tilt, CALLOUT_UPPER_CENTER_Y_PX);
      expect(upperTop).toBeGreaterThan(top + WATERMARK_ROW_PX);
      expect(upperBottom).toBeLessThan(HEIGHT * 0.26);
    }
  });
});

describe("zoom props", () => {
  it("accepts props stored before face zooms and fills the defaults", () => {
    const raw = plan();
    delete raw.zooms;
    for (const c of raw.callouts) delete c.slot;
    const props = parseCommentaryProps(raw);
    expect(props.zooms).toEqual([]);
    expect(props.callouts.map((c) => c.slot)).toEqual(["middle"]);
  });

  it("accepts a zoom inside a clip segment", () => {
    const raw = plan();
    raw.zooms = [KAI];
    expect(parseCommentaryProps(raw).zooms).toEqual([KAI]);
  });

  it.each([
    ["a zoom running into a card", [{ ...KAI, start_frame: 400 }], "inside one clip segment"],
    ["a zoom on a card", [{ ...KAI, start_frame: 460 }], "inside one clip segment"],
    ["overlapping zooms", [KAI, { ...KAI, start_frame: 320 }], "must not overlap"],
    ["unsorted zooms", [{ ...KAI, start_frame: 600 }, KAI], "must not overlap"],
    ["eases longer than the zoom", [{ ...KAI, ease_in_frames: 30, ease_out_frames: 20 }], "eases"],
    ["a scale past 5x", [{ ...KAI, scale: 5.5 }], "must be <= 5"],
    ["a zoom under the hook card", [{ ...KAI, start_frame: 50 }], "under the hook card"],
    ["a zoom running into the end card", [{ ...KAI, start_frame: 760 }], "end card"],
  ])("rejects %s", (_name, zooms, message) => {
    const raw = plan();
    raw.zooms = zooms;
    expect(() => parseCommentaryProps(raw)).toThrow(CommentaryValidationError);
    expect(() => parseCommentaryProps(raw)).toThrow(message);
  });

  it("holds the Python plan's zoom and upper callout, and accepts them", () => {
    const props = parseCommentaryProps(plan());
    expect(props.zooms).toHaveLength(1);
    expect(props.callouts.map((c) => c.slot)).toEqual(["upper"]);
  });

  it("rejects an upper callout under the hook card, not a middle one", () => {
    const raw = plan();
    raw.callouts[0] = { ...raw.callouts[0], start_s: 1.0, slot: "upper" };
    expect(() => parseCommentaryProps(raw)).toThrow("upper callout");
    raw.callouts[0].slot = "middle";
    expect(() => parseCommentaryProps(raw)).not.toThrow();
  });
});
