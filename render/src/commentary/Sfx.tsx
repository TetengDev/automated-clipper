// Synthesized sound effects (clipper.commentary.sfx writes them into the public dir), each
// at its planned time and volume (quieter under our voice).
import type React from "react";
import { Audio, Sequence, staticFile, useVideoConfig } from "remotion";
import { toFrames } from "./timeline";
import type { Sfx } from "./types";

export const SfxTrack: React.FC<{ sfx: Sfx[] }> = ({ sfx }) => {
  const { fps } = useVideoConfig();
  return (
    <>
      {sfx.map((s, i) => (
        <Sequence key={`sfx-${i}`} from={toFrames(s.at_s, fps)} layout="none">
          <Audio src={staticFile(s.src)} volume={s.volume} />
        </Sequence>
      ))}
    </>
  );
};
