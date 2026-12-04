// Face zooms (CLP-148b part 2): the pure transform maths (unit-tested; no React). Ported
// from the studio v5 sample (ShortV5.tsx `zoomAt`, ClipV5.tsx `faceTransform`).
//
// One eased progress value `p` (0 at rest, 1 at the peak) drives translate and scale
// together, linearly, with transform-origin 0 0. Every point of the container therefore
// moves on a straight line between its rest and peak positions: a face box inside the
// frame at rest and at the peak is inside at every frame between, and a full-frame clip
// that covers the frame at both ends covers it throughout. clipper.commentary.face_zoom
// checks those two ends when it plans the zoom.
import type React from "react";
import { Easing } from "remotion";
import { HEIGHT, WIDTH } from "../types";
import { WINDOW_H, WINDOW_TOP, WINDOW_W } from "./layout";
import type { ClipSegment, FaceBox, Zoom } from "./types";

const ease = Easing.inOut(Easing.cubic);

/** The zoom on screen at one frame: eased progress and the peak transform (px). */
export type ZoomState = { p: number; scale: number; tx: number; ty: number };

/** The zoom state at `frame` (frames of the Short), or null when no zoom is on screen. */
export const zoomStateAt = (zooms: readonly Zoom[], frame: number): ZoomState | null => {
  for (const z of zooms) {
    const end = z.start_frame + z.duration_frames;
    if (frame < z.start_frame || frame >= end) {
      continue;
    }
    const t =
      frame < z.start_frame + z.ease_in_frames
        ? (frame - z.start_frame) / z.ease_in_frames
        : frame >= end - z.ease_out_frames
          ? (end - frame) / z.ease_out_frames
          : 1;
    return { p: ease(Math.min(1, Math.max(0, t))), scale: z.scale, tx: z.tx_px, ty: z.ty_px };
  }
  return null;
};

/** The CSS that applies `state` to its container. */
export const zoomTransform = (state: ZoomState): React.CSSProperties => ({
  transformOrigin: "0 0",
  transform: `translate(${(state.tx * state.p).toFixed(2)}px, ${(state.ty * state.p).toFixed(2)}px) scale(${(1 + (state.scale - 1) * state.p).toFixed(4)})`,
});

export type Rect = { x: number; y: number; w: number; h: number };

/** What a zoom transforms, in frame px: the whole frame for a vertical clip, the 16:9
 * window for a landscape one (it grows and slides over the blurred fill). */
export const zoomContainer = (orientation: ClipSegment["orientation"]): Rect =>
  orientation === "landscape"
    ? { x: (WIDTH - WINDOW_W) / 2, y: WINDOW_TOP, w: WINDOW_W, h: WINDOW_H }
    : { x: 0, y: 0, w: WIDTH, h: HEIGHT };

/** Where `box` (fractions of `container`) is in frame px under `state`: [x0, y0, x1, y1]. */
export const zoomedBox = (
  container: Rect,
  box: FaceBox,
  state: ZoomState,
): [number, number, number, number] => {
  const s = 1 + (state.scale - 1) * state.p;
  const x0 = container.x + state.tx * state.p + s * box.x * container.w;
  const y0 = container.y + state.ty * state.p + s * box.y * container.h;
  return [x0, y0, x0 + s * box.w * container.w, y0 + s * box.h * container.h];
};
