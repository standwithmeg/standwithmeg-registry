import { createServerClient } from "@supabase/ssr";
import { NextResponse, type NextRequest } from "next/server";

export async function middleware(request: NextRequest) {
  // The archive can retain old files after a reporter is excluded. Only
  // expose folders matched to the current verified list, including on a deep link.
  const path = request.nextUrl.pathname;
  if (path.startsWith("/court-actors/") && !path.startsWith("/court-actors/_assets/")) {
    const url = new URL("/api/survey/court-actors?verified_manifest=1", request.url);
    if (path === "/court-actors/manifest.json") return NextResponse.rewrite(url);
    const unavailable = () => new NextResponse(null, { status: 503, headers: { "Cache-Control": "no-store" } });
    try {
      const response = await fetch(url, { redirect: "error" });
      if (!response.ok) return unavailable();
      const { actors }: { actors: { state_abbr: string; slug: string }[] } = await response.json();
      if (!actors.some(a => path.startsWith(`/court-actors/${a.state_abbr.toLowerCase()}/${a.slug}/`))) {
        return new NextResponse(null, { status: 404, headers: { "Cache-Control": "no-store" } });
      }
      return NextResponse.next();
    } catch {
      return unavailable();
    }
  }
  let supabaseResponse = NextResponse.next({ request });

  const supabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL;
  const supabaseAnonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

  if (!supabaseUrl || !supabaseAnonKey) {
    return supabaseResponse;
  }

  const supabase = createServerClient(supabaseUrl, supabaseAnonKey, {
    cookies: {
      getAll() {
        return request.cookies.getAll();
      },
      setAll(cookiesToSet) {
        cookiesToSet.forEach(({ name, value }) =>
          request.cookies.set(name, value)
        );
        supabaseResponse = NextResponse.next({ request });
        cookiesToSet.forEach(({ name, value, options }) =>
          supabaseResponse.cookies.set(name, value, options)
        );
      },
    },
  });

  // Triggers token refresh if the access token is expired but the refresh token is still valid.
  // Without this, sessions expire after ~1 hour with no recovery path.
  await supabase.auth.getUser();

  return supabaseResponse;
}

export const config = {
  matcher: [
    "/court-actors/:path*",
    "/((?!_next/static|_next/image|favicon.ico|sw.js|court-actors|state-reports|.*\\.(?:svg|png|jpg|jpeg|gif|webp|ico|json|pdf|mp4|webm)$).*)",
  ],
};
