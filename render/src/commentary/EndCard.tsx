// End card: an overlay on the last END_CARD_S seconds of the Short (it adds no time; the
// clip's audio is ducked under it). Brand icon pop, channel name, a SUBSCRIBE pill, all
// between END_CARD_TOP_PX and END_CARD_BOTTOM_PX: clear of the watermark spots and the
// caption band. Rendered inside its Sequence.
import type React from "react";
import { AbsoluteFill, Img, interpolate, spring, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import { FONT_STACK } from "../fonts";
import { END_CARD_TOP_PX } from "./layout";
import type { Palette } from "./types";

export const EndCard: React.FC<{ channel: string; icon: string; palette: Palette }> = ({
  channel,
  icon,
  palette,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const bg = interpolate(frame, [0, 5], [0, 1], { extrapolateRight: "clamp" });
  const pop = spring({ frame: frame - 2, fps, config: { damping: 10, stiffness: 180, mass: 0.6 } });
  const button = spring({ frame: frame - 8, fps, config: { damping: 11, stiffness: 200, mass: 0.6 } });
  return (
    <AbsoluteFill>
      <AbsoluteFill
        style={{
          opacity: bg,
          background: `radial-gradient(circle at 50% 30%, ${palette.accent2}55 0%, transparent 55%), rgba(8,5,18,0.9)`,
        }}
      />
      <AbsoluteFill data-testid="end-card" style={{ alignItems: "center", paddingTop: END_CARD_TOP_PX }}>
        <Img
          src={staticFile(icon)}
          style={{
            width: 270,
            height: 270,
            borderRadius: "50%",
            boxShadow: `0 20px 60px ${palette.accent}88`,
            transform: `scale(${pop}) rotate(${interpolate(pop, [0, 1], [-25, 0])}deg)`,
          }}
        />
        <div
          style={{
            marginTop: 28,
            fontFamily: FONT_STACK,
            fontWeight: 900,
            fontSize: 80,
            color: "#FFFFFF",
            textShadow: "0 8px 24px rgba(0,0,0,0.6)",
            opacity: pop,
            whiteSpace: "nowrap",
          }}
        >
          {channel}
        </div>
        <div
          style={{
            marginTop: 26,
            fontFamily: FONT_STACK,
            fontWeight: 900,
            fontSize: 60,
            color: "#FFFFFF",
            backgroundColor: "#FF0033",
            borderRadius: 26,
            padding: "18px 48px",
            transform: `scale(${button})`,
            boxShadow: "0 16px 50px rgba(255,0,51,0.5)",
          }}
        >
          SUBSCRIBE
        </div>
      </AbsoluteFill>
    </AbsoluteFill>
  );
};
