/**
 * Sovereign-country counting for the public "Countries worldwide" stat.
 *
 * movement_stats_by_state keeps one row per reported location, and non-US rows
 * are NOT all countries: US territories ride along with is_us=false, families
 * type UK subdivisions ("Northern Ireland") and Crown dependencies
 * ("Guernsey"), and unlocated reports land in "International (location
 * unspecified)". Counting every non-US row inflated the stat to 20 when the
 * defensible sovereign-country number was 15 (2026-07-26 audit).
 */

/** US territories/outlying areas that can appear with is_us=false. */
const US_TERRITORY_LABELS = new Set([
  "AMERICAN SAMOA",
  "AMERICAN SAMOA (US)",
  "GUAM",
  "GUAM (US)",
  "NORTHERN MARIANA ISLANDS",
  "PUERTO RICO",
  "PUERTO RICO (US)",
  "US MINOR OUTLYING ISLANDS",
  "U.S. MINOR OUTLYING ISLANDS",
  "US VIRGIN ISLANDS",
  "U.S. VIRGIN ISLANDS",
]);

/** UK subdivisions and Crown dependencies fold into one United Kingdom entry. */
const UNITED_KINGDOM_LABELS = new Set([
  "UNITED KINGDOM",
  "UK",
  "GREAT BRITAIN",
  "ENGLAND",
  "SCOTLAND",
  "WALES",
  "NORTHERN IRELAND",
  "GUERNSEY",
  "JERSEY",
  "ISLE OF MAN",
]);

function isUnknownLocation(label: string): boolean {
  return label.startsWith("INTERNATIONAL") || label === "UNKNOWN" || label === "OTHER";
}

/**
 * Count distinct sovereign countries represented in the stats rows,
 * including the United States itself. Rows whose location cannot honestly be
 * called a country (territories, subdivisions, unlocated reports) never
 * inflate the number — their submissions still count everywhere else.
 */
export function countReportingCountries(rows: Array<{ state: string; is_us: boolean }>): number {
  const countries = new Set<string>();
  for (const row of rows) {
    if (row.is_us) continue;
    const label = row.state.trim().toUpperCase();
    if (!label || US_TERRITORY_LABELS.has(label) || isUnknownLocation(label)) continue;
    countries.add(UNITED_KINGDOM_LABELS.has(label) ? "UNITED KINGDOM" : label);
  }
  return 1 + countries.size;
}

// D.C. and territories remain in the survey total and location table.
const nonStates = new Set(["DC", "AS", "GU", "MP", "PR", "VI", "UM"]);
export function isReportingState(row: {state: string; is_us: boolean}) {
  return row.is_us && /^[A-Z]{2}$/.test(row.state) && !nonStates.has(row.state);
}
