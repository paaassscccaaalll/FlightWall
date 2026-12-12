# Data sources: verification, limits and terms

Verified live on **2026-12-12** (requests sent with the generic User-Agent
`FlightWall/0.1 (+https://github.com/paaassscccaaalll/FlightWall)`, defined once in `flightwall/data/http.py`). Re-check before relying on
any number here: these services change their terms often.

| Purpose | Source | Key? | Limits | Terms / licence | Used as |
|---|---|---|---|---|---|
| Positions | **adsb.fi** open data | no | 1 request/s (public endpoints) | personal, non-commercial; **must cite adsb.fi with a link** | primary (`adsbfi`) |
| Positions | **adsb.lol** | optional | **500 requests/day per IP** without key | ODbL 1.0 | 2nd (`adsblol`), paced |
| Positions | airplanes.live | **paid key required** | from $25/month | non-commercial on the cheap plans | only if a key is configured |
| Positions | OpenSky Network | optional OAuth2 client (free account) | anon. 400, user 4,000 credits/day | non-commercial / research | with credentials: regular; without: anonymous last resort |
| Route, aircraft | adsbdb.com | no | 512 req/min per IP (server code) | route data © D. Taylor & J. Mason, no redistribution | enrichment, cached |
| Weather | Open-Meteo | no | <10,000/day, 5,000/h, 600/min | non-commercial, **CC BY 4.0 attribution** | idle + destination weather |
| Fares | Travelpayouts / Aviasales Data API | token (free partner account) | 600 req/min; cache 24 h recommended | partner terms; cached user searches (≤48 h old) | "cheapest seat" fare, QR fallback |
| Airports | OurAirports CSV | n/a | offline | public domain | bundled `assets/airports.csv` |
| Airlines | OpenFlights airlines.dat | n/a | offline | ODbL 1.0 (contents DbCL) | bundled `assets/airlines.csv` |

All HTTP requests share one session setup (`flightwall/data/http.py`) with an overall
20 s deadline per request (slow-trickle responses are aborted) and a 4 MB body cap.

**Attribution:** the web UI (About or Health page) should show:
"Aircraft data: adsb.fi (https://adsb.fi), adsb.lol (ODbL); routes: adsbdb.com;
weather: Open-Meteo.com (CC BY 4.0); fares: Aviasales; airports: OurAirports; airlines: OpenFlights (ODbL)".

---

## Live positions

All readsb-based services return the same JSON
(`{"ac": [{hex, flight, r, t, alt_baro, gs, track, squawk, category, lat, lon, seen_pos, dbFlags, ...}]}`),
so they share one parser (`flightwall/data/providers.py: parse_readsb`). Distances in the URL are
**nautical miles**, at most 250. Notes on the fields:
- `alt_baro` is an int in feet, or the string `"ground"`.
- `flight` is padded with spaces and is sometimes missing.
- `hex` beginning with `~` is a non-ICAO (TIS-B) address.
- `dbFlags` bit 0 (value 1) marks military aircraft.
- Category `C1`/`C2` are surface vehicles; the fixtures contain a ground vehicle with `"t":"GND"`.

### adsb.fi: https://opendata.adsb.fi/api/
- Endpoint: `GET /api/v3/lat/{lat}/lon/{lon}/dist/{nm}` returns `{"ac": [...]}`. The old `/api/v2/lat/...`
  still works but returns `{"aircraft": [...]}` and is deprecated.
- Limits: public endpoints allow 1 request per second. 400/401/403/404/429 responses count towards the limit,
  and excessive invalid requests get the IP blocked for a while.
- Terms: "personal, non-commercial use only … You must cite adsb.fi and include a link to our home page."
  Source: https://github.com/adsbfi/opendata
- FlightWall polls every `poll_seconds` (12 s by default), far below the limit.

### adsb.lol: https://api.adsb.lol (docs: https://api.adsb.lol/docs, https://www.adsb.lol/docs/open-data/api/)
- Endpoint: `GET /v2/point/{lat}/{lon}/{nm}`. `/v2/lat/{lat}/lon/{lon}/dist/{nm}` is now a *deprecated alias*.
- **Limits (new in 2026):** without a key, **500 requests per day per IP**. Free keys exist: anonymous
  (30 days, 500/day), "adhoc" (request form, 1,000/day) and "feeder" (if you feed the network with an
  ADS-B receiver, 7,200/day). There are also burst windows (30 s, 1 min, 1 h) and a fixed 24 h bucket.
  Going over the quota returns 429 with `Retry-After`. No rate-limit headers appear on successful responses.
- Licence: ODbL 1.0 for the API and its data. Source: https://www.adsb.lol/docs/privacy-license
- Consequence: polling every 12 s (7,200/day) is impossible without a feeder key. The provider chain
  **paces** adsb.lol to about 1 request per 192 s (500/day minus a 10 % reserve) and fills the gaps
  with adsb.fi. If adsb.lol is the only provider that works, the tracker dead-reckons positions between
  polls (up to the data horizon of max(300 s, slowest pacing + 60 s)), so the display keeps moving.
- Quota safety across restarts: the call timestamps of every budgeted provider (adsb.lol, OpenSky)
  are kept in `cache_dir()/provider_quota.json`. The file is written atomically, at most every
  10 minutes and at stop. After any (re)start a budgeted provider is not called before one full
  pacing interval has passed, so even a crash-looping renderer cannot exceed 500/day. Pacing and
  backoff use the monotonic clock; only the persisted quota timestamps use wall time. Entries more
  than a day "in the future" (the clock stepped back) are dropped.

### airplanes.live: why the 403
- `GET https://api.airplanes.live/v2/point/47.45/8.56/15` returns **403 with `{"message":"Missing or
  invalid API key"}`** whatever the User-Agent. The response headers expose `X-API-Key`,
  `X-Credit-Limit` and `X-Credit-Remaining`. The User-Agent is not the cause: the API now requires a
  key and has moved to **paid plans** (https://airplanes.live/api-plans/: Explorer $25/month for
  250k requests, non-commercial; commercial use starts at $125/month). I found no free tier.
- Terms (https://airplanes.live/terms-of-use/, updated 2025-08-10): personal, non-commercial use only.
- FlightWall keeps the provider (same parser, `X-API-Key` header) but marks it **disabled** ("needs a
  (paid) API key") and never sends a request without a key.

### OpenSky Network: https://openskynetwork.github.io/opensky-api/rest.html
- `GET https://opensky-network.org/api/states/all?lamin&lomin&lamax&lomax&extended=1` returns
  `{"time", "states": [[icao24, callsign, country, time_position, last_contact, lon, lat, baro_alt_m,
  on_ground, velocity_ms, true_track, vertical_rate_ms, sensors, geo_alt_m, squawk, spi, position_source,
  category]]}`. Units are SI; FlightWall converts them to ft, kt and fpm. `category` is an integer
  (8 means rotorcraft) and is mapped to A1–C5.
- Auth: OAuth2 client credentials. `POST https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token`
  with `grant_type=client_credentials&client_id&client_secret`. The token lasts 30 minutes; FlightWall
  refreshes it 60 s early and once more after a 401.
- Credits: a bounding box of 25 square degrees or less costs 1 credit. Anonymous users get 400 per day,
  standard users 4,000, active feeders 8,000. Remaining credit shows in `X-Rate-Limit-Remaining`, and a
  429 carries `X-Rate-Limit-Retry-After-Seconds`.
- Anonymous access (no account), re-verified on 2026-12-12: 400 credits/day in the `/states` bucket
  (`X-Rate-Limit-Remaining: 397` after our test calls), 10 s time resolution. Our query box (radius
  plus 10 km, at most 60 km) is about 2 square degrees, so each call costs **1 credit**.
- **User decision (2026-12): anonymous OpenSky is allowed as a last-resort fallback.** Without client
  credentials the provider is marked `last_resort`. It is tried only when every keyless
  readsb-style provider (adsb.fi, adsb.lol) is *failing* (an error this cycle, in error backoff, or
  quota exhausted). It is not tried when one is merely waiting for its pacing slot. It is paced to
  1 call per 240 s (400/day minus a 10 % reserve) and hard-capped at 95 % of 400 per rolling 24 h,
  with persisted quota state as for adsb.lol.
- With a client id and secret (free OpenSky account, not created by us) OpenSky becomes a regular
  provider with 4,000 credits/day.

## Enrichment: adsbdb.com (https://github.com/mrjackwills/adsbdb)
- `GET https://api.adsbdb.com/v0/callsign/{CALLSIGN}` returns
  `{"response": {"flightroute": {callsign, callsign_iata, airline{name, icao, iata, callsign, …}, origin{…}, destination{…}}}}`.
  `airline` can be null. An unknown callsign returns **404 `{"response":"unknown callsign"}`**. A
  malformed callsign (fewer than 4 or more than 8 characters) returns **400 `{"response":"invalid
  callsign: …"}`**. FlightWall only queues callsigns matching `^[A-Z0-9]{4,8}$` and only real 24-bit
  hexes, and caches any 4xx except 429 as "unknown". 429, 5xx and network errors are retried
  later: the item moves to the back of the queue, so it never blocks the others, and the worker
  backs off for 30 s, doubling up to 10 min.
- `GET https://api.adsbdb.com/v0/aircraft/{HEX}` returns
  `{"response": {"aircraft": {type, icao_type, manufacturer, mode_s, registration, registered_owner, …}}}`.
  An unknown hex returns **404 `{"response":"unknown aircraft"}`**.
- Rate limit, read from the source (`src/db/redis/ratelimit.rs`): 512 requests/minute per IP; above
  1,024 the IP is blocked for 5 minutes. FlightWall sends at most 2 requests per second, from a single
  worker, and only for aircraft in range. It caches routes for 24 h (unknown routes 6 h) and aircraft
  for 30 days (unknown aircraft 7 days). The cache files in `cache_dir()` are written at most
  **once an hour** and at stop, and only when new entries were added (expiry alone never causes a
  write). Entries stamped in the future (the clock is behind, e.g. at boot before NTP) are kept,
  with their timestamp clamped to now and the same TTL from there.
- Licence note in the README: route data is the work of David Taylor and Jim Mason "and may not be
  copied, published, or incorporated into other databases" without permission. FlightWall only
  displays single lookups and keeps a local cache; the cache is never committed or redistributed.
  The test fixtures contain about 20 recorded responses for development.
- Routes go stale when airlines reuse callsigns. FlightWall drops origin and destination if the
  aircraft is far off the great circle between them (`tracker._plausible`) and keeps only the airline.

## Weather: Open-Meteo (https://open-meteo.com/en/terms)
- `GET https://api.open-meteo.com/v1/forecast?latitude&longitude&current=temperature_2m,weather_code,is_day&timezone=auto`
  returns `utc_offset_seconds` and `timezone` (for the destination's local time) and `current{temperature_2m, weather_code, is_day}`.
- Free tier: no key, non-commercial use, fewer than 10,000 calls/day, 5,000/hour and 600/minute
  (headers `X-RateLimit-Limit: 600`, `X-RateLimit-Window: 60`). Data is CC BY 4.0, so attribution is
  required.
- FlightWall caches each ~1 km grid cell for 15 minutes and waits 2 minutes before retrying a failed
  cell. It serves stale values for up to 2 h, and `get_weather` never blocks the render loop.

## Static tables (rebuild with `python tools/build_airports.py`)
- **OurAirports** `airports.csv` (https://ourairports.com/data/): "All data is released to the Public
  Domain". The bundled `assets/airports.csv` keeps rows with an IATA code, plus all large and medium
  airports, minus closed ones. That is about 9,000 rows and 570 KB, with columns
  `icao, iata, name, city, country, lat, lon`.
- **OpenFlights** `airlines.dat` (https://openflights.org/data.php): ODbL 1.0, contents under DbCL.
  You must acknowledge the source and share derived databases under the same licence. The bundled
  `assets/airlines.csv` (about 1,000 active airlines with an ICAO code, 40 KB) is therefore ODbL and
  carries a source line. It names airlines when adsbdb has no route (for example `EZY12AB` →
  easyJet). The data is partly dated; adsbdb's airline object takes precedence.
- Airline logos are not bundled; they are downloaded at runtime, see "Airline logos" below.

## "Cheapest seat on this route": Travelpayouts / Aviasales Data API, plus a QR fallback
Decision (user, 2026-12): build it on the Travelpayouts Data API, with a QR-code fallback.
Code: `flightwall/data/fares.py` (`FareFinder`, `Fare`, `search_url`).
API docs: https://support.travelpayouts.com/hc/en-us/articles/203956163-Aviasales-Data-API.
Access requirements: https://support.travelpayouts.com/hc/en-us/articles/203956083.
Rate limits: https://support.travelpayouts.com/hc/en-us/articles/4402565416594-API-rate-limits.
All facts checked on 2026-12-12.

- **Endpoint:** `GET https://api.travelpayouts.com/aviasales/v3/prices_for_dates?origin=ZRH&destination=LHR&currency=chf&sorting=price&limit=10&one_way=true`
  with the header `X-Access-Token`. The response looks like
  `{"success": true, "currency": "chf", "data": [{origin_airport, destination_airport, price, airline (IATA), flight_number, departure_at, transfers, duration, link, ...}]}`.
  - Without a token the API returns 401.
  - An unknown code returns 400 `{"error":"bad request: unknown location code ...","success":false}`.
- **What the price means:** the docs say this endpoint "returns the cheapest tickets for specific
  dates found by Aviasales users in the last 48 hours". The cache itself keeps data up to 7 days.
  - It is **not a live quote**. The panel should say something like "from CHF 73" or "seen recently".
  - Coverage depends on what people searched. Many routes return nothing, which we treat as "no fare".
  - The "market" (which agencies' prices appear) defaults from the origin.
- **Airport vs city codes:** both are accepted. Live comparison on 2026-12-12:
  - `ZRH→LHR` gave CHF 73 (BA, LHR only); `ZRH→LON` gave CHF 35 (easyJet to **Stansted**).
  - `ZRH→NYC` returned the same rows as `ZRH→JFK`.
  - We query **airport codes**, so the fare matches the route shown on the panel. City codes would
    be cheaper but often for a different airport.
- **Limits:** 600 requests/min per token (`X-Rate-Limit: 600`). Travelpayouts recommends caching
  Data API results for 24 h. FlightWall:
  - sends at most 1 request per 3 s, and only for routes of flights currently in range (prefetched
    by the tracker), deduplicated, with a queue of at most 50 routes;
  - caches each route + currency for **24 h**. "No fare" results (empty data, 400 unknown code,
    404) are cached for 24 h too;
  - persists the cache to `cache_dir()/fares.json` at most once an hour and at stop (2,000 entries max);
  - on network errors, 429 or 5xx, moves the route to the back of the queue and backs off (30 s,
    doubling up to 10 min);
  - on 401 or 403 (bad token) backs off for 1 h and caches nothing;
  - treats a `200` with `{"success": false, "error": …}` as an error, not as "no fare": an auth
    error if the text mentions the token, otherwise transient. It is not cached and is recorded
    in `last_error`, with the token scrubbed from the text;
  - treats a malformed answer as "no fare" for 6 h and records it, so there is never a hot retry
    loop. Fields are accepted only as strings, finite numbers or valid codes;
  - skips offers whose departure is already in the past (10 rows are requested for that reason),
    and `fare_for()` hides a cached offer once it departs (`Fare.departed()`, `Fare.departure_ts`);
  - uses cache keys with a version prefix (`v2:`) and rebuilds `Fare` defensively from known
    fields, so stale or foreign entries count as "no fare";
  - stops and drops its queue immediately when `widgets.fare_finder` is switched off;
  - never follows redirects: a 3xx is transient. `http.fetch` in general disables redirects
    whenever an `Authorization`, `X-Access-Token` or `X-Api-Key` header is sent, because requests
    only strips `Authorization` on cross-host redirects.
- **Token:** the token lives in `config.data.api_keys["travelpayouts"]`, coming from the gitignored
  `secrets.json` on the device (`/var/lib/flightwall/config/secrets.json`). It is sent only as a header (never in a URL), never logged, and never
  written to the cache. Without a token, or with `widgets.fare_finder` off, nothing is requested
  and `fare_for()` returns None.
- **Terms and attribution:** the Data API is free for registered Travelpayouts partners ("Access is
  allowed without restrictions, but you must have a token"). The Data API docs set no explicit
  attribution requirement. The Search API terms forbid automated collection from *live search
  results*, which we do not use. Showing "prices: Aviasales" in the web UI credits line is
  recommended anyway. We do not use the affiliate `link` field: no affiliate markers.
- **QR fallback:** `search_url("ZRH", "LHR")` returns
  `https://www.google.com/travel/flights?q=ZRH+to+LHR`.
  - It is a plain public Google Flights search link with no affiliate marker or tracking. Google
    Flights has no API, but opening a link on the user's own phone is normal use.
  - At 50 characters it fits a version-3 QR code (29×29 modules) at error correction L, or
    version 4 (33×33) at M.
  - Verified: the link answers 302 to Google's consent page, with the query preserved in
    `continue=`. I did not automate past the consent page; please scan it once on a phone.
  - The renderer can always show the QR, even without a token or a cached fare.
- **Demo data:** `FixtureTracker` serves the recorded fare `tests/fixtures/travelpayouts_prices_zrh_lhr.json`
  (link fields stripped). With `demo_extras` on, every other route gets a **synthetic** fare
  derived from its distance, so the screen can be developed offline.

## Airline logos: pics.avs.io (Aviasales image CDN), fetched on the device only
Code: `flightwall/data/logos.py` (`LogoCache`, `process_logo`). Checked on 2026-12-12 with 6 test requests.

- **Source:** `https://pics.avs.io/al_square/64/64/{IATA}.png`. It is public (no token, no key) and
  served via CloudFront with `Cache-Control: public, s-maxage=31536000`.
  - Responses are `image/png` RGBA at any size requested in the path; `@2x` doubles it.
  - The `al_square/` variant is an opaque light (#F2F3F7) square with the airline's tail or icon
    mark. It is the right shape for 16×16.
  - The plain variant (`/64/64/LX.png`) is a transparent wide wordmark, unreadable at 16 px.
  - Unknown-looking codes (`ZZ`, `0Q`) also returned real logos, so I could not observe the
    "unknown" answer. 4xx and non-image answers are treated as "no logo". No placeholder-image
    detection is implemented, because no IATA code could be confirmed as unassigned to test against.
- **Terms:** Travelpayouts offers airline logos to partners (help article "Airline logos by
  Aviasales", https://support.travelpayouts.com/hc/en-us/articles/203956073). The documented URL is
  `img.wway.io/pics/root/{IATA}@png?exar=1&rs=fit:W:H`; `pics.avs.io` is the CDN Aviasales uses.
  The logos themselves are airline trademarks. The user decided this private DIY use is fine.
  **No logo file is ever committed or bundled**: images are downloaded on the device and kept
  only in `cache_dir()/logos/`, and tests use synthetic images. An alternative for square or
  vector logos is Airhex (https://airhex.com), which is paid and needs a key.
- **Caching:**
  - one raw PNG per airline (`LX.png`), written once and atomically;
  - "no logo" results are written as `LX.none` and retried after 30 days;
  - at most 600 files. When the cache is full, expired `.none` markers are deleted first, then the
    oldest markers to make room for a logo (the negative stays known in RAM). Anything that still
    cannot be written (cache full, disk error) is kept in RAM, so it is never downloaded again while
    the process runs. The warning is logged at most once per hour;
  - on start, leftover `.*.tmp` files (power loss during a write), non-canonical names such as
    `lx.png` and files over 256 kB are deleted. Corrupt files are deleted and fetched again once.
- **Untrusted images:** files are opened as PNG only. Before any pixel data is decoded, the image
  must be at most 512×512 pixels with no side over 1024, and must not be animated. Rejected images,
  and bodies over 256 kB, count as "no logo" (negative, retried after 30 days), including files
  already in the cache. Pillow's global `MAX_IMAGE_PIXELS` is left unchanged.
- **Threads:** `logo_for()` only reads a RAM cache of processed images. On a miss it queues a job
  for the worker: decode and process from disk, or download. The logo appears a frame or two later.
  A freshly downloaded logo is served at 16 px straight away.
- **Rate:** at most 1 request per 4 s from one background worker, queue of at most 50. Requests
  are made only for airlines of flights in range and for the airline of a displayed fare. Network
  errors, 429 and 5xx cause a backoff (30 s, doubling up to 10 min).
- **Processing for the LED panel (`process_logo`):**
  1. Flood-fill the light background from the border to transparent, so white details inside the
     logo survive. A coloured full-bleed tile is kept as a badge.
  2. Crop to content and pad to a square.
  3. Downscale with LANCZOS and threshold alpha at 50 %, so edges are hard.
  4. Boost saturation by a factor of 1.25.
  5. Cap the brightness: no channel above 80 %. If at least 35 % of the logo is near-white, those
     pixels are capped at 55 %, so a white wordmark stays visible but dimmed (power budget).
- **Emulator / `--fake-data`:** `FixtureTracker` draws procedural placeholder "tail fins"
  (`placeholder_logo`), which are clearly not real logos and need no network.

## Fixtures (`tests/fixtures/`, recorded with `python tools/record_fixtures.py`)
- `positions/adsbfi_zrh_{0..3}.json` and `adsblol_zrh_{0..3}.json` are four snapshots 15 s apart
  around Zurich airport, 15 NM. They include a Rega helicopter (EC45, A7), a ground vehicle, aircraft
  on the ground, and aircraft without callsigns.
- `positions/opensky_zrh_0.json` is one anonymous OpenSky sample.
- `positions/demo_extras.json` is **synthetic** (A380, military PC-24, squawk 7700), so the alert
  screens can be developed.
- `adsbdb_routes.json` and `adsbdb_aircraft.json` hold `{key: {status, body}}` for every callsign and
  hex above, including 404s. The single samples are `adsbdb_callsign_SWR318.json`,
  `adsbdb_callsign_unknown.json`, `adsbdb_aircraft_4B1814.json` and `adsbdb_aircraft_unknown.json`.
- `openmeteo_zrh.json` and `openmeteo_jfk.json` are weather samples.
- `travelpayouts_prices_zrh_lhr.json` is a Travelpayouts `prices_for_dates` answer with the link fields
  stripped.
- Everything is public ADS-B and flight data. Aircraft owners are airlines, companies or "Private".
