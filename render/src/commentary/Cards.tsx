// Script cards (a full-frame segment between clips), callout stamps (our `callout` lines,
// yellow, in the callout safe area of layout.ts) and the credit chip shown while a clip
// plays. Each is rendered inside its own Sequence, so frame 0 is its start.
import type React from "react";
import { AbsoluteFill, interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import { fitFontSize } from "../captionTiming";
import { FONT_STACK } from "../fonts";
import { HEIGHT } from "../types";
import {
  CALLOUT_CENTER_Y_PX,
  CALLOUT_MAX_FONT_PX,
  CALLOUT_MIN_FONT_PX,
  CALLOUT_SHADOW_PX,
  CALLOUT_STROKE_PX,
  CONTENT_W,
  CREDIT_BOTTOM_Y_PX,
  SIDE_PX,
} from "./layout";
import type { Palette } from "./types";

export const ScriptCard: React.FC<{ text: string; palette: Palette }> = ({ text, palette }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const enter = spring({ frame, fps, config: { damping: 13, stiffness: 200, mass: 0.6 } });
  const fontSize = fitFontSize(Math.min(text.length, 14), {
    maxWidth: CONTENT_W,
    maxSize: 150,
    minSize: 72,
    charWidthEm: 0.72,
  });
  return (
    <AbsoluteFill style={{ backgroundColor: "#0B0716", overflow: "hidden" }}>
      <AbsoluteFill
        style={{
          background: `radial-gradient(circle at 30% 30%, ${palette.accent}55 0%, transparent 55%),
            radial-gradient(circle at 75% 70%, ${palette.accent2}66 0%, transparent 60%), #0B0716`,
        }}
      />
      <AbsoluteFill
        style={{ alignItems: "center", justifyContent: "center", padding: `0 ${SIDE_PX}px` }}
      >
        <div
          data-testid="script-card"
          style={{
            fontFamily: FONT_STACK,
            fontWeight: 900,
            fontSize,
            lineHeight: 0.98,
            textAlign: "center",
            textTransform: "uppercase",
            color: palette.accent,
            WebkitTextStroke: "12px #0B0716",
            paintOrder: "stroke fill",
            textShadow: `0 14px 0 ${palette.accent2}`,
            transform: `scale(${interpolate(enter, [0, 1], [0.7, 1])}) rotate(-3deg)`,
            opacity: enter,
            overflowWrap: "break-word",
          }}
        >
          {text}
        </div>
      </AbsoluteFill>
    </AbsoluteFill>
  );
};

/** `centerY`: the slot's centre line (layout.calloutCenterY); the middle slot by default. */
export const CalloutStamp: React.FC<{
  text: string;
  durationInFrames: number;
  tilt: number;
  centerY?: number;
}> = ({ text, durationInFrames, tilt, centerY = CALLOUT_CENTER_Y_PX }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const enter = spring({ frame, fps, config: { damping: 9, stiffness: 240, mass: 0.5 } });
  const out = interpolate(frame, [durationInFrames - 4, durationInFrames], [1, 0], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const fontSize = fitFontSize(text.length, {
    maxWidth: CONTENT_W,
    maxSize: CALLOUT_MAX_FONT_PX,
    minSize: CALLOUT_MIN_FONT_PX,
    charWidthEm: 0.72,
  });
  return (
    <div
      style={{
        position: "absolute",
        top: centerY - CALLOUT_MAX_FONT_PX / 2,
        left: SIDE_PX,
        right: SIDE_PX,
        height: CALLOUT_MAX_FONT_PX,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
      }}
    >
      <div
        data-testid="callout"
        style={{
          fontFamily: FONT_STACK,
          fontWeight: 900,
          fontSize,
          lineHeight: 1,
          color: "#FFD400",
          textTransform: "uppercase",
          WebkitTextStroke: `${CALLOUT_STROKE_PX}px #000000`,
          paintOrder: "stroke fill",
          textShadow: `0 ${CALLOUT_SHADOW_PX}px 0 rgba(0,0,0,0.55)`,
          whiteSpace: "nowrap",
          opacity: out,
          transform: `rotate(${tilt}deg) scale(${interpolate(enter, [0, 1], [1.6, 1])})`,
        }}
      >
        {text}
      </div>
    </div>
  );
};

/** "Clip: twitch.tv/<login>" while the clip plays (spec, "Attribution"). */
export const CreditChip: React.FC<{ text: string; durationInFrames: number }> = ({
  text,
  durationInFrames,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const enter = spring({ frame, fps, config: { damping: 16, stiffness: 200, mass: 0.6 } });
  const out = interpolate(frame, [durationInFrames - 6, durationInFrames], [1, 0], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  return (
    <div
      data-testid="credit-chip"
      style={{
        position: "absolute",
        left: SIDE_PX - 30,
        bottom: HEIGHT - CREDIT_BOTTOM_Y_PX,
        display: "flex",
        alignItems: "center",
        gap: 14,
        fontFamily: FONT_STACK,
        fontWeight: 900,
        fontSize: 36,
        color: "#FFFFFF",
        backgroundColor: "rgba(0,0,0,0.78)",
        border: "3px solid rgba(255,255,255,0.35)",
        borderRadius: 999,
        padding: "12px 28px",
        whiteSpace: "nowrap",
        opacity: out,
        transform: `translateX(${interpolate(enter, [0, 1], [-60, 0])}px)`,
      }}
    >
      <div style={{ width: 18, height: 18, borderRadius: 9, backgroundColor: "#9146FF" }} />
      {text}
    </div>
  );
};
