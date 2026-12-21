# SiteGuard Breakdown Tracker

FastAPI + Postgres + single-page mobile web app that follows the plant breakdown SOP.

## Workflow
1. **Report** (Sr Civil Engineer or P&M DEO) -> 2. **Inspect and decide** (Mechanical Manager or P&M In-charge): in-house or outside workshop.
- **In-house:** site store check. Parts available -> repair. Not available -> requisition -> **central store dispatches** -> **site store confirms receipt** -> repair.
- **Outside:** **vendor quote requested** (attach quote + details, submit) -> **management approves** (or sends back) -> **mech/PM logs dispatch to vendor** -> repair at vendor -> **mech/PM confirms vehicle received at site** (breakdown cleared and report closed automatically).
3. Mechanical dept marks the **breakdown cleared** (machine active again). The report **closes automatically**, with the inspection findings as the root cause. Downtime is calculated automatically.

A machine can be reported again once its previous breakdown is cleared, even if the register entry is still open.
Every status change is recorded in `ticket_events` (who, when, from, to, note); the Board tab shows the history.

## Several parts on one breakdown

The mechanical team lists the parts at the stock check (one per line). Each part is tracked on its own in
`ticket_parts` (central dispatch or local purchase, GRN at the site store, wrong-part loop). The ticket shows
the earliest step any outstanding part is at ("Awaiting central store · 1 of 3 in") and moves to repair only when
every part is received. Each role's queue shows the tickets that have a part waiting on them. Dispatch, local
purchase and GRN endpoints take an optional `part_id` (required only when more than one part is at that step).
Existing tickets in the parts phase get one part row on startup.

## Task card feedback (UI build 3.4.0)
- A step progress bar on each card shows where the breakdown is and what comes next.
- While a save is running the card locks, the clicked button shows "Saving…", and repeat clicks are ignored.
- After a save the card confirms in place (green flash, "recorded" banner, new status badge). If the ticket moves to another team, a confirmation card
  takes its place for a few seconds ("Now with Central store") before fading.
- Remarks appear immediately as "sending…"; errors show inside the card as well as in the toast; attached files show as completed.
- **History timeline (Board):** a pinned "Now" card (what is happening, who has it, time in this step, SLA, issues so far), then entries newest first, grouped into
  collapsible phases. Each entry has an outcome title ("Inspection Completed — Repair In-house", "Wrong Parts Found — Sent Back"), time, author and role, a
  "Handed to …" chip only when the ticket changes hands, key facts (ETA, attachment, cost), a labelled note box, and the time spent between steps. Green = completed,
  amber = waiting, red = problem; "Issues only" filters to the red ones.
  - Data: `ticket_events` stores facts: `event_type` (e.g. `parts.wrong_returned`), `phase`, `tone`, `payload` (JSON) and the user's own `note`. The wording lives in one
    place (`EVENT_COPY` in `static/index.html`), so retitling needs no data change; a new stage adds one line there and one row in `_EVENT_KINDS` in `main.py`.
    Older rows are classified and cleaned automatically at startup.
- **Machine history (Dashboard):** breakdowns per machine over the last 12 months, with total downtime and cost; tap a machine to see each repair.
  It is computed from the existing tickets, so there is nothing extra to maintain. The demo seed includes a few past repairs (one older than a year, which is excluded).
- Timers are live: "reported … ago", downtime and "Due in / Overdue" tick every second, and a badge turns red the moment its deadline passes.
  Durations use the server's clock (`server_time` in `/api/bootstrap`), so a wrong phone clock cannot skew them; the app also refreshes when you return to it.
- The login screen shows the UI build number, and `/api/bootstrap` returns `app_version`, so you can confirm a deploy picked up the latest UI.

## Parts requisition: supply, local purchase, wrong parts
When the site store has no parts, the mechanical team raises a requisition and the **central store** answers in one of two ways:
1. **Supply from central store:** remarks that the parts were dispatched, or ordered and will reach site by a date, then submit (the dispatch challan upload still applies; set `REQUIRE_DISPATCH_DOCS=0` to make it optional).
   -> **Site store** checks the delivery at GRN (correct → optional store entry, release to workshop; wrong → send back) -> **mechanical team** installs and marks the machine ready.
2. **Ask site to purchase locally:** a remark goes back to the **mechanical team** ("Purchase parts locally"), who record what was ordered and the arrival date
   -> **Site store** QC at GRN (same correct / wrong flow) -> **mechanical team** installs and marks the machine ready.

**Wrong or defective parts at GRN** (site store checks before issuing to the workshop):
- Central supply: **site store** rejects at GRN → ticket returns to **central store** for replacement dispatch → site store QC again → workshop.
- Local purchase: **site store** rejects at GRN and notes the exchange → awaits replacement → accepts at GRN when correct.
Both loops can repeat, and every step is in the Board history. Repairs that used parts already in the site store have no requisition, so there is no send-back path.

## Who can see what
- **Board, History and Dashboard** (all breakdowns, the timeline, machine history): management and the P&M In-charge only. The server enforces this:
  `GET /api/tickets/{id}/events` returns 403 for other roles, and `/api/bootstrap` sends other roles only the tickets waiting on them.
- Everyone else sees Report (site office, DEO) and/or My tasks for their own queue.

## Quotation and bill attachments
- **Quotation:** after outside repair is chosen, mech/PM log request remarks, then upload the vendor PDF/JPG/PNG when it arrives (upload moves the ticket to the vendor-quotation stage). Additional files can be attached before submitting to management (up to 5 per kind). Management sees files on the approval card.
- **Dispatch (in-house requisition):** central store uploads the dispatch challan/PO PDF (or photo) while the ticket is **Awaiting central store**, then confirms dispatch. Wrong file? Use **Remove** next to the filename before confirming. Set `REQUIRE_DISPATCH_DOCS=0` to make the upload optional.
- **Repair cost:** not tracked in the workflow anymore; the approved quotation is the only amount recorded. Vendor bill uploads are only accepted while a repair is in the cleared state, which no longer persists.
- **Storage:** files are stored in the database (a `ticket_files` table), max 5 MB each (`MAX_UPLOAD_BYTES`). The file type is checked from its contents,
  and only logged-in users can open files. Neon's free tier is about 0.5 GB shared with everything else, so move to S3/R2 if volume grows
  (storage is isolated in `upload_file` / `download_file` in `main.py`).

## Users and roles
All demo users share the password in the `DEMO_PASSWORD` env var (local default is in `main.py`).

| Username | Role | Can do |
|---|---|---|
| `ramesh` | Sr Civil Engineer | Report breakdowns |
| `deepak` | P&M DEO | Report breakdowns |
| `vikram` | Mechanical Manager | Inspect, parts check, quotation, mark cleared |
| `meera` | P&M In-charge | Same as mechanical manager, plus board history and dashboard |
| `suresh` | Site Store | Confirm receipt of spares in transit |
| `ananya` | Central Store | Dispatch spares |
| `rajeshwari` | Management | Approve quotations, dashboard, reset demo |

Passwords are applied only when the database is first seeded. Everyone can see the Board; roles are enforced by the server.

## Admin, sites and real deployment
- New `admin` role (demo user `admin`): Admin tab to add/edit/switch off people, reset passwords (temporary password shown once; user must change it at first login), add sites, add/edit/retire machines, bulk-import machines by CSV (`name,location,site` + optional `asset_code,make_model`). Changes are audited.
- Sites: each machine belongs to one site. Admin, Management and Central Store see all sites; every other role sees only their assigned sites (tickets, machines, files, exports, metrics).
- Real mode: set `APP_MODE=production`, `SECRET_KEY` (required), `ADMIN_USERNAME`, `ADMIN_PASSWORD` (min 8 chars). No demo data, no demo reset; first admin is created on an empty DB.
- Known gap: forced password change is enforced by the client only.

## SLAs
Shown as "Due in / Overdue" badges, computed on the server. Hours per stage default to: inspection 2, site store check 4,
central store dispatch 24, in transit 48, quotation 24, approval 24, repair 72, cleared 24 (placeholders).
Override with env vars like `SLA_PENDING_INSPECTION_HOURS`. In transit and repair use the ETA date (end of day, `SITE_UTC_OFFSET_MINUTES`,
default 330 = IST) when one is entered. Alerts (WhatsApp/email) are not built yet.

## Free demo deployment (Render free web + Neon free Postgres)
1. Create a free project at [neon.tech](https://neon.tech) and copy its connection string.
2. Push this folder to GitHub.
3. On [Render](https://render.com): **New + -> Blueprint** -> select the repo -> paste the Neon string into `DATABASE_URL`
   and set `DEMO_PASSWORD` -> **Apply**.
   The build downloads the login hero video via `python3 scripts/fetch_login_hero.py` (Pexels construction clip; Mixkit often 403s on CI). If you deploy without Blueprint, set build to: `python3 scripts/fetch_login_hero.py && pip install -r requirements.txt`.
4. Open the Render URL on a phone.

**Redeploying over the previous (SOP) version** needs no reset: the new `ticket_files` table and `invoice_number` column are added automatically.

**Upgrading from the very first demo version:** that layout is incompatible. Create a fresh Neon database (or run
`DROP SCHEMA public CASCADE; CREATE SCHEMA public;` in Neon's SQL editor) and update `DATABASE_URL`. The app refuses to start
on the old layout and says so in the logs (Render then shows a failed GitHub deployment for `siteguard-breakdown-tracker`).

**After pulling workflow changes:** restart or redeploy once so PostgreSQL picks up new `ticket_status` values such as
Outside repairs: `quotation_requested` (log RFQ remarks) → `pending_quotation` (attach quote and send to management).

Notes:
- Free Render service sleeps after ~15 min idle (first load ~30s). Optional: ping it every 5 min with UptimeRobot.
- Don't use Render's free Postgres: it is deleted after ~30 days.
- **Reset Demo** (management) wipes all data and re-seeds. Set `DEMO_RESET=0` to disable.
- No login rate-limiting yet, and tokens live in browser localStorage. Fine for a demo with fake data.

## Run locally
```bash
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```
Without `DATABASE_URL` it uses a local SQLite file (delete `siteguard_local.db` after pulling schema changes).
`docker compose up --build` runs Postgres + app. For phone testing open `http://<laptop-ip>:8000` on the same Wi-Fi.

Smoke test (workflow, roles, SLA, metrics): `pip install httpx` then `python smoke_test.py`.
