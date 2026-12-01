// Burned-in anti-copy watermark (CLP-155 icon + the channel's text), the top layer for the
// whole Short. Every `interval_s` it fades out, jumps to the next spot and fades in, so a
// static crop or blur box cannot remove it. The spots stay out of 55-78 % of the height.
// Only rendered when the channel turns it on (props.watermark is null otherwise).
import type React from "react";
import { AbsoluteFill, Img, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import { FONT_STACK } from "../fonts";
import { WATERMARK_ROW_PX } from "./layout";
import { watermarkAt } from "./timeline";
import type { WatermarkProps } from "./types";

export const Watermark: React.FC<WatermarkProps> = ({ icon, text, interval_s, opacity }) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const { spot, opacity: visible } = watermarkAt(frame, fps, interval_s, durationInFrames);
  const size = WATERMARK_ROW_PX;
  const fontSize = Math.round(size * 0.56);
  return (
    <AbsoluteFill style={{ pointerEvents: "none" }}>
      <div
        data-testid="watermark"
        style={{
          position: "absolute",
          top: spot.y,
          ...(spot.align === "left" ? { left: spot.x } : { right: spot.x }),
          height: size,
          display: "flex",
          flexDirection: spot.align === "right" ? "row-reverse" : "row",
          alignItems: "center",
          gap: Math.round(size * 0.22),
          opacity: opacity * visible,
        }}
      >
        <Img
          src={staticFile(icon)}
          style={{ width: size, height: size, borderRadius: "50%", boxShadow: "0 2px 10px rgba(0,0,0,0.65)" }}
        />
        <div
          style={{
            fontFamily: FONT_STACK,
            fontWeight: 900,
            fontSize,
            lineHeight: 1,
            letterSpacing: 0.5,
            color: "#FFFFFF",
            WebkitTextStroke: `${Math.round(fontSize / 5)}px #0B0716`,
            paintOrder: "stroke fill",
            textShadow: "0 2px 8px rgba(0,0,0,0.85)",
            whiteSpace: "nowrap",
          }}
        >
          {text}
        </div>
      </div>
    </AbsoluteFill>
  );
};
