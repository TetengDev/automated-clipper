// CommentaryShort frame geometry (1080x1920), from the studio v5 look. Bands, top to bottom:
//   watermark top row   9-12 %  (left or right; the third spot is the left edge at 49-52 %)
//   hook card           from 14 %
//   end card content    17-45 %
//   callouts            27-39 %  (yellow stamps; the centre is 33 %; safe area below)
//   upper callouts      15-26 %  (centre 20 %: a callout moved off a zoomed face, CLP-148b)
//   landscape window    24.5-55 % (studio v5: 1040 px wide, 16:9, from 470 px), over a
//                       blurred fill
//   captions            55-70 %  (white streamer, yellow us; bottom edge at 70 %)
//   credit chip         74.5-78 %
// The watermark never enters 55-78 % (captions and credit chip; owner, 2026-11-29).
import { HEIGHT, WIDTH } from "../types";

export const SIDE_PX = 90;
export const CONTENT_W = WIDTH - 2 * SIDE_PX;

export const CAPTION_BOTTOM_PX = Math.round(HEIGHT * 0.3);
export const CAPTION_MAX_FONT_PX = 100;
export const CAPTION_MIN_FONT_PX = 64;
export const CAPTION_MAX_ROWS = 2;


export const CREDIT_BOTTOM_Y_PX = 1500;

export const END_CARD_TOP_PX = 330;
export const END_CARD_BOTTOM_PX = 860;

export const WATERMARK_ROW_PX = 64;
export const WATERMARK_TOP_Y_PX = Math.round(HEIGHT * 0.09);
export const WATERMARK_MID_Y_PX = Math.round(HEIGHT * 0.49);
export const WATERMARK_EDGE_PX = 40;

/** `x` px in from the `align` edge, `y` px from the top (row top). */
export type WatermarkSpot = { align: "left" | "right"; x: number; y: number };

/** Visited in order, one per interval, looping: top-left, top-right, left edge. */
export const WATERMARK_SPOTS: readonly WatermarkSpot[] = [
  { align: "left", x: SIDE_PX, y: WATERMARK_TOP_Y_PX },
  { align: "right", x: SIDE_PX, y: WATERMARK_TOP_Y_PX },
  { align: "left", x: WATERMARK_EDGE_PX, y: WATERMARK_MID_Y_PX },
];

/** The 16:9 window a landscape clip plays in, over its blurred copy (studio v5). */
export const WINDOW_W = 1040;
export const WINDOW_H = Math.round((WINDOW_W * 9) / 16);
export const WINDOW_TOP = 470;

/** Callout stamps stay in this band at any size and tilt: inside the landscape window,
 * and above 39 % of the height, where a stacked vertical clip (facecam over gameplay)
 * usually has its seam. */
export const CALLOUT_SAFE_TOP_PX = WINDOW_TOP + 24;
export const CALLOUT_SAFE_BOTTOM_PX = Math.floor(HEIGHT * 0.39);
export const CALLOUT_CENTER_Y_PX = Math.round(HEIGHT * 0.33);
/** A callout over a face (a zoomed face sits at 38 %) moves up here when that clears it
 * (clipper.commentary.face_zoom.callout_slots): below the watermark's top row. */
export const CALLOUT_UPPER_CENTER_Y_PX = Math.round(HEIGHT * 0.2);
export const CALLOUT_MAX_FONT_PX = 130;
export const CALLOUT_MIN_FONT_PX = 64;
export const CALLOUT_STROKE_PX = 12;
export const CALLOUT_SHADOW_PX = 10;

/** The centre line of a callout in `slot`. */
export const calloutCenterY = (slot: "middle" | "upper"): number =>
  slot === "upper" ? CALLOUT_UPPER_CENTER_Y_PX : CALLOUT_CENTER_Y_PX;

/** [top, bottom] px of a settled callout of `fontSize` px tilted `tiltDeg`, centred on
 * `centerY`: half its line box, half its stroke, its drop shadow (below) and the rise of a
 * CONTENT_W-wide line turned by the tilt. */
export const calloutExtent = (
  fontSize: number,
  tiltDeg: number,
  centerY: number = CALLOUT_CENTER_Y_PX,
): [number, number] => {
  const rise = Math.abs(Math.sin((tiltDeg * Math.PI) / 180)) * (CONTENT_W / 2);
  const half = fontSize / 2 + CALLOUT_STROKE_PX / 2 + rise;
  return [centerY - half, centerY + half + CALLOUT_SHADOW_PX];
};
