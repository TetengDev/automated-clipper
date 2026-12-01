// Pure timing helpers of the CommentaryShort composition (unit-tested; no React imports).
import { interpolate } from "remotion";
import { WATERMARK_SPOTS, type WatermarkSpot } from "./layout";
import type { CaptionLine, CommentaryProps, Segment, Span } from "./types";

/** Seconds -> whole frames, half up (Python's clipper.edl.frames). */
export const toFrames = (seconds: number, fps: number): number => Math.round(seconds * fps);

export type SegmentFrames = { from: number; durationInFrames: number };

/** Each segment on whole frames, cut at the rounded boundaries so none gap or overlap. */
export const segmentFrames = (segments: readonly Segment[], fps: number): SegmentFrames[] =>
  segments.map((seg) => {
    const from = toFrames(seg.at_s, fps);
    return { from, durationInFrames: Math.max(1, toFrames(seg.at_s + seg.duration_s, fps) - from) };
  });

export const totalFrames = (props: CommentaryProps, fps: number): number =>
  Math.max(1, toFrames(props.duration_s, fps));

const ATTACK_S = 0.12;
const RELEASE_S = 0.25;

/** The clips' audio gain at `t`: `gain` inside a span, ramping in over ATTACK_S before it
 *  and out over RELEASE_S after it, 1 elsewhere. */
export const duckVolume = (t: number, spans: readonly Span[], gain: number): number => {
  let volume = 1;
  for (const span of spans) {
    if (t < span.start_s - ATTACK_S || t > span.end_s + RELEASE_S) {
      continue;
    }
    const g = interpolate(
      t,
      [span.start_s - ATTACK_S, span.start_s, span.end_s, span.end_s + RELEASE_S],
      [1, gain, gain, 1],
      { extrapolateLeft: "clamp", extrapolateRight: "clamp" },
    );
    volume = Math.min(volume, g);
  }
  return volume;
};

/** The caption line on screen at `t`, if any (lines never overlap). */
export const activeCaption = (
  captions: readonly CaptionLine[],
  t: number,
): CaptionLine | undefined => captions.find((c) => t >= c.start_s && t < c.end_s);

export const captionColor = (speaker: CaptionLine["speaker"]): string =>
  speaker === "ours" ? "#FFD400" : "#FFFFFF";

const FADE_S = 0.3;

/** Where the watermark is at `frame` and how visible: it fades out, jumps to the next spot
 *  and fades in every `intervalS`; never faded at the very start or end. */
export const watermarkAt = (
  frame: number,
  fps: number,
  intervalS: number,
  durationInFrames: number,
): { spot: WatermarkSpot; opacity: number } => {
  const interval = Math.max(1, Math.round(intervalS * fps));
  const fade = Math.max(1, Math.round(FADE_S * fps));
  const index = Math.floor(frame / interval);
  const local = frame - index * interval;
  const spot = WATERMARK_SPOTS[index % WATERMARK_SPOTS.length]!;
  const fadeIn =
    index === 0 ? 1 : interpolate(local, [0, fade], [0, 1], { extrapolateRight: "clamp" });
  const last = (index + 1) * interval >= durationInFrames;
  const fadeOut = last
    ? 1
    : interpolate(local, [interval - fade, interval], [1, 0], { extrapolateLeft: "clamp" });
  return { spot, opacity: fadeIn * fadeOut };
};
