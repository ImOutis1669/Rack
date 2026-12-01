# Rack — CLAUDE.md

Personal, self-hosted, single-user cross-marketplace fashion feed (eBay UK, Vinted UK, Grailed).
Host: the user's Windows gaming PC (Ryzen 5 7600X, 32 GB, RTX 4070 Super) via Docker Desktop, not an N100.
Ranks listings by an explicit taste profile (wardrobe/wishlist CLIP embeddings, designers, free text, fit),
not by click history. Saved "hunts" push alerts via ntfy/Telegram/Web Push.
Full approved plan: see "Phases" below; deviations must be discussed with the user first.

## Architecture
- `backend/rack/` — Python 3.12, FastAPI, SQLAlchemy 2 async (asyncpg), Alembic, Pydantic v2 settings.
  - `api/` HTTP routes (all under `/api`, session-cookie auth except `/api/auth/*`, `/api/health`).
  - `sources/` one adapter per marketplace implementing `SourceAdapter` (`base.py`), all HTTP via
    `RateLimitedClient` (`http.py`): ≥10 s/request/source + jitter, backoff, one in flight, honest UA.
  - `parsing/` measurements/sizes/condition parsers (pure functions).
  - `embeddings/` open_clip ViT-B-32 on CPU (worker only; API never imports torch), cached per image URL
    hash. `images.py` sanitises uploads (EXIF stripped, re-encoded JPEG) and guards pasted URLs (SSRF).
  - `ranking/` planner → filters → scoring → explain; MMR/exploration applied at request time in
    `api/feed.py` (sort=best). Optional LLM re-rank deferred to Phase 5.
  - `profile.py` taste profile schema (JSON in the single `profile` row); `store.py` profile/app_state
    helpers. Anything that changes ranking calls `bump_version()`; the worker rescores when the
    version, embeddings or listings change (`app_state['scoring']`).
  - `pricing/` FX (ECB via frankfurter.app), landed-cost estimate, deal score.
  - `notify/` ntfy (default), Telegram, Web Push.
  - `worker/` APScheduler process: source refresh (planner-driven, rotating cursor in
    `app_state['planner']`), embed+score every 60 s; later hunts and price drops.
- `frontend/` — React + Vite + TS + Tailwind PWA, TanStack Query. Built into the backend image and
  served by FastAPI at `/` (single origin).
- `shared/` — `@rack/shared`: plain TS both apps import (iOS step 2): `types`, `client`
  (`createApi({ baseUrl, fetch, credentials, authHeaders, onSignedOut })`: web = cookie + CSRF
  header in `frontend/src/api/client.ts`, app = bearer token), and the pure `lib` modules (format,
  units, landed, seller, vote, hunts, bought, tasteItem, wardrobeValue, trend, grid, thumbs, safe,
  seen, share, snapshot, sheetDrag) with their tests. No runtime deps, no React/RN; only browser
  APIs RN also has. Platform defaults stay in each app (web: `lib/share.ts` browser share env,
  `lib/snapshot.ts` localStorage). Web-only modules (motion, perf, prefetch, push, viewport,
  utils, useScrolled) stay in `frontend/src/lib`. Own Vitest tests (`cd shared && npm test`,
  `npx tsc --noEmit`). Wired via tsconfig `paths` + Vite alias
  (frontend), `paths` + Metro `watchFolders` + Jest `moduleNameMapper` (mobile); the Dockerfile
  copies `shared/` to `/shared` next to `/web`.
- `mobile/` — native iOS app (v2.0 work, `docs/ios-brief.md`): Expo SDK 58, RN 0.88, expo-router,
  TypeScript, Jest via jest-expo (`npm test`, `npm run typecheck`, `npx expo-doctor`). Add packages
  with `npx expo install`. Read `mobile/AGENTS.md` (Expo's own rules: check versioned docs, never
  edit generated `ios/`). No Mac: test in Expo Go on the user's iPhone; builds are unsigned `.ipa`
  from GitHub Actions, sideloaded with a free Apple ID. Font/icons: the user's own Neue Montreal
  and Basil files in git-ignored `mobile/assets/private/` (user's choice 2026-11-17), never
  committed; CI gets them from an encrypted secret and must encrypt the `.ipa` artifact (public
  repo artifacts are downloadable). Fallback: SF Pro + SF Symbols.
  `npm run private-assets` builds them (fonts, `basil.json`, Basil PNGs for native bars,
  `index.ts`); import as `@rack/private` (Metro `resolveRequest` / tsconfig paths fall back to
  `src/private/fallback.ts`; Jest always uses the fallback).
  Shell (step 3): `src/app/_layout.tsx` (fonts, `Stack.Protected` login guard), `(tabs)/`
  NativeTabs with one stack per tab, `profile/` modal (v2.1: was `settings/`), `login.tsx`.
  v2.1 (step 6): tab pages render `components/HeaderButtons` (`title` = inline title on the left
  via `Stack.Toolbar.View hidesSharedBackground`; right group = the page's buttons + the avatar
  `Stack.Toolbar.View` that pushes `/profile`); `tabPageOptions(title)` hides the native title,
  large titles are off everywhere. `app/profile/_layout.tsx` is one flat stack: index (photo via
  expo-image-picker square crop, name, rows), password (`Session.changePassword` stores the new
  token the server returns), privacy, and `settings/*` (moved from `app/settings`; paths are
  `/profile/settings/...`). `app/(tabs)/(feed)/search.tsx` = `/search` with `Stack.SearchBar`;
  "Save as hunt" uses the `['huntPrefill']` cache like the listing sheet. `lib/useAccount.ts`,
  `components/Avatar.tsx` (expo-image with the bearer headers). The project has no ESLint:
  `npx expo lint` tries to install it and rewrites package.json, so don't run it. Auth:
  `src/lib/session.ts` (`Session`: token + server in expo-secure-store,
  WHEN_UNLOCKED_THIS_DEVICE_ONLY; any 401 with a token signs out and clears the query cache;
  https servers only). Server from `EXPO_PUBLIC_RACK_URL` in git-ignored `mobile/.env.local`.
  Typed routes are off (`experiments.typedRoutes` removed): the generated types flipped between
  `/settings` and `/settings/index`. NativeTabs only sees `NativeTabs.Trigger.Icon` as a direct
  child of its Trigger (no wrapper components). Feed (step 4): `src/features/feed/` (params
  context shared with the `filters` form sheet, `useFeed` = visit + infinite query + snapshot +
  `SeenBatcher` flushed on background, `useRefresh` = pull to refresh, `useListingActions` with
  haptics); `components/ListingTile` (expo-image with `session.imageHeaders()`: bearer +
  `Accept: image/avif`; `Link` with a native `Link.Menu`). Device cache rules (`lib/storage.ts`,
  expo-sqlite kv-store): snapshot via shared `snapshot`, photo cache emptied when 24 h old (start
  + foreground) and with the snapshot on log out / any 401. The listing route `listing/[id]`
  reads the listing the tile put in the query cache (`['listing', id]`). Listing sheet (step 5):
  `app/listing/[id].tsx` + `app/bought/[id].tsx` (form sheet); `components/PhotoPager`
  (UIScrollView zoom, `lib/doubleTap.ts`: one-finger taps only); `lib/listingState.ts` = save /
  vote / hidden shared by tile and sheet via `useSyncExternalStore` snapshots that change identity
  per update (reading a module Map directly got memoized by the React Compiler: stale UI);
  `lib/share.ts` = RN Share. "Hunt for this" stores `['huntPrefill']` in the query cache and
  `router.dismissTo('/hunts')` (step 6 reads it). `Icon` wraps everything in a
  `pointerEvents="none"` View (SF SymbolView swallowed taps); `system` forces the SF Symbol;
  `SF_ONLY` (bookmark) always uses SF Symbols. Step 6: `components/ListingGrid` (feed, Saved,
  hunt matches), Saved tab (refetch on focus, drops unsaved/bought at once), Hunts stack
  (`index`, `[id]` matches, `form` sheet; `['huntPrefill']` opens the form once),
  Wardrobe stack (`index` with the SwiftUI segmented `Picker` from `@expo/ui` as
  `components/Segmented`, `add` sheet with expo-image-picker (compatible mode = JPEG, up to 20),
  `[id]` item sheet with edit mode, native date picker, ActionSheetIOS delete). The edit-draft
  helpers (`draftFrom`, `draftErrors`, `patchFrom`, `photoState`) moved to `shared/tasteItem`.
  `@react-native-segmented-control` was tried and dropped (its types don't fit React 19).
  Never put helpers or tests under `src/app/`: every file there is a route.
  Settings (step 7): `app/settings/*` pages (style, designers, fit, sizes, budget, feed,
  alerts, hidden, sources), pure form rules in `features/settings/profileForm.ts` (tested),
  `useProfile.tsx` (`WithProfile`, `useSaveProfile`, header `SaveButton`). Headers are
  transparent on iOS 26: every vertical ScrollView under one needs
  `contentInsetAdjustmentBehavior="automatic"` (first rows were hidden, step 7).
  Polish (step 8): `features/lock/AppLock.tsx` (expo-local-authentication; RN `Modal` so it
  covers native sheets; policy in `lib/lockPolicy.ts`), `lib/online.ts` (TanStack
  online/focus managers from expo-network + AppState), `lib/errors.ts` + `StatusBanner`
  (snapshot fallback when a list fails), `lib/useReduceMotion.ts` (one shared subscription),
  `lib/perfStore.ts` + `components/PerfOverlay.tsx` (frame maths in `shared/perf`, moved from
  the web), app icon from `assets/icon.svg` via `npm run app-icon`. jest.mock factories may
  only use variables named `mock*`.
  Build (step 9): `.github/workflows/ios-build.yml`, workflow_dispatch only, `macos-26`, newest
  Xcode >= 26.4 (SDK 58 minimum), `expo prebuild` + `xcodebuild ... CODE_SIGNING_ALLOWED=NO`,
  Payload zip -> `.ipa`, then 7z AES-256 with `-mhe` (secret `RACK_IPA_PASSWORD`, required)
  and a 1-day artifact. Private assets: secrets `RACK_ASSETS_1..8` (48 KB secret limit;
  `npm run pack-secrets` tar.gz + base64 + split into git-ignored `mobile/.ci-secrets/`);
  server: secret `RACK_URL`. Actions pinned to commit SHAs. Never put the tailnet hostname in
  the repo (public): docs use placeholders. User guide: `docs/ios-sideload.md`.
  The browser pane's web
  build of the app errors (no Keychain/SQLite on web): ignore it, the app is iOS only. Expo Go on the user's iPhone: Metro with
  `REACT_NATIVE_PACKAGER_HOSTNAME` = this PC's Tailscale IP (launch.json "mobile"; 8081 is often
  taken, Metro then uses 8082).
- Postgres 16 + pgvector (512-d, HNSW). No Redis.
- Compose services: `db`, `api`, `worker`, `ntfy`, `cloudflared` (profile `tunnel`).

## Commands
On this Windows dev box uv lives at
`%LOCALAPPDATA%\Microsoft\WinGet\Packages\astral-sh.uv_Microsoft.Winget.Source_8wekyb3d8bbwe\uv.exe`
(not on PATH in agent shells; prepend it).
- Backend tests: `cd backend && uv run python -m pytest` (Windows Application Control now blocks the
  generated `pytest.exe` too, since 2026-11-16) (`-m "not db"` skips Docker-backed tests,
  `-m "not slow"` skips the real CLIP test)
- Dev server: `cd backend && uv run uvicorn rack.api.main:app --reload` + `cd frontend && npm run dev`
  (Vite proxies `/api` to :8000; set `RACK_COOKIE_SECURE=false` for http dev)
- CLI: use `uv run python -m rack.cli …` on this PC (Windows Application Control blocks the
  generated `rack.exe`); inside Docker `rack …` works.
- Demo data: `python -m rack.cli load-fixture {ebay|vinted|grailed} <fixture>`
- Live probe + record fixture: `python -m rack.cli probe vinted "query" --record tests/fixtures/vinted/x.html`
  (Vinted fixtures are trimmed to the result objects; Grailed drops `_highlightResult`)
- Lint/types: `cd backend && uv run ruff check . && uv run mypy rack`
- Dependency audit: `sh scripts/audit.sh`
- Frontend tests: `cd frontend && npm test` (+ `npx tsc -b --noEmit`); shared code:
  `cd shared && npm test && npx tsc --noEmit`; iOS app: `cd mobile && npm test && npm run typecheck`
- Whole stack: `docker compose up --build`
- Migrations: `cd backend && uv run alembic upgrade head`

## Frontend design
`DESIGN.md` is the UI source of truth (tokens, type, navigation, Magic UI usage), guided by the
project skill `.claude/skills/rack-apple-design` (combined from three MIT design skills). Shared pieces:
`components/ui` (buttons, sheet, grouped rows, switch), `components/AppShell` (`PageShell` = per-page glass top bar;
`AppTabs` = iPhone dock + desktop tabs, mounted once in `main.tsx` so the pill slides between pages), `components/magicui/*` (adapted Magic UI, MIT), icons only via `components/icons/Icon.tsx` (Basil from the user's own pack, git-ignored, else lucide; see DESIGN.md "Icons"). Use `cn()` from
`lib/utils` (tailwind-merge knows the custom text sizes and radii). UI font: Neue Montreal from the
user's own files, owner-only from v2.1: git-ignored `frontend/private/` (fonts + `basil.json`,
copied to `/app/private` in Docker, `RACK_PRIVATE_DIR`) served by `api/owner_assets.py` to the
owner only; `lib/ownerAssets.ts` adds the @font-face rules and loads the icon pack
(`components/icons/iconPack.ts` store, markup validated) after an owner login, clears them on
log out. Never put them back in `public/` or the bundle. System stack (SF Pro) as fallback;
never bundle Apple font files. Numbers: `.tabular` (see DESIGN.md "Type").
Web v2.1 (step 5): the gear is gone; `components/profile/AvatarButton` (photo or initials) opens
`ProfileSheet` (one sheet with its own view stack: main, sources, password, privacy, delete;
log out / everywhere / delete call `leave()`, which clears snapshots, owner assets and the
query cache and reloads `/`). Settings no longer has the account group. Pages: `/search`
(`pages/Search.tsx`, from the magnifier in the feed header: debounced instant search, live
search polling every 2 s, recent searches in localStorage `rack.recentSearches`, "Save as hunt"
via the Hunts `prefill` state), `/friends` (owner: invites, people, revoke), `/join#code`
(`pages/Join.tsx`, shown when logged out). Hunt form: friends get hourly or slower only
(`shared/hunts` `intervalsFor`, `withinLimits`). Shared: `shared/src/account.ts`,
`shared/src/search.ts`, `ApiError` (status + Retry-After) in the client. Dev against another API:
`RACK_API_PROXY=http://127.0.0.1:8001 npm run dev`.

## Conventions
- Small, typed, testable modules; parsers are pure and tested against `backend/tests/fixtures/<source>/`.
- Secrets only in `.env`; keep `.env.example` in sync.
- A broken source must never break the feed: catch in the adapter boundary, record in `source_health`.
- No proxy rotation, CAPTCHA solving, TLS-fingerprint spoofing, account logins or purchase automation.
  If a source's real behaviour differs from the plan, stop and tell the user.
- Brand is only ever a positive signal; unknown brand scores neutral (0), never negative.
- Commit at the end of each phase after tests pass.
- APScheduler 3 needs a real coroutine function (bound `async def` method), not an object with async
  `__call__` — the latter is silently never awaited.
- Scoring constants (cosine calibration bands, neighbour thresholds) live at the top of
  `ranking/scoring.py`. They are educated guesses for CLIP ViT-B-32 and need tuning on real listings.
- No "replica" in default banned words: Maison Margiela sells a genuine "Replica" line.
- Sources (checked live 2026-11-15, see module docstrings):
  - eBay: official Browse API. Production keys are in `.env.worker` (never print them).
    **No eBay user data is stored** (user's Marketplace Account Deletion exemption: "I do not persist
    eBay data"): the adapter never parses the seller or item city/postcode, `raw` is an allow-list
    (`ebay.RAW_KEYS`, so recorded fixtures are clean too), `privacy.scrub` re-checks at ingest, and
    the hourly `ebay_retention` worker job deletes eBay listings that are inactive or unseen for
    `RACK_EBAY_RETENTION_DAYS` (7; votes/saves on them go too). "Hide seller" is disabled for eBay.
    Live behaviour (probed 2026-11-16): quota 5,000 searches + 5,000 item lookups per eBay day
    (resets 08:00 UTC). Search returns photos as 225 px `s-l225`; getItem returns the same photo
    id as `s-l1600`, so `ebay.full_size_image` stores every eBay photo as `s-l1600` (v1.2,
    migration 0016; docs/perf-v1.2.md). Search summaries have no size/brand/department, so the worker's
    `ebay_details` job looks each new listing up once with getItem (`RACK_EBAY_DETAILS_DAILY_CAP`
    1000, 20 per 2-min run); until then size comes from the title (`parsing.size_from_title`).
    Searches add `deliveryCountry:GB` (imports allowed; most archive stock is JP/US). Women's items
    are skipped (category names / getItem Department); getItem-detected ones get
    `listings.excluded='womens'` so searches don't reactivate them. Daily call counts live in
    `app_state['ebay_usage']` and show in the Sources sheet. Fixtures are made-up values in the
    real shape: never commit real eBay responses.
  - Categories (v1.2 adds Accessories, ids checked live 2026-11-17): eBay Men's Accessories 4250
    plus Men's Jewellery 10290 (search takes one id, so Accessories is two searches, merged:
    `EXTRA_CATEGORY_IDS`); Grailed menswear facet `category:accessories`; Vinted Men >
    Accessories 82. Listing categories come from the title (`parsing/categories.py`, accessories
    checked last so "belted coat" stays outerwear) at scoring time; migration 0017 bumped the
    profile version so everything was rescored.
  - Vinted: `/api/v2/catalog/items` is gone (404); parse `productItem` objects from the Next.js
    flight data of `/catalog?search_text=…`, men's catalogue ids from the page's own tree.
    price_gbp includes the compulsory buyer-protection fee. DataDome is present.
  - Grailed: grailed.com is Cloudflare-blocked (also for headless Chromium). User chose to query
    Grailed's Algolia index directly with the public search-only key (in .env), honest UA, no browser
    impersonation headers. Index has no descriptions; hits that don't ship to the UK are dropped.
  - Vestiaire Collective was removed in v1.2 at the user's request (it ran through a paid Apify
    actor because the site blocks Rack). Migration 0018 cleared its data. Only eBay, Vinted and
    Grailed remain; don't re-add it without asking.
  - Sizes: Grailed shoe sizes are US; the adapter stores them as "US 10" (`grailed.us_shoe_size`,
    migration 0022 fixed stored rows). `parsing.categories.size_matches` compares shoe sizes that
    name their system by size, never by the bare number ("US 13" is not "UK 13"). With "size
    must match", queries carry `SearchQuery.sizes` and Grailed narrows its category facet to
    `category_size:<cat>.<size>` (`grailed.category_group`); a size it can't name exactly leaves
    that category unrestricted. Vinted's search page has no size ids to map (checked live
    2026-11-17) and eBay can't filter by size: both still filter after fetching.
  - Rack itself does no CAPTCHA solving, fingerprint spoofing, browser UA impersonation or proxying.
- Dedupe (`ranking/dedupe.py`): pHash ≤ 6 bits AND CLIP ≥ 0.96 AND compatible brands (checked per
  group) AND title-word overlap ≥ 0.2; hashes shared by > 5 listings are placeholders. Known miss:
  near-identical photos + titles of genuinely different items (e.g. two lookbooks) still merge.
- The worker stores the last refresh time; restarts don't re-run searches early. Manual refresh
  (per person): `api/refresh.py` writes `requested_at` in the asker's `user_state['refresh']`; the
  worker's `ManualRefresh` job (every 10 s) runs the oldest waiting request (one at a time, shared
  lock with the 30-min refresh) with only that person's searches (`planner.tailored_streams` /
  `tailored_batch`: 2 loved-designer slots, 1 wishlist, 1 liked/curious/adjacent, each stream with
  its own cursor), counts their eBay searches, then embeds and scores them unthrottled. Cooldowns
  `RACK_MANUAL_REFRESH_COOLDOWN_MINUTES` (owner, 2) / `RACK_FRIEND_REFRESH_COOLDOWN_MINUTES` (15);
  `RACK_MANUAL_QUERIES` (owner, 8) / `RACK_FRIEND_MANUAL_QUERIES` (4) searches per refresh. The
  30-min background refresh stays shared, but `merge_plans` gives the owner
  `RACK_OWNER_ROTATION_SHARE` (3) searches per round for each active friend's one (user's choice
  2026-11-17: friends barely use Rack). Owner live search cooldown 10 s.
  "New for you": `GET /api/feed/fresh` = listings first seen after the asker's latest refresh
  `started_at` that score at least their `FRESH_TOP` (300th) best, through the same
  `visible_listings` query as the feed; both apps show it as a strip on the default feed, leave
  its listings out of the grid, and hide seen items from `shared/src/fresh.ts` `hideSeenSince`
  (later of visit start and refresh start). Closing it is per refresh (`rack.freshDismissed`).
- Vinted likes import (`vinted_export.py`, `api/imports.py`, `worker/vinted_import.py`): the
  user uploads Vinted's personal-data export in Settings; the web app pulls only
  `favourite_items/index.html` out of the zip in the browser (`lib/zipEntry.ts`) and the server
  reads only that page from a whole zip too (never messages, invoices or addresses; nothing of
  the export is stored). Items Rack has are liked at once (an existing Rack vote wins); the rest
  are queued in `user_state['vinted_import']` and the worker fetches one item page every 10 s
  through the shared Vinted adapter (same rate limit as searches), adds it (sold ones kept,
  inactive) and likes it; 404s are counted, a 403/429 pauses that import 30 min. Price is the
  item page price + Vinted's buyer protection (£0.70 + 5%, estimated). `embed_listings` also
  embeds inactive listings someone liked, so sold likes still shape taste.
- Scale (outage 2026-11-20 to 12-01; `tests/test_scale.py`): never bind one parameter per listing
  (Postgres allows 32,767) and never decode a whole table at once on the worker's event loop:
  `worker/taste.py` reads `PAGE` rows at a time and does numpy/clustering in `asyncio.to_thread`.
  `assign_clusters` skips unchanged data (`_cluster_signature`); `EmbedAndScore.run` isolates each
  step; jobs use `misfire_grace_time=None`. On 60k listings (gaming PC): cluster 21 s, two users
  92 s, longest loop freeze 0.3 s.
- Gallery (`api/gallery.py`): opening a listing fetches its item page on demand (Vinted only;
  ≤ once/day/listing) for all photos + description; `ingest.set_images` keeps the fuller photo set
  and `description` is coalesced, so search refreshes don't wipe them. eBay search already has all
  images; Grailed exposes only the cover photo + `photo_count`.
- `docs/security-audit-prompt.md`: the user's audit prompt. Audits: `docs/security-audit-2026-11-16.md`
  (v1.0) and `docs/security-audit-2026-11-17.md` (v2.1 multi-user, RACK-21 to RACK-30). Account
  photos (profile, wardrobe) are served with `api/private_files.py` `private_file()` (private,
  no-cache, ETag, 304): never a long browser cache for anything that belongs to one account.
- Evaluated and not used: `ebay-node-api` (still needs eBay keys; wraps the same APIs).

- "I bought it" (`api/purchases.py`): copies the listing's first photo (marketplace CDNs only,
  SSRF-checked) and title into a wardrobe `taste_items` row with source, URL, brand, size,
  `purchase_price_gbp`, `purchased_at` and a `saved_snapshot`; deletes the Saved row (so price
  checks stop). The listing row is never deleted; bought listings are hidden from the feed and
  hunts. `POST /api/taste/{id}/undo-bought` restores Saved exactly. Toasts take an optional action.
- Wardrobe items (minimal Wardrobe, migration 0015): `name` (display; photo labels moved here from
  `note`), `purchase_date`, `category` (else inferred from the name: `effective_category`).
  `text` stays the feed's taste text. Bought items keep their own `listing_url` after the listing
  is deleted. Tiles (`components/TasteItemView.tsx`) are photo + brand + name + value; the item
  sheet shows only fields with values and has an edit mode with delete / move back to Saved.
- Wardrobe value (5a): `purchase_price_gbp` + `custom_value_gbp` on wardrobe items, set via
  `PATCH /api/taste/{id}` (no rescore). Totals are computed client-side in pence
  (`lib/wardrobeValue.ts`): worth = your value, else the estimate, else what you paid.
- Resale estimate (5b, `pricing/resale.py`, worker `resale` job every 2 min): brand = item's
  brand or a listed designer in its label; candidates = 600 nearest listing photos (pgvector),
  filtered to the same brand and category; closest 15 with cosine >= 0.65 (home photos score lower than shop photos); median asking price;
  needs >= 3 (confidence: 3-4 low, 5-9 medium, 10+ high). Re-runs every 6 h, or at once when the
  photo, brand or label changes (`estimate_at = NULL`).
- Sold prices (5c, user's choice 2026-11-16): Grailed's public sold index `Listing_sold_production`
  (same key; probed live: sold_price, sold_shipping_price, sold_at). Worker `sold_prices` job: one
  6 queries (one per 30-day slice of the last 180 days, 40 hits, label words as optionalWords)
  per branded wardrobe item per day into
  `sold_listings` (item data only, `parse_sold` never reads `user`; kept 200 days); cover photos
  embedded in the embed/score loop. Estimate = median sold price of >= 5 similar sales in 90 days,
  else asking. Trend (`pricing/trend.py`): median of the last 30/90 days vs the period before,
  >= 5 sales each side, |change| < 5% = steady; monthly medians for the sparkline. Daily estimate
  snapshots in `estimate_snapshots`. eBay sold data needs Marketplace Insights (not available).

## Phases
0. Setup  1. Skeleton (eBay, basic feed, auth)  2. Taste + ranking  3. More sources + health + dedupe
4. Hunts + notifications  5. Polish (PWA, deal score, landed cost, Web Push, README)

Status: v2.1 done (2026-11-17), tagged `v2.1`: friends' accounts by invite (per-user data,
scoring and alerts, one shared crawler), Profile in place of the gear (web + iOS, profile photos),
search across all sources (instant + live), owner-only font/icons, iOS inline titles, security
audit RACK-21..30. Plan docs/v2.1-plan.md, release notes docs/release-notes-v2.1.md. Cloudflare
Tunnel / public access moved to a later version. The live server still ran v2.0 at release (the
user rebuilds when they choose; owner username `RACK_OWNER_USERNAME=Outis` is in `.env.api`).
Earlier: v2.0 done (2026-11-17), tagged `v2.0`: the native iOS app (`mobile/`, docs/ios-brief.md
steps 0-9), shared code in `shared/`, the app's bearer-token login, and the hunt-match pruning
fix. Built by GitHub Actions and sideloaded (docs/ios-sideload.md); release notes
docs/release-notes-v2.0.md. Earlier: v1.2 done (2026-11-17), tagged `v1.2`: docs/v1.2-brief.md features 1-7 (top-bar glass,
app-level dock, Neue Montreal + 35px titles, swipe-down sheets, full-size eBay photos + AVIF
thumbnails, Accessories, Vestiaire removed) plus Basil icons, the Magic Card orb login and five
craftwork design skills. Release notes: docs/release-notes-v1.2.md; photo numbers:
docs/perf-v1.2.md. Earlier: v1.1 done (2026-11-16), tagged `v1.1`: docs/v1.1-brief.md features 1-6 plus the
docs/v1.1-part2-brief.md features the user folded into v1.1 (design skill, Liquid Glass, feed title,
minimal Wardrobe, performance). OLED mode was dropped by the user. Release notes:
docs/release-notes-v1.1.md; performance numbers: docs/perf-v1.1.md.
Performance notes (v1.1):
- Tiles use `/api/img/{image_id}?w=480|640|960` (api/thumbs.py, rack/thumbs.py): AVIF 70 when the
  request's Accept allows it, else WebP 85 (v1.2, `Vary: Accept`), fetched with
  `embeddings.images.fetch_listing_image` (allowlist, pinned IP, no redirects, 10 MB), cached in
  RACK_DATA_DIR/thumbs as `<sha256(url)>_<w>_v<SETTINGS_VERSION>.<fmt>`, pruned hourly by age (7 d)
  and size (1 GB). Wardrobe: /api/taste/{id}/thumb. Tile URLs carry `v=` (lib/thumbs.ts:
  THUMB_VERSION + hash of the photo URL) because the browser caches them as immutable for a
  week: bump THUMB_VERSION together with SETTINGS_VERSION.
- Instant start: `lib/snapshot.ts` keeps the default feed's first page and Saved in localStorage
  (24 h) as placeholder data; cleared on logout / logout-all / any 401. Not TanStack persistence:
  the feed key includes the visit start, which changes every open.
- `components/VirtualGrid.tsx` (@tanstack/react-virtual, window scroll, masonry lanes from
  `lib/grid.ts`) for feed and Saved; scroll position remembered per view while scrolling.
- Prefetch (`lib/prefetch.ts`): gallery on touch for all, on view except Vinted (its details fetch
  vinted.co.uk). Next page ~6 rows early.
- Pages except Feed and the listing/bought sheets are `React.lazy`. Motion runs under `LazyMotion`
  (`strict`) with async `domMax`: use `m.*` elements, never `motion.*`.
- The API gzips text (not images); `/assets/*` immutable, the shell `no-cache`.
- `?perf=1` shows an on-device readout (components/PerfHud.tsx). The Claude browser pane draws no
  frames when idle, so it fires no scroll events / rAF / IntersectionObserver: tests dispatch
  `scroll` by hand, and smoothness is measured on the iPhone.
Earlier status: security phase done (docs/security-audit-2026-11-16.md, all 11 findings fixed and
covered by tests/test_security.py). Before going public the user still needs a strong password
and the tunnel + Cloudflare Access.
Security notes:
- Secrets are split: `.env` (shared), `.env.api`, `.env.worker`, `.env.tunnel` (see compose).
- Auth: CF-Connecting-IP is trusted only from `RACK_TRUSTED_PROXIES` (cloudflared; lookup capped
  at 1 s, failures cached 10 min); global login cap; session secret must be >= 32 chars. uvicorn
  runs with `--no-proxy-headers`.
- Accounts (v2.1 step 1, docs/v2.1-plan.md): `users` + `invites` (migration 0019),
  `rack/accounts.py` (username/password/display-name rules, invite codes, `ensure_owner` creates
  the owner from `RACK_PASSWORD_HASH` + `RACK_OWNER_USERNAME` on the first login while the table
  is empty, keeping the old epoch). Cookie/token claims `{u, e, p}` = user id, that user's
  `session_epoch`, password fingerprint; checked per request against a 5 s per-user cache
  (`forget_user(id)` after changing epoch/password/disabled). `require_user` returns
  `CurrentUser` (`require_session` is the old alias; `User` annotated type), `require_owner`
  for `/api/admin/*` (users list/disable/enable/delete, invites create/list/revoke; the owner
  can't be changed there). Login: unknown users verify against a dummy hash, one generic error;
  limits per IP + global 60 (`attempts`) and per username (`user_attempts`). Sign-up
  `POST /api/auth/signup` needs the CSRF header, invite looked up by SHA-256 `FOR UPDATE`; bad /
  used / revoked / expired codes give one answer and count in `signup_attempts`. Invite links
  are `/join#<code>` (fragment). `POST /api/auth/password` re-issues this device's cookie or
  token. CLI: `rack reset-password <user>`, `rack users`. Tests: `tests/test_accounts.py`.
- Per-user data (v2.1 step 2, migration 0020): every personal table has `user_id` (FK users,
  ON DELETE CASCADE, so deleting a user removes everything theirs): `profile` (one per user),
  `designers`, `adjacent_designers`, `taste_items`, `hidden`, `hunts` (matches through the
  hunt), `notifications` (key unique per user), `push_subscriptions` (an endpoint belongs to
  whoever subscribed it last); `listing_scores`, `feedback`, `saved`, `seen` are keyed
  (user_id, listing_id). `user_state` (user_id, key) holds visits, scoring version/at and eBay
  searches per day; `app_state` keeps only global keys (`scoring.changed_at` = listings changed,
  via `store.mark_listings_changed`). Shared: listings, images, embeddings, prices, sold
  listings, source health. Every route takes `user: User` and filters by `user.id`;
  `store.get_owned(session, Model, id, user_id)` = row or 404. Uploads go to
  `uploads/<user id>/` (`image_path` is relative, older owner files stay at the top level).
  Worker: `active_users` = enabled and seen in 30 days, plus the owner. `rescore` builds
  listing features once and scores each due user (~17 s per user on 15k listings): at once
  when their profile version moved; when only listings changed, the owner at once and friends
  every `RACK_FRIEND_RESCORE_MINUTES`. Planner: `merge_plans` round-robins all active users'
  queries, deduped by (text, category), higher price cap wins; same batch size and rate limits.
  Hunts, price drops and estimates use the row's user (profile, designers, hidden, scores,
  bought); `build_channels(..., user_id, owner)`: owner = ntfy + Telegram + Web Push, friends
  = Web Push to their own devices. LLM re-rank: owner only. Friends' caps (`RACK_FRIEND_*`):
  5 hunts, >= 60 min interval and run-now, sold-price checks for their first 30 wardrobe items.
  Sources health: everyone; the eBay quota line owner only. Tests: `tests/test_multiuser.py`
  (route-auth sweep, owned-table list, IDOR matrix, cascade delete, per-user scoring, planner,
  caps, migration 0020 on single-user data). Dry run on a copy of the real DB (2026-11-17):
  identical row counts after upgrade and after downgrade; everything owned by the owner.
- Profile (v2.1 step 4, step 3 folded in): `api/me.py` = `GET/PATCH /api/me` (display name),
  `PUT/DELETE/GET /api/me/avatar` (`rack/avatars.py`: EXIF rotation applied, centre-cropped
  512 px JPEG, no metadata, `RACK_DATA_DIR/avatars/<id>.jpg`; URL `?v=avatar_version`, cached
  private + immutable; body limit 10 MB in `main.py`), `DELETE /api/me` (password, friends
  only; `rack/account_files.py` removes their uploads dir, cached upload thumbnails and photo,
  then the row cascades). Only your own photo is served; the owner sees friends' at
  `/api/admin/users/{id}/avatar`. Admin users list adds `avatar`, `hunts`,
  `ebay_searches_today`; admin delete removes files too. Tests: `tests/test_profile_me.py`.
- Search (v2.1 step 4b, migration 0021): `GET /api/search?q=` (`api/search.py`, `rack/search.py`)
  = full-text ('simple' config, brand + title + description) OR trigram `%>` on
  lower(brand || ' ' || title) (`pg_trgm`, `word_similarity_threshold` 0.45 via SET LOCAL);
  the SQL expressions are literal and must match the 0021 index expressions exactly. Ranked by
  ts_rank*2 + word_similarity, then your score; filters source/category (your score row)/size/
  condition/price, offset cursor. Applies your hidden sellers/brands/excluded designers and
  bought items, not budget/size/banned words. Timed on a copy of the real data (15k listings):
  9-49 ms, both indexes used. Live: `POST /api/search/live` queues a `search_requests` row (one
  pending per user; cooldown `RACK_LIVE_SEARCH_OWNER_SECONDS` 30 / `_FRIEND_SECONDS` 120; at
  most `RACK_LIVE_SEARCH_QUEUE` 5 queued); worker job `live_search` (every 5 s,
  `worker/live_search.py`) runs each request once per source in parallel through
  `shared_adapters()` (same rate limits as the crawler), appends ids/results per source
  atomically, counts eBay searches per user, marks listings changed; rows older than a day
  are deleted, `running` > 10 min becomes `error`. `GET /api/search/live/{id}` (owner of the
  request only) returns status + hydrated items. Tests: `tests/test_search.py`.
- iOS app auth (iOS step 1): `POST /api/auth/token` (same password check and rate limits as
  `/login`) returns a bearer token signed with salt `rack-app-token` (cookies use
  `rack-session`, so neither works as the other), same epoch + fingerprint claims, lifetime
  `RACK_SESSION_DAYS`. `require_session`: a present `Authorization` header is the only credential
  (no cookie fallback) and needs no CSRF header. Stateless: logging out on the phone deletes the
  token from the Keychain (user's choice, like the cookie logout); logout-all and password
  changes revoke it. Tests: `tests/test_app_token.py`.
- Worker image downloads: https marketplace CDNs only (`embeddings/images.py`
  `IMAGE_HOST_SUFFIXES`), public IPs, connection pinned to the checked IP (Host + SNI), no
  redirects. Security headers + body-size limits in `api/main.py`.
- Tests: newer FastAPI caches dependency resolution for module-level routers shared across
  test apps, so overrides can be skipped intermittently; the `client` fixture therefore also
  sets the test settings as env vars and points the default engine at the test DB.
- Dev servers for the preview pane: `.claude/launch.json` in the session folder (`rack` =
  docker compose up --build on :8000; `frontend-dev` = Vite on :5173).
Phase 5 done (FX, price history, landed cost, PWA, Web Push, optional Claude re-rank,
mobile pass, Cloudflare Tunnel profile, deploy README). All planned phases complete.
Next: security phase using `docs/security-audit-prompt.md` (user's prompt), when the user asks.
Phase 5 notes:
- FX: `pricing/fx.py` live ECB rates (frankfurter.dev, daily worker job, `app_state['fx']`), static
  fallbacks. Price history: `price_observations`, `pricing/history.py`; a ≥5% cut since first seen
  lifts `deal` and shows "Price cut (was £X)". Landed cost: `pricing/landed.py` (estimate only).
- PWA: `frontend/public/{manifest.webmanifest,sw.js,icon-*.png}`; the SW never caches `/api/*`.
  Web Push: `notify/webpush.py` (pywebpush, VAPID keys in .env via `rack vapid-keys`), expired
  subscriptions (404/410) removed. Needs HTTPS (tunnel) on phones; iOS needs home-screen install.
- LLM re-rank (`ranking/llm.py`, `worker/llm_job.py`): off by default; Claude Opus 5.5 via the
  Anthropic SDK (beta endpoint for `fallbacks: "default"` refusal fallback), effort low, JSON schema
  output, photos as URL images with a text-only retry on 400. Verdicts live in listing_scores.llm_*
  and are re-applied on every rescore (`components.base` keeps the un-adjusted score).
- Compose: API binds 127.0.0.1 by default (`RACK_BIND`); `cloudflared` under profile `tunnel`.
Phase 4 done (hunts, ntfy/Telegram alerts with dedupe, price drops for saved items).
Phase 3 done (Vinted + Grailed live, Vestiaire blocked stub, health panel, dedupe).
73 backend tests (+1 slow) + 10 Vitest pass. Phase 2 notes: 57 backend (+1 slow real-CLIP) + 10 Vitest tests pass; compose stack verified
locally (CLIP weights download to `/data/hf` on first worker run, ~2 min).
eBay fixture is hand-built from the documented schema; its image URLs resolve to eBay's grey placeholder,
so visual matches on fixture data are meaningless. Replace with a live recording once keys exist.
Local `.env` is dev-only (RACK_COOKIE_SECURE=false; dev password in its first-line comment).
Phase 4 notes:
- Hunts (`worker/hunts.py`, `ranking/hunt_match.py`): every query word must appear in brand+title+
  description; unknown size/category/score never excludes, except with `hunts.strict_size`
  ("Size must match": no size or another size is skipped). Sizes: `parsing.size_matches`
  compares tokens, W32 = 32, and men's shoes across systems (EU = UK + 34, US = UK + 1; UK/US vs
  EU within half a size, same system exact; bare 3-15 = UK, 35-50 = EU). First run (and after editing the search)
  is a silent baseline. Global hard filters (hidden, banned words, fit, excluded designers) apply.
  All sources. Min interval 5 min; worker checks due hunts every minute.
  Stored matches follow the hunt's current settings (`worker/hunts.prune_matches`, iOS step 6
  fix): re-checked with the listing's current data on every run and on every edit
  (`PUT /api/hunts/{id}`), so turning on "Size must match", a lower max price etc. drop earlier
  matches at once. Before this, matches were add-only and old wrong-size ones stayed listed.
- All worker jobs share one adapter per source (`worker/adapters.py`) so rate limits hold across jobs.
- Alerts (`notify/`): `notify_once` claims a unique key in `notifications` before sending (no
  duplicates); if every channel fails the claim is released for retry. Keys: `hunt:<id>:<source>:
  <source_id>`, `drop:<listing_id>:<price>`. httpx INFO logging is silenced (Telegram token in URL).
- Price drops (`worker/price_drops.py`): every 30 min, saved items not seen/checked for
  RACK_PRICE_CHECK_HOURS are re-checked (Vinted item page, Grailed index object, eBay getItem);
  alert when price falls ≥ both RACK_PRICE_DROP_MIN_PCT and _GBP below the last alerted/saved price.
