// One streamer clip (rendered inside its Sequence, so frame 0 is the clip's start). A
// vertical Twitch clip fills the frame; a landscape one plays in the studio v5 window
// (WINDOW_W x WINDOW_H from WINDOW_TOP, rounded, ringed) over a blurred copy of itself.
// The clip's own audio is ducked under our lines and the end card.
// A face zoom (CLP-148b, ./zoom.ts) moves and scales the vertical clip's full frame, or the
// landscape window itself, so the window grows and slides over the blurred fill and a
// corner facecam can still land centred.
import type React from "react";
import { AbsoluteFill, OffthreadVideo, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import { BlurredBackdrop } from "../BlurredFill";
import { HEIGHT, WIDTH } from "../types";
import { WINDOW_H, WINDOW_TOP, WINDOW_W } from "./layout";
import { duckVolume } from "./timeline";
import type { ClipSegment, Duck, Zoom } from "./types";
import { zoomStateAt, zoomTransform } from "./zoom";

/** The studio v5 window a landscape clip plays in (rounded, ringed, shadowed). Its child
 * (the clip or, in the thumbnail still, its frame) fills it. `zoom` is a face zoom's
 * transform of the window (none in the thumbnail). */
export const ClipWindow: React.FC<{ children: React.ReactNode; zoom?: React.CSSProperties }> = ({
  children,
  zoom,
}) => (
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
      ...zoom,
    }}
  >
    {children}
  </div>
);

/** `zooms` are the Short's face zooms (frames of the Short); `fromFrame` is where this
 * clip's Sequence starts, as its frames count from 0. */
export const ClipLayer: React.FC<{
  segment: ClipSegment;
  duck: Duck;
  zooms?: readonly Zoom[];
  fromFrame?: number;
}> = ({ segment, duck, zooms = [], fromFrame = 0 }) => {
  const { fps } = useVideoConfig();
  const frame = useCurrentFrame();
  const state = zoomStateAt(zooms, fromFrame + frame);
  const zoom = state === null ? undefined : zoomTransform(state);
  const src = staticFile(segment.src);
  // The volume callback's frame counts from this clip's start; spans are on the Short.
  const volume = (f: number) => duckVolume(segment.at_s + f / fps, duck.spans, duck.gain);
  if (segment.orientation === "landscape") {
    return (
      <AbsoluteFill style={{ backgroundColor: "#05030a", overflow: "hidden" }}>
        <BlurredBackdrop src={src} trimBefore={0} brightness={0.45} />
        <ClipWindow zoom={zoom}>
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
      <AbsoluteFill style={zoom}>
        <OffthreadVideo
          src={src}
          volume={volume}
          style={{ width: WIDTH, height: HEIGHT, objectFit: "cover" }}
        />
      </AbsoluteFill>
    </AbsoluteFill>
  );
};
