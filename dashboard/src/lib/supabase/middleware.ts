import { createServerClient } from "@supabase/ssr";
import { NextResponse, type NextRequest } from "next/server";
import { normalizeSupabaseUrl } from "@/lib/supabase/config";

/** Pages anyone may open without signing in. */
const PUBLIC_PATHS = [
  "/login",
  "/signup",
  "/auth/callback",
  // Machine endpoints: each checks its own secret (CRON_SECRET / GPU_ENDPOINT_TOKEN).
  "/api/cron",
  "/api/gpu/endpoint",
];

function isPublic(pathname: string): boolean {
  return PUBLIC_PATHS.some((p) => pathname === p || pathname.startsWith(`${p}/`));
}

/**
 * Refreshes the Supabase session cookie and enforces sign-in:
 * - pages redirect to /login?next=<path>
 * - /api/* answers 401 JSON
 * Each API route ALSO checks the user and org itself (lib/api-auth.ts), so this
 * gate is a first line, not the only one.
 */
export async function updateSession(request: NextRequest) {
  const rawUrl = process.env.NEXT_PUBLIC_SUPABASE_URL;
  const key = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;
  const { pathname, search } = request.nextUrl;

  if (!rawUrl || !key) {
    // Not configured: let pages render their "add Supabase keys" help, but never
    // expose the API without auth.
    if (pathname.startsWith("/api/")) {
      return NextResponse.json({ error: "Supabase is not configured." }, { status: 503 });
    }
    return NextResponse.next({ request });
  }

  const url = normalizeSupabaseUrl(rawUrl);
  let supabaseResponse = NextResponse.next({ request });

  const supabase = createServerClient(url, key, {
    cookies: {
      getAll() {
        return request.cookies.getAll();
      },
      setAll(cookiesToSet) {
        cookiesToSet.forEach(({ name, value }) => {
          request.cookies.set(name, value);
        });
        supabaseResponse = NextResponse.next({ request });
        cookiesToSet.forEach(({ name, value, options }) => {
          supabaseResponse.cookies.set(name, value, options);
        });
      },
    },
  });

  let signedIn = false;
  try {
    const {
      data: { user },
    } = await supabase.auth.getUser();
    signedIn = Boolean(user);
  } catch {
    signedIn = false;
  }

  if (signedIn) {
    // Signed-in users don't need the login/signup pages.
    if (pathname === "/login" || pathname === "/signup") {
      const home = request.nextUrl.clone();
      home.pathname = "/";
      home.search = "";
      return NextResponse.redirect(home);
    }
    return supabaseResponse;
  }

  if (isPublic(pathname)) {
    return supabaseResponse;
  }

  if (pathname.startsWith("/api/")) {
    return NextResponse.json({ error: "Sign in to continue." }, { status: 401 });
  }

  const login = request.nextUrl.clone();
  login.pathname = "/login";
  login.search = "";
  login.searchParams.set("next", `${pathname}${search}`);
  return NextResponse.redirect(login);
}
