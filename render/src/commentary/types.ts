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

export type Callout = { text: string; start_s: number; duration_s: number };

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
};
