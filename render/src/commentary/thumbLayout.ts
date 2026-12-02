// CommentaryThumb geometry (1080x1920 still). Feeds and the channel page may crop a 9:16
// thumbnail to its centre 1080x1350 (y 285-1635), so everything that must read stays there:
//   channel icon   top-left corner of the centre, from 325 px
//   landscape clip the Short's studio v5 window, 470-1055 px (layout.ts)
//   words          1091-1599 px, below the window, centred in that band
// The words are sized here, in plain arithmetic, so a test can prove they fit: each line's
// width is estimated from Montserrat Black's upper-case advance widths (a little wide on
// purpose), plus the outline.
import { HEIGHT, WIDTH } from "../types";
import { WINDOW_H, WINDOW_TOP } from "./layout";

export const SAFE_TOP_PX = (HEIGHT - 1350) / 2;
export const SAFE_BOTTOM_PX = SAFE_TOP_PX + 1350;

/** The channel icon: small, round, in the top-left corner of the centre. */
export const ICON_BOX = { left: 56, top: SAFE_TOP_PX + 40, size: 120 } as const;

const BAND_GAP_PX = 36;
/** The words' band: below the landscape window, inside the centre. */
export const TEXT_BAND = {
  top: WINDOW_TOP + WINDOW_H + BAND_GAP_PX,
  bottom: SAFE_BOTTOM_PX - BAND_GAP_PX,
} as const;
export const TEXT_SIDE_PX = 50;
export const TEXT_W = WIDTH - 2 * TEXT_SIDE_PX;
export const THUMB_MAX_FONT_PX = 220;
export const THUMB_MAX_LINES = 4;
export const THUMB_LINE_HEIGHT = 1.0;
/** The outline (WebkitTextStroke, half of it outside the glyph) and the hard drop shadow. */
export const THUMB_STROKE_PX = 16;
export const THUMB_SHADOW_PX = 12;

// Advance widths in em of Montserrat Black capitals, rounded up (W measured at about
// 1.2 em in a real render; most other capitals at 0.75-0.8 em).
const NARROW = new Set("I1!.,:;'|".split(""));
const WIDE = new Set(["M", "@", "%"]);
const charEm = (c: string): number => {
  if (c === " ") return 0.3;
  if (NARROW.has(c)) return 0.4;
  if (c === "W") return 1.25;
  if (WIDE.has(c)) return 1.05;
  return 0.84;
};

/** Estimated px width of an upper-case `line` at `fontSize`, with its outline. */
export const widthOf = (line: string, fontSize: number): number =>
  [...line].reduce((sum, c) => sum + charEm(c), 0) * fontSize + THUMB_STROKE_PX;

export type ThumbText = {
  /** Upper-case lines, top to bottom. */
  lines: string[];
  fontSize: number;
  /** Top of the first line box, px from the top of the frame. */
  top: number;
};

/** Every way to cut `words` into at most `max` lines, in order, fewer lines first. */
export const lineSplits = (words: string[], max: number): string[][] => {
  if (words.length === 0) return [[]];
  const out: string[][] = [];
  const cuts = words.length - 1;
  for (let mask = 0; mask < 1 << cuts; mask++) {
    const lines: string[] = [];
    let line = words[0]!;
    for (let i = 0; i < cuts; i++) {
      if (mask & (1 << i)) {
        lines.push(line);
        line = words[i + 1]!;
      } else {
        line += ` ${words[i + 1]!}`;
      }
    }
    lines.push(line);
    if (lines.length <= max) out.push(lines);
  }
  return out.sort((a, b) => a.length - b.length); // stable: same-count order is kept
};

const blockHeight = (lines: number, fontSize: number): number =>
  lines * fontSize * THUMB_LINE_HEIGHT + THUMB_STROKE_PX + THUMB_SHADOW_PX;

const ROOM = TEXT_BAND.bottom - TEXT_BAND.top;

/** The biggest whole px size `lines` fit the band at (width and height). */
export const fitSize = (lines: string[]): number => {
  const widest = Math.max(...lines.map((l) => widthOf(l.toUpperCase(), 1) - THUMB_STROKE_PX));
  const byWidth = (TEXT_W - THUMB_STROKE_PX) / widest;
  const byHeight = (ROOM - THUMB_STROKE_PX - THUMB_SHADOW_PX) / (lines.length * THUMB_LINE_HEIGHT);
  return Math.floor(Math.min(THUMB_MAX_FONT_PX, byWidth, byHeight));
};

/** The biggest size the words fit the band at, and the line breaks that give it (fewer
 * lines on a tie), centred in the band. */
export const thumbText = (text: string): ThumbText => {
  const words = text.toUpperCase().split(/\s+/).filter(Boolean);
  const room = ROOM;
  let best: { lines: string[]; fontSize: number } | null = null;
  for (const lines of lineSplits(words.slice(0, 8), THUMB_MAX_LINES)) {
    const fontSize = fitSize(lines);
    if (best === null || fontSize > best.fontSize) {
      best = { lines, fontSize }; // only a bigger size wins: on a tie fewer lines stay
    }
  }
  const { lines, fontSize } = best ?? { lines: [], fontSize: THUMB_MAX_FONT_PX };
  const height = blockHeight(lines.length, fontSize);
  const top = TEXT_BAND.top + (room - height) / 2 + THUMB_STROKE_PX / 2;
  return { lines, fontSize, top };
};

/** [top, bottom] px of the words: the line boxes, the outline and the drop shadow. */
export const textExtent = (layout: ThumbText): [number, number] => {
  const top = layout.top - THUMB_STROKE_PX / 2;
  return [top, top + blockHeight(layout.lines.length, layout.fontSize)];
};
