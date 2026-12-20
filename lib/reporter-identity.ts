import type { SupabaseClient } from "@supabase/supabase-js";

export type Reporter = {
  id: string;
  email?: string | null;
  first_name?: string | null;
  last_name?: string | null;
  user_id?: string | null;
  case_county?: string | null;
};

const clean = (s?: string | null) => (s ?? "").normalize("NFKD").toLowerCase()
  .replace(/[^\p{L}\p{N}]/gu, "");
const placeholder = /^(?:anonymous|anon|unknown|none|na|private|test|confidential|redacted|withheld|notprovided|undisclosed|noanswer|prefernottoanswer|notsaying|declined|unnamed|x+)$/;

function nameKey(r: Reporter) {
  const first = clean(r.first_name);
  const last = clean(r.last_name);
  if ([first, last].some(v => v.length < 2 || placeholder.test(v))) return "";
  if (last === "doe" && ["john", "jane"].includes(first)) return "";
  return first + "|" + last;
}

function emailKey(value?: string | null) {
  const email = value?.trim().toLowerCase() ?? "";
  const gmail = /^([^@]+)@(?:gmail|googlemail)\.com$/.exec(email);
  return gmail ? gmail[1].split("+")[0].replaceAll(".", "") + "@gmail.com" : email;
}

/**
 * Group evidence for a count only. Never use these links to grant access,
 * combine accounts, change consent or discard original submissions.
 * For one actor, treat matching full names as one reporter for eligibility.
 * Across a state, name matches also need a common case county.
 */
export function groupReporters(records: Reporter[], scope: "actor" | "state" = "actor") {
  const parents = new Map<string, string>();
  const seen = new Map<string, string>();
  function root(id: string): string {
    let current = id;
    while (parents.get(current) !== current) current = parents.get(current)!;
    parents.set(id, current);
    return current;
  }
  for (const r of records) {
    const name = nameKey(r);
    const county = clean(r.case_county).replace(/county$/, "");
    const email = emailKey(r.email);
    const keys: string[] = [];
    if (r.user_id?.trim()) keys.push("account:" + r.user_id.trim());
    if (email) keys.push("email:" + email);
    if (name && (scope === "actor" || (county && !placeholder.test(county)))) {
      keys.push("name:" + name + (scope === "actor" ? "" : "|" + county));
    }
    if (!keys.length) continue;
    if (!parents.has(r.id)) parents.set(r.id, r.id);
    for (const key of keys) {
      const previous = seen.get(key);
      if (previous === undefined) seen.set(key, r.id);
      else parents.set(root(r.id), root(previous));
    }
  }
  return new Map([...parents.keys()].map(id => [id, root(id)]));
}

/** Server-side projection only. Never put identity fields in public rows or caches. */
export async function loadReporterIndex(sb: SupabaseClient) {
  const index = new Map<string, Reporter>();
  for (let from = 0; ; from += 1000) {
    const { data, error } = await sb.from("survey_submissions")
      .select("id,email,first_name,last_name,user_id")
      .order("id", { ascending: true }).range(from, from + 999);
    if (error) throw new Error("Reporter identity check unavailable: " + error.message);
    for (const r of data ?? []) index.set(String(r.id), r);
    if ((data ?? []).length < 1000) return index;
  }
}
