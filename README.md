# 🧾 Free Quota Keeper

**A sleepy little agent that lives on a Fly.io Sprite and reminds you before your free tiers, credits, and keep-alive chores expire — by filing GitHub issues through the Sprites GitHub connector, without ever holding a GitHub token.**

Built for [Fly.io Hack-mas](https://fly.io/hackmas/) (Dec 26, 2026 – Jan 1, 2027).

## Why

Free stuff expires quietly: a trial credit here, a "log in every 10 days" account there, a free tier that ends on a Tuesday. Humans forget. A cron job on your laptop is off when the laptop is closed. The keeper lives on a Sprite instead: it sleeps almost all the time (paying only cold-storage pennies), wakes once a day, checks a list of dates, and files a GitHub issue if something needs a human. Then it goes back to sleep.

No LLM is involved. Expiry judgement is date arithmetic, and dates don't need a model — so the whole agent costs a few cents a month and never hallucinates a deadline.

## How it works

```
Sprites Automation (cron, daily)
        │  wakes the Sprite, runs: python3 keeper.py check
        ▼
┌───────────────────────────── Sprite ─────────────────────────────┐
│  keeper.py (Python stdlib only, zero dependencies)               │
│    config.json ──► evaluate ──► ok / due soon / expired / chore  │
│    state.json  ──► dedup: file once, update on change,           │
│                    close when renewed                            │
│    status page ──► per-service URL (wakes on request)            │
└──────────────────────────────┬───────────────────────────────────┘
                               │  POST /repos/OWNER/REPO/issues
                               │  (no Authorization header!)
                               ▼
              Sprites connector gateway (sprite.internal)
              checks policy, attaches stored GitHub OAuth token
                               ▼
                          GitHub issue 🗂️
```

Key points:

- **No token in the Sprite.** GitHub calls go through the [Sprites connector gateway](https://docs.fly.io/sprites/concepts/connectors); the credential lives in the organization, the access policy is deny-by-default and scoped to this Sprite and the target repo's issue endpoints.
- **Dedup by fingerprint.** Each entry's status + expiry + quota is hashed; an issue is created once, updated only when something actually changes, and closed automatically when the entry is renewed.
- **Usage guardrails.** A $2/month Sprite spend limit, a 120-second hard cap per check run, one attempt per issue per wake (no retry storms — the next daily wake retries).
- **Status page.** `keeper.py serve` renders a one-glance page (🟢/🟡/🟠/🔴) behind the Sprite's per-service URL.

## Config

`config.json` lists what to watch — platform name, kind, quota label, expiry date, and how many days ahead to start reminding. Keep-alive chores use an interval instead of a date:

```json
{"entries": [
  {"id": "alf-free", "platform": "Alf (Gravelines)", "kind": "expiry",
   "quota": "free tier", "expires": "2027-01-13", "remind_days": 14},
  {"id": "lunes-keepalive", "platform": "Lunes", "kind": "keepalive",
   "quota": "free tier", "interval_days": 10, "last_done": "2026-12-17",
   "remind_days": 2}
]}
```

Only platform names, dates, and quota labels go in the config — never IPs, tokens, emails, or server paths, because the issues it files are public.

## Run it

Locally (dry-run prints exactly what would be filed, sends nothing):

```bash
cp config.example.json config.json
python3 keeper.py check --dry-run --html status.html
python3 -m unittest discover -s tests -v
```

On a Sprite:

```bash
export FQK_REPO=OWNER/REPO          # issues land here
# gateway URL is auto-discovered via: sprite-env connectors find github
python3 keeper.py check             # file/update/close issues as needed
python3 keeper.py serve --port 8080 # status page for the service URL
```

Then schedule the daily wake-up with a Sprites Automation (cron + `sleep_if_woken`), set a spend limit (`fly sprites spend-limit set`), and forget about it — that's the point.

## Optional: daily snapshot to Box

With a second connector — [Box](https://fly.io/changelog/more-sprites-connectors-nebius-box-and-nscale/) — each check also files a dated status snapshot (`free-quota-keeper-YYYY-MM-DD.json` + `.md`, platform names, dates, and quota labels only) into a Box folder, so there's a durable paper trail outside GitHub. Same rules as GitHub: the Box token lives in the organization, the Sprite calls the connector gateway with no `Authorization` header, and access is scoped to this Sprite by name prefix. (One gateway quirk worth knowing: uploads go to `/upload/files/content` through the gateway, not the usual Box `/2.0/files/content`.)

It's opt-in and failure-isolated — unset, it doesn't exist; if Box is down, the GitHub issues still file:

```bash
export FQK_BOX_SNAPSHOT=1            # enable (gateway auto-discovered via
                                     # sprite-env connectors find box)
# optional: FQK_BOX_FOLDER_ID=123   # default: find/create "free-quota-keeper"
python3 keeper.py check --dry-run    # prints the snapshot it would upload
```

Re-running on the same day uploads a new version of that day's snapshot instead of erroring, so the daily automation stays idempotent.

## Demo

Demo post on X: https://x.com/MingluL19015/status/2136800602390729075

Live status page: https://free-quota-keeper-bftw.sprites.app/

The demo shows: the status page on the Sprite URL, the keeper waking up, and a real reminder issue appearing in this repo — filed by a machine that was asleep a second earlier and holds no GitHub token.

## License

MIT
