/**
 * Steam4Caster scheduler: a Cloudflare Worker on a cron trigger.
 *
 * The backend runs on Vercel, where nothing runs between requests and every request is
 * cut off after 60 seconds. This Worker is the clock: on each trigger it asks the
 * backend which periodic jobs are due, runs each with its own request, then drains the
 * queue of per-game work in short calls until it is empty. All the work happens on
 * the backend; the Worker only makes HTTP calls.
 *
 * It only does this while someone is using the site. Every visitor request refreshes
 * a Redis key that expires 20 minutes later; with nobody around the Worker skips the
 * run, so an idle site costs no backend CPU at all. The Worker reads that key from
 * Upstash's REST API itself and never wakes the backend just to ask; without the
 * Upstash settings it asks `/tick`, which answers `active: false` when idle.
 *
 * Settings: API_URL (wrangler.toml), and the secrets CRON_SECRET,
 * UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN (`wrangler secret put`).
 */

/** Drain calls per trigger. Each starts at most 20 s of work on the backend. */
const MAX_DRAINS = 12;

/** Refreshed by every visitor request; see app/core/activity.py. */
const ACTIVITY_KEY = "activity:last_seen";

/** true or false from Upstash, or null when it cannot tell (then the backend decides). */
async function siteInUse(env) {
  if (!env.UPSTASH_REDIS_REST_URL || !env.UPSTASH_REDIS_REST_TOKEN) return null;
  try {
    const url = `${env.UPSTASH_REDIS_REST_URL.replace(/\/$/, "")}/exists/${ACTIVITY_KEY}`;
    const response = await fetch(url, {
      headers: { Authorization: `Bearer ${env.UPSTASH_REDIS_REST_TOKEN}` },
    });
    if (!response.ok) return null;
    const { result } = await response.json();
    return result === 1;
  } catch {
    return null;
  }
}

async function call(env, path) {
  const response = await fetch(`${env.API_URL.replace(/\/$/, "")}/internal/jobs${path}`, {
    method: "POST",
    headers: { Authorization: `Bearer ${env.CRON_SECRET}` },
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(`${path} -> HTTP ${response.status} ${JSON.stringify(body)}`);
  return body;
}

async function runOnce(env) {
  if ((await siteInUse(env)) === false) {
    console.log(JSON.stringify({ skipped: "nobody on the site" }));
    return;
  }
  const log = [];
  const { due = [], active = true } = await call(env, "/tick");
  if (!active) {
    console.log(JSON.stringify({ skipped: "nobody on the site (backend)" }));
    return;
  }
  // The outbox goes last (below) so alerts raised by this run are delivered in this run.
  for (const name of due.filter((n) => n !== "dispatch_outbox")) {
    try {
      log.push({ name, ...(await call(env, `/run/${name}`)) });
    } catch (error) {
      log.push({ name, error: String(error) });
    }
  }
  for (let i = 0; i < MAX_DRAINS; i += 1) {
    const result = await call(env, "/drain");
    log.push({ drain: i, ...result });
    if (!result.remaining) break;
  }
  if (due.includes("dispatch_outbox")) {
    log.push({ name: "dispatch_outbox", ...(await call(env, "/run/dispatch_outbox")) });
  }
  console.log(JSON.stringify({ due, log }));
}

export default {
  async scheduled(_event, env, ctx) {
    ctx.waitUntil(runOnce(env));
  },
  // Nothing to serve publicly.
  async fetch() {
    return new Response("Not found", { status: 404 });
  },
};
