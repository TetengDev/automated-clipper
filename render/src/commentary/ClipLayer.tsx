// One streamer clip (rendered inside its Sequence, so frame 0 is the clip's start). A
// vertical Twitch clip fills the frame; a landscape one plays in the studio v5 window
// (WINDOW_W x WINDOW_H from WINDOW_TOP, rounded, ringed) over a blurred copy of itself.
// The clip's own audio is ducked under our lines and the end card.
import type React from "react";
import { AbsoluteFill, OffthreadVideo, staticFile, useVideoConfig } from "remotion";
import { BlurredBackdrop } from "../BlurredFill";
import { HEIGHT, WIDTH } from "../types";
import { WINDOW_H, WINDOW_TOP, WINDOW_W } from "./layout";
import { duckVolume } from "./timeline";
import type { ClipSegment, Duck } from "./types";

/** The studio v5 window a landscape clip plays in (rounded, ringed, shadowed). Its child
 * (the clip or, in the thumbnail still, its frame) fills it. */
export const ClipWindow: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <div
    style={{
      position: "absolute",
      top: WINDOW_TOP,
      left: (WIDTH - WINDOW_W) / 2,
      width: WINDOW_W,
      height: WINDOW_H,
      borderRadius: 28,
      overflow: "hidden",
      boxShadow: "0 30px 80px rgba(0,0,0,0.7), 0 0 0 4px rgba(255,255,255,0.85)",
    }}
  >
    {children}
  </div>
);

export const ClipLayer: React.FC<{ segment: ClipSegment; duck: Duck }> = ({ segment, duck }) => {
  const { fps } = useVideoConfig();
  const src = staticFile(segment.src);
  // The volume callback's frame counts from this clip's start; spans are on the Short.
  const volume = (f: number) => duckVolume(segment.at_s + f / fps, duck.spans, duck.gain);
  if (segment.orientation === "landscape") {
    return (
      <AbsoluteFill style={{ backgroundColor: "#05030a", overflow: "hidden" }}>
        <BlurredBackdrop src={src} trimBefore={0} brightness={0.45} />
        <ClipWindow>
          <OffthreadVideo
            src={src}
            volume={volume}
            style={{ width: "100%", height: "100%", objectFit: "cover" }}
          />
        </ClipWindow>
      </AbsoluteFill>
    );
  }
  return (
    <AbsoluteFill style={{ backgroundColor: "#05030a", overflow: "hidden" }}>
      <OffthreadVideo
        src={src}
        volume={volume}
        style={{ width: WIDTH, height: HEIGHT, objectFit: "cover" }}
      />
    </AbsoluteFill>
  );
};
