// Suggested questions for screen 3 (Issue #24; US-03, RC-14). They come from fixed templates
// over the loaded dataset's schema and business terms, entirely in the browser: no model call,
// no API call. Each suggestion lists the columns and terms it uses, and is shown only if every
// one of them exists in the loaded schema and terms.
import type { Dataset, SemanticLayer } from "./api";

export interface Suggestion {
  question: string;
  /** What it is built from, shown under the question ("uses region · revenue"). */
  basis: string;
  columns: { table: string; column: string }[];
  terms: string[];
}

interface Col {
  table: string;
  name: string;
  kind: "number" | "text" | "date" | "other";
  hasExamples: boolean;
}

const MAX_SUGGESTIONS = 3;

function kindOf(type: string): Col["kind"] {
  const t = type.toUpperCase();
  if (/^(TINYINT|SMALLINT|INTEGER|BIGINT|HUGEINT|UTINYINT|USMALLINT|UINTEGER|UBIGINT|DOUBLE|FLOAT|REAL|DECIMAL)/.test(t)) {
    return "number";
  }
  if (t.startsWith("VARCHAR")) return "text";
  if (t.startsWith("DATE") || t.startsWith("TIMESTAMP")) return "date";
  return "other";
}

const human = (name: string) => name.replace(/_/g, " ").toLowerCase();
const isId = (name: string) => /(^id$|_id$|^id_)/i.test(name);

function columnsOf(dataset: Dataset): Col[] {
  return dataset.tables.flatMap((table) =>
    table.columns.map((c) => ({
      table: table.name,
      name: c.name,
      kind: kindOf(c.type),
      hasExamples: (dataset.examples[table.name]?.[c.name] ?? []).length > 0,
    })),
  );
}

function hasTerm(layer: SemanticLayer | null, name: string): boolean {
  return !!layer?.terms.some((t) => t.name.toLowerCase() === name);
}

/** True when every column and term the suggestion uses is in the loaded schema and terms. */
export function checkAgainstSchema(s: Suggestion, dataset: Dataset, layer: SemanticLayer | null): boolean {
  const columnsOk = s.columns.every(({ table, column }) =>
    dataset.tables.some((t) => t.name === table && t.columns.some((c) => c.name === column)),
  );
  return columnsOk && s.terms.every((term) => hasTerm(layer, term));
}

/** Up to three template questions for this dataset, each checked against its schema. */
export function buildSuggestions(dataset: Dataset, layer: SemanticLayer | null): Suggestion[] {
  const cols = columnsOf(dataset).filter((c) => !isId(c.name));
  const numbers = cols.filter((c) => c.kind === "number");
  const num =
    numbers.find((c) => /(amount|revenue|sales|spend|paid|income|salary|cost|price|total|value)/i.test(c.name)) ??
    numbers[0];
  // A grouping column: text with repeated values (the loader keeps examples for those).
  const cat =
    cols.find((c) => c.kind === "text" && c.hasExamples && /(region|segment|city|status|category|country|type)/i.test(c.name)) ??
    cols.find((c) => c.kind === "text" && c.hasExamples);
  // Same table as the number, so the trend needs no join.
  const date = num ? cols.find((c) => c.kind === "date" && c.table === num.table) : undefined;

  const out: Suggestion[] = [];
  const ref = (c: Col) => ({ table: c.table, column: c.name });

  if (cat && hasTerm(layer, "revenue")) {
    out.push({
      question: `What is total revenue by ${human(cat.name)}?`,
      basis: `“revenue” · ${cat.name}`,
      columns: [ref(cat)],
      terms: ["revenue"],
    });
  } else if (num && cat) {
    out.push({
      question: `What is the total ${human(num.name)} by ${human(cat.name)}?`,
      basis: `${num.name} · ${cat.name}`,
      columns: [ref(num), ref(cat)],
      terms: [],
    });
  }
  if (cat && hasTerm(layer, "active customer")) {
    const city = cols.find((c) => c.table === "customers" && c.kind === "text" && c.hasExamples) ?? cat;
    out.push({
      question: `How many active customers are there in each ${human(city.name)}?`,
      basis: `“active customer” · ${city.name}`,
      columns: [ref(city)],
      terms: ["active customer"],
    });
  } else if (cat) {
    out.push({
      question: `How many ${human(cat.table)} rows are there for each ${human(cat.name)}?`,
      basis: cat.name,
      columns: [ref(cat)],
      terms: [],
    });
  }
  if (num && date) {
    out.push({
      question: `How did the total ${human(num.name)} change by month?`,
      basis: `${num.name} · ${date.name}`,
      columns: [ref(num), ref(date)],
      terms: [],
    });
  }
  if (num) {
    out.push({
      question: `What is the average ${human(num.name)}?`,
      basis: num.name,
      columns: [ref(num)],
      terms: [],
    });
  }
  return out.filter((s) => checkAgainstSchema(s, dataset, layer)).slice(0, MAX_SUGGESTIONS);
}
