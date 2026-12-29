export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const headers = { "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*" };
const count = (value: unknown) => typeof value === "number" && Number.isSafeInteger(value) && value >= 0;

// The registry hosts static reports. Keep database credentials and counting rules
// in the primary app, and request only its public aggregate response.
export async function GET() {
  try {
    const response = await fetch("https://my.standwithmeg.com/api/public/circle-stats", {
      cache: "no-store", redirect: "error", signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw new Error("Unavailable");
    const data = await response.json();
    const { connected_families, handles_created, total_messages, messages_today, new_signups_this_week } = data;
    if (![connected_families, handles_created, total_messages, messages_today, new_signups_this_week].every(count) ||
        !Array.isArray(data.top_states) || !Array.isArray(data.weekly_growth)) throw new Error("Missing totals");
    const top_states = data.top_states.map((row: { state: string; count: number }) => {
      if (typeof row.state !== "string" || !count(row.count)) throw new Error("Invalid state total");
      return { state: row.state, count: row.count };
    });
    const weekly_growth = data.weekly_growth.map((row: { label: string; families: number }) => {
      if (typeof row.label !== "string" || !count(row.families)) throw new Error("Invalid weekly total");
      return { label: row.label, families: row.families };
    });
    return Response.json({
      connected_families, handles_created, total_messages, messages_today,
      new_signups_this_week, top_states, weekly_growth,
    }, { headers });
  } catch {
    return Response.json({ error: "Circle statistics are temporarily unavailable." }, { status: 503, headers });
  }
}
