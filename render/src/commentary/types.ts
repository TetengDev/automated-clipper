// TypeScript mirror of clipper.commentary.render_plan.CommentaryProps
// (src/clipper/commentary/render_plan.py). ../../schema/commentary.schema.json is generated
// from pydantic and is what the props are validated against. Every time is in seconds on
// the Short's timeline; the components round to whole frames (timeline.ts).
import type { HookStyle } from "../types";

export type PaletteName = "yellow" | "cyan" | "purple";

export type Palette = { name: PaletteName; accent: string; accent2: string; ink: string };

/** A streamer clip, pre-cut to start at 0, served from the public dir. */
export type ClipSegment = {
  kind: "clip";
  src: string;
  at_s: number;
  duration_s: number;
  /** vertical: full-frame; landscape: over a blurred copy of itself. */
  orientation: "vertical" | "landscape";
  /** "Clip: twitch.tv/<login>", shown while the clip plays. */
  credit: string;
};

/** A full-frame script card between clips. */
export type CardSegment = { kind: "card"; at_s: number; duration_s: number; text: string };

export type Segment = ClipSegment | CardSegment;

export type CommentaryHook = { text: string; style: HookStyle; duration_s: number };

export type CaptionWord = { text: string; start_s: number; end_s: number };

/** One caption line: `ours` in yellow, `streamer` in white. */
export type CaptionLine = {
  speaker: "ours" | "streamer";
  start_s: number;
  end_s: number;
  words: CaptionWord[];
};

/** `middle`: centred at 33 % of the height; `upper`: at 20 %, moved off a face (CLP-148b). */
export type CalloutSlot = "middle" | "upper";

export type Callout = { text: string; start_s: number; duration_s: number; slot: CalloutSlot };

/** A face, in fractions of what a zoom transforms (the frame, or the landscape window). */
export type FaceBox = { x: number; y: number; w: number; h: number };

/**
 * A face zoom (CLP-148b, clipper.commentary.face_zoom): over `duration_frames` from
 * `start_frame` (frames of the Short), the clip container (a vertical clip's full frame,
 * a landscape clip's window) eases to `translate(tx_px, ty_px) scale(scale)` with
 * transform-origin 0 0 over `ease_in_frames`, holds, and eases back over `ease_out_frames`.
 */
export type Zoom = {
  start_frame: number;
  duration_frames: number;
  ease_in_frames: number;
  ease_out_frames: number;
  scale: number;
  tx_px: number;
  ty_px: number;
  face: FaceBox;
};

export type Span = { start_s: number; end_s: number };

export type Duck = { gain: number; spans: Span[] };

export type Sfx = { src: string; at_s: number; volume: number };

export type WatermarkProps = { icon: string; text: string; interval_s: number; opacity: number };

export type EndCardProps = { start_s: number; duration_s: number; channel: string; icon: string };

export type CommentaryProps = {
  schema_version: 1;
  duration_s: number;
  palette: Palette;
  segments: Segment[];
  hook: CommentaryHook | null;
  captions: CaptionLine[];
  callouts: Callout[];
  narration: string | null;
  duck: Duck;
  sfx: Sfx[];
  watermark: WatermarkProps | null;
  end_card: EndCardProps | null;
  progress_bar: boolean;
  /** Face zooms in time order (none in props stored before CLP-148b part 2). */
  zooms: Zoom[];
};

/** Props of the `CommentaryThumb` still (CLP-148b): mirror of
 * clipper.commentary.thumb.ThumbProps (../../schema/commentary_thumb.schema.json). */
export type ThumbProps = {
  schema_version: 1;
  /** The background frame, a still image in the public dir. */
  frame: string;
  /** vertical: full-frame; landscape: in the window over a blurred copy (as the Short). */
  orientation: "vertical" | "landscape";
  /** 2-4 words, at most 24 characters. */
  text: string;
  palette: Palette;
  /** The channel icon in the public dir; null shows none. */
  icon: string | null;
};
