import { describe, expect, it } from "vitest";

import { parseKeyValueLines } from "./format";
import type { FieldValues } from "./schemaForm";
import { buildArguments, fieldsFromSchema, initialValues, parseRawArguments } from "./schemaForm";

const schema = {
  type: "object",
  properties: {
    name: { type: "string", description: "Who" },
    count: { type: "integer", default: 3 },
    ratio: { type: "number" },
    force: { type: "boolean" },
    mode: { enum: ["fast", "safe"] },
    nickname: { type: ["string", "null"] },
    tags: { type: "array", items: { type: "string" } },
  },
  required: ["name", "count"],
};

describe("fieldsFromSchema", () => {
  it("maps simple property types and falls back to JSON for the rest", () => {
    const fields = fieldsFromSchema(schema)!;
    expect(fields.map((f) => [f.name, f.kind, f.required])).toEqual([
      ["name", "string", true],
      ["count", "integer", true],
      ["ratio", "number", false],
      ["force", "boolean", false],
      ["mode", "enum", false],
      ["nickname", "string", false],
      ["tags", "json", false],
    ]);
    expect(fields[0].description).toBe("Who");
  });

  it("handles schemas with no properties and non-object schemas", () => {
    expect(fieldsFromSchema({ type: "object" })).toEqual([]);
    expect(fieldsFromSchema({})).toEqual([]);
    expect(fieldsFromSchema({ type: "array" })).toBeNull();
    expect(fieldsFromSchema(null)).toBeNull();
  });
});

describe("buildArguments", () => {
  const fields = fieldsFromSchema(schema)!;

  it("uses defaults, converts types and omits empty optional fields", () => {
    const values: FieldValues = { ...initialValues(fields), name: "Ada", ratio: "0.5", mode: "safe", tags: '["a"]' };
    expect(values.count).toBe("3");
    expect(buildArguments(fields, values)).toEqual({
      arguments: { name: "Ada", count: 3, ratio: 0.5, mode: "safe", tags: ["a"] },
      errors: {},
    });
  });

  it("reports missing and malformed values per field", () => {
    const { errors } = buildArguments(fields, {
      name: "",
      count: "1.5",
      ratio: "abc",
      force: false,
      mode: "other",
      nickname: "",
      tags: "[",
    });
    expect(errors).toEqual({
      name: "Required",
      count: "Must be a whole number",
      ratio: "Must be a number",
      mode: "Not one of the allowed values",
      tags: "Must be valid JSON",
    });
  });

  it("sends booleans only when set or required", () => {
    const f = fieldsFromSchema({
      properties: { a: { type: "boolean" }, b: { type: "boolean" } },
      required: ["b"],
    })!;
    expect(buildArguments(f, { a: false, b: false }).arguments).toEqual({ b: false });
    expect(buildArguments(f, { a: true, b: true }).arguments).toEqual({ a: true, b: true });
  });
});

describe("parsers", () => {
  it("accepts only JSON objects as raw arguments", () => {
    expect(parseRawArguments("")).toEqual({ arguments: {} });
    expect(parseRawArguments('{"a": 1}')).toEqual({ arguments: { a: 1 } });
    expect(parseRawArguments("[1]").error).toBe("Arguments must be a JSON object");
    expect(parseRawArguments("{").error).toBeTruthy();
  });

  it("parses KEY=value lines, keeping '=' inside values", () => {
    expect(parseKeyValueLines("A=1\n\nAuthorization=Bearer x=y\n")).toEqual({
      values: { A: "1", Authorization: "Bearer x=y" },
    });
    expect(parseKeyValueLines("novalue").error).toContain("KEY=value");
  });
});
