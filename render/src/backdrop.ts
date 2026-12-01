// Geometry of the blurred backdrop (`BlurredFill`, CommentaryShort's landscape window).
// The copy is rendered at 1/BACKDROP_SCALE size, blurred, then scaled up around the frame
// centre to BACKDROP_OVERSCAN times the frame, so the CSS blur runs on 1/16th of the pixels
// and its soft, darkened edge (the blur pulls in transparent pixels from outside the copy)
// lands outside the frame on every side.
import { HEIGHT, WIDTH } from "./types";

export const BACKDROP_SCALE = 4;
export const BACKDROP_BLUR_PX = 6;
export const BACKDROP_OVERSCAN = 1.3;

/** Output px over which the copy's edge fades: about 3 sigma of the blur, scaled up. */
export const BACKDROP_FALLOFF_PX = 3 * BACKDROP_BLUR_PX * BACKDROP_SCALE * BACKDROP_OVERSCAN;

export type Box = { left: number; top: number; width: number; height: number };

/** Where the scaled-up copy lands on the frame (px; negative is off-frame). */
export const backdropBox = (): Box => {
  const width = WIDTH * BACKDROP_OVERSCAN;
  const height = HEIGHT * BACKDROP_OVERSCAN;
  return { left: (WIDTH - width) / 2, top: (HEIGHT - height) / 2, width, height };
};
