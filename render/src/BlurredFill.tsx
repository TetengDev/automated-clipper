// `blurred_fill` layout: the source fit to width over a blurred, zoomed copy of itself.
// The background copy (`BlurredBackdrop`, geometry in ./backdrop) is rendered small,
// blurred, then scaled up past every edge of the frame, so the blur's soft edge never
// shows (blur hides the upscale anyway).
import type React from "react";
import { AbsoluteFill, OffthreadVideo, type VolumeProp } from "remotion";
import { BACKDROP_BLUR_PX, BACKDROP_OVERSCAN, BACKDROP_SCALE } from "./backdrop";
import { HEIGHT, WIDTH } from "./types";

/** The muted, blurred, darkened copy that fills the whole frame. */
export const BlurredBackdrop: React.FC<{ src: string; trimBefore: number; brightness?: number }> = ({
  src,
  trimBefore,
  brightness = 0.6,
}) => {
  const w = WIDTH / BACKDROP_SCALE;
  const h = HEIGHT / BACKDROP_SCALE;
  return (
    <div
      style={{
        position: "absolute",
        left: (WIDTH - w) / 2,
        top: (HEIGHT - h) / 2,
        width: w,
        height: h,
        transform: `scale(${BACKDROP_SCALE * BACKDROP_OVERSCAN})`,
        transformOrigin: "50% 50%",
      }}
    >
      <OffthreadVideo
        src={src}
        trimBefore={trimBefore}
        muted
        style={{
          width: "100%",
          height: "100%",
          objectFit: "cover",
          filter: `blur(${BACKDROP_BLUR_PX}px) brightness(${brightness}) saturate(1.2)`,
        }}
      />
    </div>
  );
};

/** `volume`: the foreground's audio gain (CommentaryShort ducks it); unset is full volume. */
export const BlurredFill: React.FC<{ src: string; trimBefore: number; volume?: VolumeProp }> = ({
  src,
  trimBefore,
  volume,
}) => {
  return (
    <AbsoluteFill style={{ backgroundColor: "#000", overflow: "hidden" }}>
      <BlurredBackdrop src={src} trimBefore={trimBefore} />
      <AbsoluteFill style={{ justifyContent: "center", alignItems: "center" }}>
        <OffthreadVideo
          src={src}
          trimBefore={trimBefore}
          volume={volume}
          style={{ width: "100%", height: "100%", objectFit: "contain" }}
        />
      </AbsoluteFill>
    </AbsoluteFill>
  );
};
