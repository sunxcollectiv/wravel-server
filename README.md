# Wravel API

Backend for Wravel, a collaborative trip-itinerary app. FastAPI, SQLAlchemy and
Postgres 17, with Alembic migrations. Interactive API docs are served at `/docs`.

## Requirements

- Python 3.15 (pinned in `.python-version`; the server image matches), managed with [uv](https://docs.astral.sh/uv/)
- Postgres 17 (Docker Compose runs one for local development)

## Environments

There are three: `local` (your machine), `staging` and `prod` (a server each).
Each reads its settings from a `.env` in the repo root, and every `.env` is
written by the same script, so they share one layout and differ only in values:

```bash
deploy/newenv.sh <local|staging|prod>
```

It generates the Postgres password, sets the per-environment switches, and asks
for each secret in turn (Enter leaves it blank and that feature off):

| | local | staging | prod |
|---|---|---|---|
| API runs | from the uv venv | in Compose, behind nginx | in Compose, behind nginx |
| Postgres | Compose, `127.0.0.1:4930` | same | same |
| Database, user | `wravel`, `wravel` | same | same |
| `APNS_USE_SANDBOX` | `true` | `true` (Xcode builds) | `false` |
| `STOREKIT_ALLOW_XCODE` | `true` | `false` | `false` |
| `STOREKIT_APP_APPLE_ID` | none | none | asked |
| `PLAY_ALLOW_TEST` | `true` | `true` | asked (default `false`) |

It refuses to replace an existing `.env`: a new `POSTGRES_PASSWORD` would not
match the existing database volume, and the symptom (auth failures against your
own database) looks nothing like the cause. Pass `--force` to rewrite it
anyway: the old file is copied to `.env.bak.<timestamp>` first, and its values,
the password included, are the defaults. So to change one key, run it with
`--force` and press Enter through the rest. Prefer that to editing `.env` by
hand, so the environments stay alike. A value already exported in the shell is
used without asking, so it can also run unattended
(`GOOGLE_MAPS_API_KEY=... deploy/newenv.sh prod </dev/null`). For pushes it
asks for the APNs `.p8` file and inlines the key into `.env`, for Android
pushes the Firebase service account's JSON key (`FCM_KEY_FILE=...` when
unattended), and for Android purchases the Google Play service account's JSON
key (`PLAY_KEY_FILE=...`), likewise.

## Local development

```bash
uv sync --extra dev                 # create .venv and install dependencies
deploy/newenv.sh local              # write .env (every key but the database can stay blank)
docker compose up -d db             # Postgres on 127.0.0.1:4930
uv run python scripts/bootstrap.py  # migrate, then seed countries, cities, regions, airports
uv run python main.py               # API on http://127.0.0.1:4830, with reload
```

## Deploying to a server

One Linux host per environment: nginx on the host terminating TLS on 443 and
proxying to loopback, and the API and Postgres as two containers from the same
`docker-compose.yml` used locally. The `app` service sits behind the `server`
Compose profile, switched on by the server's `.env` (`COMPOSE_PROFILES=server`)
and invisible locally, where the API runs from the venv. Everything the server
needs beyond that file is under `deploy/`.

| | Host port (loopback only) |
|---|---|
| API | `127.0.0.1:4830` |
| Postgres | `127.0.0.1:4930` |

These do not collide with otp-relay-server (4820 and 4920), so the two can share
a host.

### First time

The host needs Docker with the compose plugin, nginx, certbot and git. On a
small host (512 MB to 1 GB) also add a 1 GB swapfile, or the first build or
memory spike gets the API killed:

```bash
sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

Copy the APNs `.p8` key to the server if pushes are wanted
(`scp AuthKey_XXXX.p8 <server>:`), then:

```bash
git clone https://github.com/sunxcollectiv/wravel-server.git /srv/apps/wravel-server
cd /srv/apps/wravel-server
deploy/newenv.sh prod          # or staging; writes .env, mode 600
rm ~/AuthKey_*.p8              # newenv.sh inlined it into .env
deploy/deploy.sh               # builds, migrates and seeds, starts both containers
curl -s http://127.0.0.1:4830/health     # {"status":"ok"}
```

`deploy.sh` runs `scripts/bootstrap.py`, so the first deploy also seeds about
1,700 areas and 4,100 airports. To start from existing data instead, restore it
before the first `deploy.sh` (see [Moving data between
environments](#moving-data-between-environments)).

Then put nginx in front, as under [nginx](#nginx), and get the certificate:

```bash
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d <domain>
```

Then the one-offs. Scripts run in a one-off container, against the same
database:

1. **Mint a service token** for the `/admin` APIs (the admin console). It is
   printed once; only its hash is stored.

   ```bash
   docker compose run --rm app python scripts/issue_service_token.py "admin console"
   ```
2. **Link the airports to Google** (needs `GOOGLE_MAPS_API_KEY`; one billed
   Place Details request per airport, about 4,100). See [Airports](#airports).

   ```bash
   docker compose run --rm app python scripts/link_airports_to_google.py --skip-search
   ```
3. **Backfill area photos** (optional; needs `UNSPLASH_ACCESS_KEY`). Mind the
   rate limit: 50 requests an hour on a demo key. The script is resumable.

   ```bash
   docker compose run --rm app python scripts/backfill_area_photos.py --kind country
   ```

   Without a backfill, an area still gets photos on demand: when a trip tagged
   with it is opened, the app calls `POST /areas/refresh-photos`. That also
   needs the Unsplash key, and returns 503 without one.
4. **Point the integrations at it.** In the Resend dashboard, add a webhook for
   `email.received` to `https://<domain>/webhooks/resend`, put its signing
   secret in `.env` (`deploy/newenv.sh prod --force`) and run `deploy/deploy.sh`.
   Point the iOS and Android builds and wravel-manage at `https://<domain>`.

### Deploying a new version

```bash
/srv/apps/wravel-server/deploy/deploy.sh
```

Fast-forwards the checkout to `origin/main`, rebuilds the image, runs
`bootstrap.py` with the new image (new migrations and seed additions; it never
edits or removes rows), then recreates the API container. It is idempotent, and
re-running it after a failure is always the right move. Postgres is not
restarted by a deploy.

When the new code has migrations to apply, it first dumps the database to
`backups/<time>-before-<commit>.dump` (the last five are kept; see
[Rolling back](#rolling-back)). If a migration fails, the old API keeps
serving and the schema is as it was: Alembic applies all pending migrations in
one transaction.

You rarely run it by hand: every merge to `main` runs it, as below.

#### One-off: native place names

Places are stored under their native name, with English beside it. A place
from before that switches by itself the next time it is refreshed from Google
(when a trip it is on is opened with its cache about 25 days old). To switch
them all at once, run this once per environment after the deploy that adds
`places.names`. It needs `GOOGLE_MAPS_API_KEY`, and makes one billed Place
Details request per Google place outside an English-named country. Start with
`--dry-run`, which asks Google nothing and prints the count:

```bash
docker compose run --rm app python scripts/backfill_native_place_names.py --dry-run
```

It is resumable, and leaves airports out unless given `--airports` (about
2,000 more requests). An airport whose seeded name is the same as Google's
English one switches to its native name like any other place; one whose
seeded name differs keeps it, and gets the native name in `names` only.

### Automatic deploys

[`.github/workflows/deploy.yml`](.github/workflows/deploy.yml) runs the tests
on every pull request and every push to `main`. On `main`, once they pass, it
sshes to the server and runs `deploy/deploy.sh`. Deploys run one at a time; a
merge that lands mid-deploy waits for it. **Run workflow** in the Actions tab
redeploys without a new commit.

The tests run against a fresh Postgres with the real migrations, and the job
also fails if Alembic has more than one head (two branches that each added a
migration), so a broken migration stops in CI rather than on the server.

One-time setup on the server, as the user that owns the checkout (it must be
in the `docker` group). Generate a key used for nothing else, and allow it to
run only `deploy.sh`:

```bash
ssh-keygen -t ed25519 -N '' -C 'github-actions wravel-server' -f ~/deploy_key
echo "command=\"/srv/apps/wravel-server/deploy/deploy.sh\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty $(cat ~/deploy_key.pub)" >> ~/.ssh/authorized_keys
cat ~/deploy_key               # paste into DEPLOY_SSH_KEY_PROD, then:
rm ~/deploy_key ~/deploy_key.pub
ssh-keyscan -t ed25519 <server-host>   # from your machine: DEPLOY_KNOWN_HOSTS_PROD
```

A forced command applies to one key, so this is a different key from
wravel-manage's even on a shared host. The checkout's `git pull` runs as that
user, so it needs read access to the repository without a prompt (a read-only
deploy key on GitHub if the repository is private).

Repository secrets (Settings, Secrets and variables, Actions):

| Secret | Value |
|---|---|
| `DEPLOY_SSH_KEY_PROD` | The private key above |
| `DEPLOY_KNOWN_HOSTS_PROD` | The `ssh-keyscan` line, so CI refuses any other host key |
| `DEPLOY_HOST_PROD` | The server's hostname or IP |
| `DEPLOY_USER_PROD` | The user whose `authorized_keys` holds the key |

### Writing migrations for automatic deploys

Migrations run while the old API is still serving, and the old API keeps
serving if the new one then fails its health check. So each migration has to
work with the code before it as well as after:

- **Add before you use; stop using before you drop.** A new column is nullable
  or has a server default. Renaming or dropping a column or table takes two
  merges: the first stops the code using it, the second drops it.
- **Backfills belong in the migration**, written in SQL against the tables, not
  through `app.models` (which follow the newest code, not the schema at that
  revision).
- **Mind locks on big tables.** The whole upgrade is one transaction, so an
  `ALTER` that rewrites a large table blocks requests until it finishes.
  `CREATE INDEX CONCURRENTLY` cannot run in a transaction; it needs its own
  `autocommit_block()`.
- Every migration gets a working `downgrade()`, but the dump is the real
  safety net: a downgrade cannot bring back a dropped column's data.

### Rolling back

Roll back by merging to `main`, never by checking out an older commit on the
server: `deploy.sh`'s `git pull --ff-only` then stops.

- **No migration in the bad change:** revert the merge on GitHub and merge the
  revert. It deploys like any other change.
- **A migration that is fine, code that is not:** revert the code but keep the
  migration file. A revert that removes it leaves the database at a revision
  the code no longer has, and every deploy after that fails ("Can't locate
  revision").
- **A migration that damaged data:** restore the dump taken just before it,
  then deploy a full revert (the migration file included, since the restored
  database no longer has that revision):

```bash
cd /srv/apps/wravel-server
docker compose stop app
docker compose exec -T db dropdb -U wravel --force wravel
docker compose exec -T db createdb -U wravel wravel
docker compose exec -T db pg_restore -U wravel -d wravel --no-owner < backups/<time>-before-<commit>.dump
deploy/deploy.sh               # once the revert is merged; it starts the API again
```

Anything written between the dump and the restore is lost.

### The server's `.env`

`deploy/newenv.sh` writes it, mode 600 from the first byte. It differs from a
local one in three ways:

- `COMPOSE_PROFILES=server`, which is what makes the `app` service exist.
- No `DATABASE_URL`. The compose file builds the container's from `POSTGRES_*`,
  so there is no second string to keep in agreement.
- `PORT`, the host-side loopback port nginx proxies to. Inside the container
  the API always listens on 4830.

### nginx

The site file lives on the server, not in this repo, since it carries the real
domain and certbot rewrites it in place. Write it as
`/etc/nginx/sites-available/wravel`, symlink it into `sites-enabled/`, then run
certbot as above, which adds the 443 listener and the redirect:

```nginx
server {
    listen 80;
    server_name <domain>;

    # Screenshots are uploaded up to 10 MB (MAX_IMAGE_BYTES); nginx's default is 1 MB.
    client_max_body_size 12m;

    location / {
        proxy_pass http://127.0.0.1:4830;
        proxy_set_header Host $host;
        # Set, not appended: uvicorn trusts this header from anywhere, which is
        # safe only because nginx overwrites it with the real client address.
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

### Postgres and the firewall

`docker-compose.yml` publishes both containers on `127.0.0.1` only. **Do not
widen that**: Compose's short port syntax defaults to all interfaces, and a
droplet has no firewall in front of it by default. Belt and braces:

```bash
ufw default deny incoming
ufw allow 22,80,443/tcp
ufw enable
```

To reach the database from your machine (a GUI client, `pg_dump`), tunnel to
it: `ssh -L 4931:127.0.0.1:4930 <server>`, then connect to `127.0.0.1:4931` as
`wravel` with the server's `POSTGRES_PASSWORD`.

### Day to day

```bash
docker compose ps                           # what is running, and its health
docker compose logs -f app                  # API logs
docker compose run --rm app python scripts/<script>.py
docker compose exec db psql -U wravel       # a SQL shell
```

There is no systemd unit: `restart: unless-stopped` brings both containers back
after a crash or reboot, as long as Docker is enabled at boot
(`systemctl is-enabled docker`).

### Moving data between environments

Users, trips, credits and notifications are not seeded. To copy a database (for
example local to a new prod), dump it from the source and restore it into the
target's empty database:

```bash
# on the source, from the repo root
docker compose exec -T db pg_dump -U wravel -Fc wravel > wravel.dump
scp wravel.dump <server>:/srv/apps/wravel-server/

# on the target, before its first deploy/deploy.sh
docker compose up -d --wait db
docker compose exec -T db pg_restore -U wravel -d wravel --no-owner < wravel.dump
deploy/deploy.sh
```

`deploy.sh` then migrates the restored schema to head. Delete `wravel.dump`
from both machines afterwards: it holds every user's data.

### Backups

`deploy.sh` dumps the database to `backups/` before every deploy that migrates
it, but those dumps live on the same disk as the database. Nothing takes
regular backups or copies them off the server yet; a `pg_dump` like the one
above on a timer, copied elsewhere, is enough.

### What is and is not seeded

| Data | Source |
|---|---|
| Countries, territories, cities, islands, regions | `scripts/bootstrap.py` (lists in `app/seeds/`) |
| Pricing | In code (`app/services/pricing.py`); nothing to seed |
| Area photos | Unsplash, via the backfill script or on demand when a trip is opened |
| Airports | `scripts/bootstrap.py` (list in `app/seeds/_airports_data.py`), as places with category `airport` |
| Other places | Not seeded. Created from Google as people add them to trips |
| Place photos | Not seeded. Uploaded by staff; they live in the database, so `pg_dump` carries them |
| Users, trips, credits, notifications | Not seeded. Move them with `pg_dump` / `pg_restore` |

A few areas with no `kind` (for example "New York") appear on their own: they
are derived from a place's address when that place is first added.

## Configuration

Settings are read from the environment or `.env` (`app/config.py`), which
`deploy/newenv.sh` writes (see [Environments](#environments)). Everything
except the database and `TRIP_INBOXES` is optional; a feature with no key is
switched off.

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres connection. Defaults to the Compose database |
| `GOOGLE_MAPS_API_KEY` | Place search and Place Details |
| `UNSPLASH_ACCESS_KEY` | Fetching area cover photos |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_WORKSPACE_ID` | Parsing forwarded emails and screenshots into trip items |
| `RESEND_API_KEY` | Retrieving forwarded travel-confirmation emails, and sending verification codes |
| `PUBLIC_URL` | This server's address as phones reach it, e.g. `https://api.wravel.app`. Links in emails (password resets) point here. Defaults to the local server; `deploy.sh` refuses to run without an `https://` one |
| `ANDROID_CERT_FINGERPRINTS` | SHA-256 fingerprints of the Android app's signing certificates, comma-separated (Play Console, App integrity). Served in `/.well-known/assetlinks.json` so Android opens reset links in the app; without them they open in the browser |
| `APPLE_TEAM_ID` | The app's Apple developer team, `D5AQ745Q3D` (the default). Leave it unset. Served, with `APNS_TOPIC`, in `/.well-known/apple-app-site-association` so iOS opens reset links in the app |
| `MAIL_FROM` | Who the server's emails (verification codes) come from, e.g. `Wravel <no-reply@wravel.app>`. Its domain must be verified for sending in Resend. Without it a local server logs each email, code included, instead of sending it; any other server answers registration with a 503, and `deploy.sh` refuses to run without it and `RESEND_API_KEY` |
| `RESEND_WEBHOOK_SECRET` | Accepting Resend's `email.received` webhook at `POST /webhooks/resend` (the webhook's signing secret, `whsec_...`). Without it the route answers 503 |
| `SUPPORT_INBOX` | The [Resend inbox](https://resend.com/docs/dashboard/inboxes/introduction) support email lives in, by address (`support@wravel.app`) or id. Resend keeps the threads, read state and folders; the admin console reads, answers and archives them through `/admin/support`, using `RESEND_API_KEY`, which then needs full access. Without it those routes answer 503. Only production needs one: each inbox is a real address |
| `TRIP_INBOXES` | The inbox addresses this server takes forwarded mail for, comma-separated; mail sent anywhere else is skipped. Required, with no default anywhere: the server does not start without it, and `newenv.sh` asks for it and writes nothing if it gets none. For example `trips@wravel.app,trip@wravel.app` in production and `trips@dev.wravel.app,trip@dev.wravel.app` on a dev server |
| `EMAIL_HASH_KEY` | Keys the hash that lets the server recognise an email without keeping it, so welcome credits stay once per inbox (`+tag` aliases and Gmail dots count as the same address) even after an account is deleted. Generated by `newenv.sh`; keep a copy and never change it, or emails recorded under the old key are no longer recognised. Nothing is encrypted with it. Without it new accounts get no welcome credits, and `deploy.sh` refuses to run |
| `APNS_KEY_ID`, `APNS_TEAM_ID`, and `APNS_PRIVATE_KEY` or `APNS_KEY_PATH` | Push notifications. Without a key, pushes are skipped. `APNS_TEAM_ID` must be `D5AQ745Q3D`, and the `.p8` key must be one created in that team |
| `APNS_TOPIC` | The app's bundle id, `app.wravel` (the default). Leave it unset. If it doesn't match the app, Apple refuses every push with `400 DeviceTokenNotForTopic`, which is logged as an error. The token is fine, so it is kept |
| `APNS_USE_SANDBOX` | `true` (default) for Xcode builds; `false` for TestFlight and App Store builds |
| `FCM_SERVICE_ACCOUNT_JSON` or `FCM_SERVICE_ACCOUNT_PATH` | Push notifications to Android. Without a key, Android devices get no pushes. The JSON key of the Firebase project's service account (Firebase console, Project settings, Service accounts: Generate new private key), on one line when inline. One key serves debug and release builds alike |
| `FCM_PROJECT_ID` | The Firebase project the app's `google-services.json` is for, `outbound-511619` (the default). Leave it unset. If tokens come from another project, Google refuses every push with `403 SENDER_ID_MISMATCH`, which is logged as an error. The token is fine, so it is kept |
| `STOREKIT_BUNDLE_ID` | The bundle id purchases must be for, `app.wravel` (the default). Leave it unset. The credit products are `app.wravel.credits.{500,1500,2500,5000}` (`app/services/purchases.py`), matching App Store Connect and the app's `Wravel.storekit` |
| `STOREKIT_APP_APPLE_ID` | Required to accept production in-app purchases |
| `STOREKIT_ALLOW_XCODE` | Accept unsigned Xcode purchases. Local servers only |
| `PLAY_PACKAGE_NAME` | The Android package purchases must be for, `app.wravel` (the default). Leave it unset. Same credit product ids as the App Store (`app/services/purchases.py`) |
| `PLAY_SERVICE_ACCOUNT_JSON` | Required to accept Android purchases (otherwise they get a 503). The JSON key of a Google Cloud service account, on one line. Set up once for every environment: enable the Google Play Android Developer API in the Cloud project, create the service account and a JSON key, then in the Play Console (Users and permissions) invite its email with "View financial data, orders and cancellation survey responses". Google can take up to a day to accept it; until then purchases get a 503 and `Google Play refused our credentials` is logged |
| `PLAY_ALLOW_TEST` | Accept license testers' purchases (`purchaseType` 0), which are free. Testers buy against the production app too, so in prod this lets any tester mint real credits: turn it off once release testing is done |

Never commit `.env`, an APNs `.p8` key, or a Firebase or Play service account key. The first two are git-ignored; keep the service account key files outside the checkout.

## Accounts

Registering needs the email to be proven, so an address can't be claimed by
someone who doesn't own it:

1. `POST /auth/register` creates the account and emails a 6-digit code (202, no
   token). Registering again with an email that hasn't been verified replaces
   that account's password and details.
2. `POST /auth/verify-email` with the code and the password they registered
   with returns a token, like logging in. The password has to match, so whoever
   registers an unverified address after its owner can't use the owner's code
   to take the account. Verifying is also when the account gets its welcome
   credits and joins the trips it was added to by email.

A code lasts 15 minutes and 5 failed tries; `POST /auth/resend-code` sends a new
one, at most once a minute. Per account and per day, at most 10 codes go out
and 20 tries can fail, across codes, so asking for new codes can't buy more
guesses; past either, it's a 429 with `Retry-After` until a day after the
first. Logging in before verifying is a 403 with
`reason: "email_unverified"`, and sends a new code. Until it is verified an
account can't be found by email, added to a trip, or matched as the sender of
forwarded mail. Accounts from before verification existed count as verified.

### Forgotten passwords

There's no code to type: the reset email holds a link that opens the app.

1. `POST /auth/forgot-password {email}` emails a link,
   `<PUBLIC_URL>/reset-password#token=...`. It always answers 204, so it doesn't
   reveal who has an account; only verified accounts get an email (an
   unverified one registers again instead). At most one a minute and 10 a day.
2. The app opens on that link and asks for a new password, then
   `POST /auth/reset-password {token, password}` sets it and returns a token,
   like logging in. Every other device is signed out and stops getting
   pushes, and the account is emailed that its password changed. A link works once, for 30 minutes, and
   only the latest one sent works.

The apps open the link because this server serves what iOS and Android check
for: `/.well-known/apple-app-site-association` (Universal Links) and
`/.well-known/assetlinks.json` (App Links, once `ANDROID_CERT_FINGERPRINTS` is
set). If the link opens in a browser anyway (no app, a computer, or a mail app
that sends links through a redirect), `/reset-password` shows a page with an
"Open in Wravel" button that hands the token to the app as
`wravel://reset-password#token=...`. Nothing can be reset in the browser. The
token is after the `#`, so a browser never sends it to the server or its logs.
Keep click tracking off for the sending domain in Resend: rewritten links don't
open the app.

## Forwarded email

A travel confirmation forwarded to the Resend inbound address becomes trip items without anyone asking for it:

1. Resend posts an `email.received` event to `POST /webhooks/resend`. The call is authenticated by its signature, checked against `RESEND_WEBHOOK_SECRET`.
2. The email is stored as a receipt and the webhook answers. Only mail sent to this environment's inbox (`TRIP_INBOXES`) is taken: say `trips@wravel.app` and `trip@wravel.app` in production, `trips@dev.wravel.app` on a dev server. Anything else the Resend account receives is acknowledged and dropped, so production and a dev server sharing one account never import each other's mail.
3. In the background the email is checked against its sender, read by Claude, and imported into the sender's trip.

An email is only imported when its From address is a registered user's email and the booking's dates match one of their trips. Otherwise the receipt is kept with the reason (`ignored`, `rejected`, or `extracted` with no trip chosen).

The forwarder decides which trips are considered, not who the booking is for: they may be passing on a confirmation another member sent them. Each item goes to the passengers the confirmation names, matched to the trip's members by email and then by name: their account's display name, or the name the organizer gave a member who has no account. If it names nobody on the trip, the item goes to the first sender in the forwarding chain who is on it, which at the latest is the forwarder. When several of the forwarder's trips match equally, the booking goes to the one that has a passenger other than the forwarder on it, if there is exactly one; otherwise to the oldest. A screenshot works the same way, except that there is no chain: with no passenger on the trip it goes to the uploader.

To set it up, add a webhook in the Resend dashboard for the `email.received` event pointing at `https://<host>/webhooks/resend`, and put its signing secret in `RESEND_WEBHOOK_SECRET`.

`POST /admin/received/mail/process` runs the same pipeline by pulling recent mail from Resend. It passes over mail for other addresses the same way. Use it to catch up on anything a webhook missed, such as mail that arrived while the server was down.

## Areas

Areas are the countries, cities, islands and regions a trip is tagged with.

- `app/seeds/countries.py`: countries and territories, hand-written.
- `app/seeds/_cities_data.py`: cities, **generated**. Do not edit it by hand.
  Edit the curated lists in `scripts/generate_cities.py` and regenerate:

  ```bash
  uv run --with geonamescache python scripts/generate_cities.py
  ```

  New cities belong in `CURATED_TRAVEL`, which is chosen by travel demand and
  appended after the original 1,000, so existing entries never change.
- `app/seeds/_regions_data.py`: islands and regions, hand-written.

Removing an entry from a list does not delete its row. Delete it through
`DELETE /admin/areas/{id}`.

## Airports

Airports are places with `category` set to `airport` and their IATA code in
`code`. The seeded list is every airport with an IATA code and scheduled
commercial service, from [OurAirports](https://ourairports.com/data/) (public
domain).

`GET /places/airports?q=…&limit=…` searches them by code and name for a
manually entered flight. Any signed-in user can call it. The order is: the
exact code, then codes starting with `q`, names starting with `q`, names with a
word starting with `q`, and names containing `q`.

- `app/seeds/_airports_data.py`: **generated**. Do not edit it by hand.
- `app/seeds/_airport_google_ids.py`: **generated** by
  `scripts/export_airport_google_ids.py`. Do not edit it by hand.
  Regenerate from the current OurAirports file:

  ```bash
  uv run --with geonamescache --with timezonefinder python scripts/generate_airports.py
  ```

The seed only adds airports whose code is not in the database yet. It never
renames, moves or removes an existing one, so an airport that closes or changes
code upstream has to be fixed by hand through `PATCH /admin/places/{id}`.

Each seeded airport also gets its Google place id from
`app/seeds/_airport_google_ids.py`, matched and reviewed once and exported from
the database where that happened. Only the ids are seeded: Google's terms allow
storing a place id indefinitely but not its address or photos, so a new server
fetches those itself (needs `GOOGLE_MAPS_API_KEY`; one billed Place Details
request per airport):

```bash
uv run python scripts/link_airports_to_google.py --skip-search
```

Until then an airport shows a "City, Country" placeholder address, which the
first Google fetch replaces.

Without `--skip-search` the script also searches Google for airports that have
no id at all, and links one only when a single airport-typed result sits within
5 km of it and its name agrees (`app/services/airport_linking.py`). After
reviewing new matches, regenerate the id list from that database:

```bash
uv run python scripts/export_airport_google_ids.py
```

## Linking imported stays

A stay imported from an email or screenshot starts with only the name and
address the booking printed. When the app opens the trip it calls
`POST /places/refresh`, which looks the stay up on Google once and links it
only if exactly one lodging result agrees on **both** name and address
(`app/services/stay_linking.py`). It then has coordinates, a photo and a
`google_place_id`. If another place already holds that Google id, the stay is
merged into it. Anything less certain is left as imported, and isn't searched
again unless its name or address is edited.

## Place photos

A place shows Google's photo by default. Each load of one is billed, and
Google's terms don't allow storing it. A place can instead be given photos of
our own, and one of them picked as its cover. Staff do this from the management
console, through `/admin/places/{place_id}/photos` and
`/admin/places/{place_id}/cover-photo`.

- A place can hold several photos. Adding one doesn't make it the cover; that
  is picked separately, and picking none goes back to Google's photo.
- Every photo records where it is from (`source_type`) and when it was
  uploaded (`created_at`):

  | `source_type` | Meaning |
  |---|---|
  | `external` | Taken from somewhere else. `source_url`, the page it came from, is required |
  | `internal` | Our own, taken by staff |
  | `user_upload` | Uploaded by a user (`uploaded_by_id`, if known) |

  `attribution` is the credit shown with the photo; `note` is for staff (a
  licence, who gave permission).
- Uploads are JPEG, PNG or WebP, up to 10 MB. Whatever arrives is stored as a
  JPEG of at most 1600 px a side with all metadata removed, a phone photo's
  location included (`app/services/place_photos.py`).
- The images are kept in the database (`place_photos.data`) and served without
  a token from `/place-photos/{id}/content`, since the apps load a cover's URL
  directly. That URL is built from `PUBLIC_URL`, so it must be the address
  phones reach the server at.
- The apps need no change. A place's `cover_photo` carries our cover when one
  is picked and Google's otherwise, and its `source` (`wravel` or `google`)
  says which. Ours may be cached on the device; Google's may not.
- To see where a photo of our own saves the most, list places with
  `GET /admin/places?sort=usage&cover=google`: the ones still showing Google's
  billed photo, with the most people on trips that haven't ended first. Each
  place in that list carries its `usage` (trips and people, in all and on
  trips still to end). Nothing is logged for this; it is counted from the
  trips as they stand. `cover` also takes `wravel` and `none`.
- The same list filters by `category` (the values in use come from
  `GET /admin/places/categories`), `area_id`, `has_area` and `google_linked`,
  and its `X-Total-Count` header says how many places match in all.
- Deleting a photo removes the image and its URL stops working, which is how
  a photo is taken down if its owner asks.

## Place search

The app searches for places through
`GET /places/proximity-search/{trip_id}?q=…&session_token=…`, which calls
Google Places Autocomplete for it. It also takes `date` (the day being
planned) or `item_id` (the item being edited). The server uses the trip to
make nearby results rank higher. It only ever biases, never filters, so a place
the user names is found wherever it is (`app/services/search_bias.py`):

1. The places booked on that day: a circle around where the user sleeps, or
   else where the day's last transit leg arrives, or else its latest stop. Its
   radius is 20 km, grown to take in the day's other stops, up to 50 km.
2. Nothing that day: a 50 km circle around where the day before ended, or
   else where the day after starts (so the day before a flight home is still
   at the departure end).
3. Nothing nearby: one box around the trip's geocoded areas, however wide. A
   trip of Japan then Korea gets a box over both, so Korea isn't buried before
   anything is booked there.
4. No usable area: a 50 km circle around the closest booked day of the trip,
   however far away (the earlier day on a tie).
5. Nothing booked at all: a 50 km circle around the device's `lat`/`lng`, if
   the app sends them.

The app should send `lat`/`lng` whenever it has them. With no hint at all,
Google ranks by where the request comes from, which is this server, not the
phone.

The app picks a result by sending its `google_place_id` and the same
`session_token` to `POST /places`. Google then bills the search as one session.

Areas get their coordinates from Google through `POST /admin/areas/geocode`.
It takes batches of `limit` (default 50) and reports how many are
`remaining`. Run it until that reaches 0, then again before the coordinates
pass Google's 30-day caching limit. An area that hasn't been geocoded is just
left out of rule 3.

## Tests

```bash
uv run pytest
```

The suite needs the database server running. It drops and recreates a database
named `wravel_test` on the server `DATABASE_URL` points to, and builds it with
the real migrations. It does not touch the main database, but do not run it with
`DATABASE_URL` pointed at a production server.
