import "server-only";
import { loadReporterIndex, uniqueReportingRows } from "./reporter-identity";
import type { createAdminSupabaseClient } from "./supabase-admin";
export interface ReportingRecord {
  source_table: string;
  source_id: string;
  state: string;
  is_us: boolean;
  approved: boolean;
  created_at: string | null;
  total_financial_loss: number | null;
  months_lost_parenting_time: number | null;
  is_pro_se: string | boolean | null;
  case_county: string | null;
  state_of_occurrence: string | null;
  attorney_fees?: number | null;
  gal_fees?: number | null;
  therapy_eval_fees?: number | null;
  reunification_fees?: number | null;
  other_court_actors_fees?: number | null;
  lost_wages?: number | null;
  asset_liquidation_loss?: number | null;
}

const PAGE_SIZE = 1000;
const COLUMNS = "source_table,source_id,state,is_us,approved,created_at,total_financial_loss,months_lost_parenting_time,is_pro_se,case_county,state_of_occurrence,attorney_fees,gal_fees,therapy_eval_fees,reunification_fees,other_court_actors_fees,lost_wages,asset_liquidation_loss";
export async function loadReportingRecords(sb: ReturnType<typeof createAdminSupabaseClient>): Promise<ReportingRecord[]> {
  const excluded = new Set<string>();
  for (let from = 0; ; from += PAGE_SIZE) {
    const { data, error } = await sb.from("admin_review_decisions")
      .select("source_table,source_id").in("decision", ["delete", "superseded"])
      .order("id", { ascending: true }).range(from, from + PAGE_SIZE - 1);
    if (error) throw new Error(`Reporting exclusions unavailable: ${error.message}`);
    for (const row of data ?? []) excluded.add(`${row.source_table}:${row.source_id}`);
    if ((data ?? []).length < PAGE_SIZE) break;
  }
  const rows: ReportingRecord[] = [];
  for (let from = 0; ; from += PAGE_SIZE) {
    const { data, error } = await sb.from("movement_deduped_submissions").select(COLUMNS)
      .order("source_table", { ascending: true }).order("source_id", { ascending: true })
      .range(from, from + PAGE_SIZE - 1);
    if (error) throw new Error(`Deduplicated reporting records unavailable: ${error.message}`);
    for (const row of (data ?? []) as ReportingRecord[]) {
      if (!excluded.has(`${row.source_table}:${row.source_id}`)) rows.push(row);
    }
    if ((data ?? []).length < PAGE_SIZE) break;
  }
  const [current, legacy] = await Promise.all([
    loadReporterIndex(sb), loadReporterIndex(sb, "legacy_submissions"),
  ]);
  const identities = new Map([...current].map(([id, r]) => ["survey_submissions:" + id, r] as const));
  for (const [id, r] of legacy) identities.set("legacy_submissions:" + id, r);
  return uniqueReportingRows(rows, identities);
}
