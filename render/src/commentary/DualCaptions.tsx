// Captions at 55-70 % of the height, one line at a time: our narration in yellow, the
// streamer's speech in white (the plan gives our line the band while it is shown). The
// word being spoken pops slightly.
import type React from "react";
import { AbsoluteFill, interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import { fitFontSize, secondsToFrame } from "../captionTiming";
import { FONT_STACK } from "../fonts";
import {
  CAPTION_BOTTOM_PX,
  CAPTION_MAX_FONT_PX,
  CAPTION_MIN_FONT_PX,
  CONTENT_W,
  SIDE_PX,
} from "./layout";
import { activeCaption, captionColor } from "./timeline";
import type { CaptionLine } from "./types";

export const DualCaptions: React.FC<{ captions: CaptionLine[] }> = ({ captions }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const t = frame / fps;
  const line = activeCaption(captions, t);
  if (line === undefined) {
    return null;
  }
  let wordIndex = -1;
  line.words.forEach((w, i) => {
    if (t >= w.start_s) wordIndex = i;
  });
  const enter = spring({
    frame: frame - secondsToFrame(line.start_s, fps),
    fps,
    config: { damping: 14, stiffness: 220, mass: 0.5 },
  });
  const chars = line.words.reduce((n, w) => n + w.text.length, 0) + line.words.length - 1;
  const fontSize = fitFontSize(chars, {
    maxWidth: CONTENT_W,
    maxSize: CAPTION_MAX_FONT_PX,
    minSize: CAPTION_MIN_FONT_PX,
    charWidthEm: 0.74,
  });
  const color = captionColor(line.speaker);
  return (
    <AbsoluteFill
      style={{
        justifyContent: "flex-end",
        alignItems: "center",
        paddingBottom: CAPTION_BOTTOM_PX,
        paddingLeft: SIDE_PX,
        paddingRight: SIDE_PX,
        pointerEvents: "none",
      }}
    >
      <div
        data-testid="caption-line"
        style={{
          display: "flex",
          flexWrap: "wrap",
          justifyContent: "center",
          columnGap: fontSize * 0.4,
          maxWidth: CONTENT_W,
          fontFamily: FONT_STACK,
          fontSize,
          lineHeight: 1.08,
          textAlign: "center",
          transform: `scale(${interpolate(enter, [0, 1], [0.82, 1])})`,
          opacity: interpolate(enter, [0, 1], [0.4, 1]),
        }}
      >
        {line.words.map((w, i) => {
          const active = i === wordIndex;
          const pop = active
            ? spring({
                frame: frame - secondsToFrame(w.start_s, fps),
                fps,
                config: { damping: 10, stiffness: 260, mass: 0.4 },
                durationInFrames: 6,
              })
            : 0;
          return (
            <span
              key={`${w.start_s}-${i}`}
              style={{
                display: "inline-block",
                color,
                fontWeight: 900,
                textTransform: "uppercase",
                letterSpacing: -0.5,
                WebkitTextStroke: "11px #000000",
                paintOrder: "stroke fill",
                textShadow: "0 8px 18px rgba(0,0,0,0.6)",
                transform: `scale(${active ? interpolate(pop, [0, 0.6, 1], [1, 1.12, 1.04]) : 1})`,
                whiteSpace: "nowrap",
              }}
            >
              {w.text}
            </span>
          );
        })}
      </div>
    </AbsoluteFill>
  );
};
