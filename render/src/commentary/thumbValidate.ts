// Validates CommentaryThumb props against the JSON Schema generated from pydantic
// (clipper.commentary.thumb), plus the rule of `ThumbProps._check` that JSON Schema cannot
// express (no '..' in a public path). Keep `semanticErrors` in sync with it.
import Ajv2020 from "ajv/dist/2020.js";
import schema from "../../schema/commentary_thumb.schema.json";
import type { ThumbProps } from "./types";

export class ThumbValidationError extends Error {
  readonly errors: string[];

  constructor(errors: string[]) {
    // One line, paths and rule messages only: the Python side reads it from stderr.
    super(`invalid thumbnail props: ${errors.join("; ")}`);
    this.name = "ThumbValidationError";
    this.errors = errors;
  }
}

type AjvCtor = typeof Ajv2020;
const AjvClass: AjvCtor = (Ajv2020 as unknown as { default?: AjvCtor }).default ?? Ajv2020;
const ajv = new AjvClass({ allErrors: true, useDefaults: true, strict: true });
const validateSchema = ajv.compile(schema);

const escapes = (path: string | null): boolean => path !== null && path.split("/").includes("..");

const semanticErrors = (props: ThumbProps): string[] =>
  [props.frame, props.icon].some(escapes) ? ["a public path must not contain '..' segments"] : [];

/** Validate raw props; returns a deep copy with defaults. Throws ThumbValidationError. */
export const parseThumbProps = (input: unknown): ThumbProps => {
  const candidate: unknown = structuredClone(input);
  if (!validateSchema(candidate)) {
    const errors = (validateSchema.errors ?? []).map(
      (e) => `${e.instancePath || "<root>"}: ${e.message ?? "invalid"}`,
    );
    throw new ThumbValidationError(errors);
  }
  const props = candidate as ThumbProps;
  const errors = semanticErrors(props);
  if (errors.length > 0) {
    throw new ThumbValidationError(errors);
  }
  return props;
};
