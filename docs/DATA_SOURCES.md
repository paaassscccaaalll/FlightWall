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
| Airports | OurAirports CSV | n/a | offline | public domain | bundled `assets/airports.csv` |
| Airlines | OpenFlights airlines.dat | n/a | offline | ODbL 1.0 (contents DbCL) | bundled `assets/airlines.csv` |

All HTTP requests share one session setup (`flightwall/data/http.py`) with an overall
20 s deadline per request (slow-trickle responses are aborted) and a 4 MB body cap.

**Attribution:** the web UI (About or Health page) should show:
"Aircraft data: adsb.fi (https://adsb.fi), adsb.lol (ODbL); routes: adsbdb.com;
weather: Open-Meteo.com (CC BY 4.0); airports: OurAirports; airlines: OpenFlights (ODbL)".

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
  write). Entries stamped in the future (the wall clock stepped back) count as expired.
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
- Airline logos: no source found with a licence that allows bundling. The renderer uses coloured
  code badges.

## "Cheapest seat on this route": skipped
I found no free, keyless and legitimate source:
- **Amadeus Self-Service** (previously the usual free tier) was shut down on 2026-07-17. Only
  enterprise contracts remain.
- **Kiwi Tequila** and **Skyscanner** are partner-only (applications, commercial agreements).
  **Kayak** price insights are for partners only.
- **Google Flights** has no API, and scraping it (or airline sites) breaks their terms, so this is excluded.
- **Travelpayouts / Aviasales Data API**: free, but needs an **account** (affiliate programme)
  and a token. It returns *cached* cheapest prices from users' searches (2–7 days old) for
  origin→destination pairs, which is the closest legitimate option. **Needs the user's decision**,
  because it means signing up and accepting affiliate terms.
- SerpApi and similar resellers are paid, with tiny free quotas behind an account, and they scrape
  Google.

Decision: the feature is not implemented. If the user signs up for Travelpayouts, a
`data/prices.py` could query `prices_for_dates` per IATA pair and cache it for a day.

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
- Everything is public ADS-B and flight data. Aircraft owners are airlines, companies or "Private".
