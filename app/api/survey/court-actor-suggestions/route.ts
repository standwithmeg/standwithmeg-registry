import { createAdminSupabaseClient } from "../../../../lib/supabase-admin";
import { COURT_ACTOR_PUBLIC_THRESHOLD, actorLooseNameKey } from "../../../../lib/court-actors";
import { computePublicActors } from "../court-actors/route";

export async function GET(request: Request) {
  try {
    const { searchParams } = new URL(request.url);
    const state = searchParams.get("state")?.trim().toUpperCase() || "";
    const q = searchParams.get("q")?.trim() || "";
    const qKey = actorLooseNameKey(q);
    if (!state || qKey.length < 3) {
      return Response.json({ suggestions: [] });
    }
    // `state` is interpolated into the PostgREST .or() filter below, so reject
    // anything beyond state codes / country names. Commas, parens, and dots
    // are PostgREST filter metacharacters and would allow filter injection.
    if (!/^[A-Z0-9 '-]{2,40}$/.test(state)) {
      return Response.json({ suggestions: [] });
    }

    const sb = createAdminSupabaseClient();
    const result = await computePublicActors(sb, null, state);
    const suggestions = (result?.actors ?? [])
      .filter(actor => actor.count >= COURT_ACTOR_PUBLIC_THRESHOLD)
      .filter(actor => {
        const key = actorLooseNameKey(actor.name);
        return key && (key.includes(qKey) || qKey.includes(key)
          || key.split(" ").some(token => token.startsWith(qKey)));
      })
      .map(actor => ({
        name: actor.name, role: actor.role, court: actor.court_or_county,
        state, families: actor.count,
      }))
      .filter(item => item.name)
      .sort((a, b) => b.families - a.families || a.name.localeCompare(b.name))
      .slice(0, 6);

    return Response.json({ suggestions });
  } catch (err) {
    console.error("GET /api/survey/court-actor-suggestions error:", err);
    return Response.json({ suggestions: [] });
  }
}
