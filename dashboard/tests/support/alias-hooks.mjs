// Resolve "@/x" to src/x.ts for node --test, and swap the Supabase admin client for a fake.
import { pathToFileURL } from "node:url";
import { existsSync } from "node:fs";
import path from "node:path";

const root = path.resolve(new URL("../..", import.meta.url).pathname);

export async function resolve(specifier, context, next) {
  if (specifier === "@/lib/supabase/admin") {
    return { url: pathToFileURL(path.join(root, "tests/support/fake-admin.ts")).href, shortCircuit: true };
  }
  if (specifier.startsWith("@/")) {
    const base = path.join(root, "src", specifier.slice(2));
    for (const candidate of [`${base}.ts`, `${base}.tsx`, path.join(base, "index.ts")]) {
      if (existsSync(candidate)) return { url: pathToFileURL(candidate).href, shortCircuit: true };
    }
  }
  return next(specifier, context);
}
