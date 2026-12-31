import type { Json, JsonObject } from "../types/api";

/**
 * Turns a tool's JSON Schema into simple form fields. Only the easy cases get
 * a dedicated control; anything else is edited as JSON. The gateway validates
 * the arguments against the full schema regardless, so this is a convenience,
 * not a control.
 */

export type FieldKind = "string" | "number" | "integer" | "boolean" | "enum" | "json";

export interface SchemaField {
  name: string;
  kind: FieldKind;
  required: boolean;
  description: string;
  enumValues?: Json[];
  defaultValue?: Json;
}

export type FieldValues = Record<string, string | boolean>;

function isObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function kindOf(property: JsonObject): FieldKind {
  if (Array.isArray(property.enum) && property.enum.length > 0) {
    return property.enum.every((v) => typeof v === "string" || typeof v === "number")
      ? "enum"
      : "json";
  }
  let type = property.type;
  if (Array.isArray(type)) {
    // ["string", "null"] is an optional string; anything wider falls back to JSON.
    const concrete = type.filter((t) => t !== "null");
    type = concrete.length === 1 ? concrete[0] : null;
  }
  if (type === "string" || type === "number" || type === "integer" || type === "boolean") {
    return type;
  }
  return "json";
}

/** Returns null when the schema is not a plain object-with-properties schema. */
export function fieldsFromSchema(schema: JsonObject | null | undefined): SchemaField[] | null {
  if (!isObject(schema)) return null;
  if (schema.type !== undefined && schema.type !== "object") return null;
  const properties = schema.properties;
  if (properties === undefined) return [];
  if (!isObject(properties)) return null;
  const required = new Set(
    Array.isArray(schema.required) ? schema.required.filter((r) => typeof r === "string") : [],
  );
  return Object.entries(properties).map(([name, raw]) => {
    const property = isObject(raw) ? raw : {};
    const kind = kindOf(property);
    const field: SchemaField = {
      name,
      kind,
      required: required.has(name),
      description: typeof property.description === "string" ? property.description : "",
    };
    if (kind === "enum") field.enumValues = property.enum as Json[];
    if (property.default !== undefined) field.defaultValue = property.default;
    return field;
  });
}

export function initialValues(fields: SchemaField[]): FieldValues {
  const values: FieldValues = {};
  for (const field of fields) {
    const d = field.defaultValue;
    if (field.kind === "boolean") values[field.name] = d === true;
    else if (d === undefined || d === null) values[field.name] = "";
    else values[field.name] = typeof d === "string" ? d : JSON.stringify(d);
  }
  return values;
}

export interface BuildResult {
  arguments: JsonObject;
  errors: Record<string, string>;
}

/** Converts form values to tool arguments. Empty optional fields are omitted. */
export function buildArguments(fields: SchemaField[], values: FieldValues): BuildResult {
  const args: JsonObject = {};
  const errors: Record<string, string> = {};
  for (const field of fields) {
    const raw = values[field.name];
    if (field.kind === "boolean") {
      // An untouched optional checkbox is omitted rather than sent as false.
      if (raw === true || field.required) args[field.name] = raw === true;
      continue;
    }
    const text = typeof raw === "string" ? raw : "";
    if (text.trim() === "" && field.kind !== "string") {
      if (field.required) errors[field.name] = "Required";
      continue;
    }
    if (text === "" && field.kind === "string") {
      if (field.required) errors[field.name] = "Required";
      continue;
    }
    switch (field.kind) {
      case "string":
        args[field.name] = text;
        break;
      case "number":
      case "integer": {
        const n = Number(text);
        if (!Number.isFinite(n)) errors[field.name] = "Must be a number";
        else if (field.kind === "integer" && !Number.isInteger(n))
          errors[field.name] = "Must be a whole number";
        else args[field.name] = n;
        break;
      }
      case "enum": {
        const match = field.enumValues?.find((v) => String(v) === text);
        if (match === undefined) errors[field.name] = "Not one of the allowed values";
        else args[field.name] = match;
        break;
      }
      case "json":
        try {
          args[field.name] = JSON.parse(text) as Json;
        } catch {
          errors[field.name] = "Must be valid JSON";
        }
        break;
    }
  }
  return { arguments: args, errors };
}

/** Parses the raw-JSON editor. Tool arguments must be a JSON object. */
export function parseRawArguments(text: string): { arguments?: JsonObject; error?: string } {
  if (text.trim() === "") return { arguments: {} };
  try {
    const parsed: unknown = JSON.parse(text);
    if (!isObject(parsed)) return { error: "Arguments must be a JSON object" };
    return { arguments: parsed };
  } catch (e) {
    return { error: e instanceof Error ? e.message : "Invalid JSON" };
  }
}
