import { createAdminSupabaseClient } from "../../../../lib/supabase-admin";
import { COURT_ACTOR_PUBLIC_THRESHOLD } from "../../../../lib/court-actors";
import { computePublicActors } from "../../survey/court-actors/route";
import { PUBLIC_REPORT_CACHE_HEADERS as ACTORS_ALL_CACHE_HEADERS } from "../../../../lib/public-cache";

// This archive route is public. The full registry lives behind member access.
export async function GET() {
  try {
    const result = await computePublicActors(createAdminSupabaseClient(), null, null);
    if (!result) throw new Error("Independent counts unavailable");
    const actors = result.actors.filter(a => a.count >= COURT_ACTOR_PUBLIC_THRESHOLD).map(a => ({
      role: a.role,
      name: a.name,
      state_code: a.state_code,
      location_key: a.location_key,
      county_breakdown: a.court_or_county || "County not listed",
      family_count: a.count,
      at_threshold: true,
      needs_more: 0,
    }));
    const totalActorMentions = actors.reduce((sum, actor) => sum + actor.family_count, 0);
    const atThreshold = actors.filter(a => a.at_threshold).length;
    const states = new Set<string>();
    const locations = new Set<string>();
    for (const a of actors) {
      if (a.state_code) states.add(a.state_code);
      const location = a.location_key || a.state_code;
      if (location) locations.add(location);
    }

    return Response.json(
      {
        actors,
        total_actors: actors.length,
        total_actor_mentions: totalActorMentions,
        // Backward-compatible alias for any older UI code. This is not the
        // total family report count; /api/survey owns that dashboard number.
        total_reports: totalActorMentions,
        at_threshold: atThreshold,
        states_count: states.size,
        locations_count: locations.size,
        threshold: COURT_ACTOR_PUBLIC_THRESHOLD,
      },
      { headers: ACTORS_ALL_CACHE_HEADERS },
    );
  } catch (err) {
    console.error("GET /api/actors/all error:", err);
    return Response.json(
      { actors: [], total_actors: 0, total_reports: 0, at_threshold: 0, states_count: 0, threshold: COURT_ACTOR_PUBLIC_THRESHOLD, error: "Failed to load court actors." },
      { status: 500, headers: ACTORS_ALL_CACHE_HEADERS }
    );
  }
}
