# Movement Map Hosting

Movement draws a recorded route on a self-hosted Protomaps basemap. The phone
and the PWA talk only to the owner's core and Caddy; no tile, font, sprite, or
attribution request leaves the box. This document covers the regional extract,
the on-disk layout, the Caddy rules, attribution, and the privacy rule.

- Tiles: a [Protomaps](https://protomaps.com) PMTiles regional extract, zoom 0-15
  by default, served straight from Caddy with range requests.
- Terrain: a [Mapterhorn](https://mapterhorn.com) DEM PMTiles extract
  (terrarium encoding, zoom 0-12), served by the same Caddy handler; see
  "Terrain DEM extract" in section 3.
- Style: `deploy/map/style.json` copied to `/opt/potaeto/maps/style.json`.
- Fonts/sprites: the four Protomaps fontstacks and one sprite set, self-hosted
  under `/opt/potaeto/maps/` (about 12 MB, not committed).
- Client: `src/components/movement/MovementMap.tsx` loads MapLibre GL JS
  client-only and reads `NEXT_PUBLIC_MOVEMENT_MAP_STYLE` (default
  `/map/style.json`). If the style or WebGL2 is unavailable it shows the route
  on a plain grid with an explicit "Basemap unavailable" note.

## Privacy rule: the bbox never enters the repo

The bounding box is the owner's home area. It is untracked configuration:

- It lives in a git-ignored `.env.map` at the repository root (or in the
  environment of the one-off extract command). Never in `.env.example` values,
  `NEXT_PUBLIC_*`, documentation examples, tests, or commit messages.
- `scripts/check-pii.sh` detects secrets, private IPs, emails, and home paths,
  but it does **not** detect coordinates. Add the home area to the private
  `.pii-denylist` if you want the scanner to guard it as well.
- `scripts/movement-map-extract.sh` and
  `scripts/movement-map-terrain-extract.sh` refuse to run when the bbox is unset
  or malformed, and refuse to write the output inside the repository or inside
  the core's writable data directory. The vector helper redacts the bbox from
  its `--dry-run` output; the terrain helper instead passes `--dry-run`
  through to `pmtiles`, so only what `pmtiles` itself prints on the operator's
  machine appears, and nothing is committed.

The style and the map component never see the bbox: the map simply fits the
recorded track, and out-of-region tiles fail as a missing basemap rather than a
remote request.

## 1. Install the `pmtiles` CLI

Follow <https://docs.protomaps.com/pmtiles/cli>. The extract helper needs
`pmtiles` on `PATH` and uses `extract`, `verify`, and `show`.

Create the asset directories, owned by the service user that runs Caddy (see
`deploy/README.md`):

```bash
sudo install -d -m 0750 /opt/potaeto/maps
sudo install -d -m 0750 /opt/potaeto/maps/glyphs
sudo install -d -m 0750 /opt/potaeto/maps/sprites
```

Tiles live outside the git tree and outside `/opt/potaeto/data`, so Caddy can
read them while the core's writable directory stays limited to the database,
models, raw tracks, and audio cache.

## 2. Configure the private bbox

Create `.env.map` in the repository root (it is git-ignored; verify with
`git check-ignore -v .env.map`):

```dotenv
MOVEMENT_MAP_BBOX=west,south,east,north
# Optional:
# MOVEMENT_MAP_OUT=/opt/potaeto/maps/region-<build>.pmtiles
# MOVEMENT_MAP_MAXZOOM=15
```

Replace the four placeholders with decimal degrees in `west,south,east,north`
order. A useful box is the union of your tracks plus a 25-50 km margin. Leave
the file at mode `0600`.

## 3. Extract the regional tiles

```bash
scripts/movement-map-extract.sh --dry-run   # prints the command, redacts the bbox
scripts/movement-map-extract.sh
```

The helper reads `.env.map`, extracts from the pinned Protomaps daily build
(`MOVEMENT_MAP_BUILD`, default set in the script) with
`--maxzoom="${MOVEMENT_MAP_MAXZOOM:-15}" --download-threads=8`, then runs
`pmtiles verify` and `pmtiles show`. It writes to
`/opt/potaeto/maps/region-<build>.pmtiles` by default, through a `.partial` file
and a rename, so Caddy never serves a half-written archive. The archive is mode
0640: make sure the account that runs Caddy can read it (same group, or adjust
the mode to 0644 if your layout needs world-readable files). Expect roughly
13 MB for a 0.9° x 0.85° region at z14 and about 27 MB at z15.

Bump `MOVEMENT_MAP_BUILD` deliberately: Protomaps keeps about a week of daily
builds plus the latest build of each patch version, so an old date eventually
returns 404. Update the tile filename and the style's `<build>` placeholder in
the same change.

> **Warning: audit `vector_layers` before any vector re-extract.** Before
> re-extracting onto a newer Protomaps build, compare the build's
> `vector_layers` (for example via `pmtiles show`) against every
> `source-layer` the style references. This includes the removal of
> `physical_line` in Protomaps v4: the style's `waterways` layer still
> references that source-layer, so confirm whether it survives in the new
> build and update the style in the same change rather than discovering
> missing waterways after the extract is live.

### Tracks outside the extract

One regional extract is not enough outside its bounds. Either grow the bbox to
the union of your tracks plus a margin and re-extract, or add a second world
source at zoom 0-6:

```bash
pmtiles extract "https://build.protomaps.com/<build>.pmtiles" \
  /opt/potaeto/maps/world-z0-6.pmtiles \
  --maxzoom=6 --download-threads=8
```

Then add a `world` source to the installed style (the same
`pmtiles:///map/world-z0-6.pmtiles` URL plus its own background/earth layers at
low zoom), or merge disjoint zoom bands:

```bash
pmtiles merge world-z0-6.pmtiles region-<build>.pmtiles combined.pmtiles
```

`pmtiles merge` only works for archives with disjoint zoom bands, so a world
extract and a regional z7-15 extract merge, but two overlapping regional
extracts do not.

### Terrain DEM extract

The style's `dem` source is a terrarium raster-dem source whose tiles URL is
`pmtiles:///map/terrain.pmtiles/{z}/{x}/{y}`. Produce that archive with:

```bash
scripts/movement-map-terrain-extract.sh --dry-run   # prints the estimated extract size, downloads no tiles
scripts/movement-map-terrain-extract.sh
```

The helper reads the **same** `MOVEMENT_MAP_BBOX` from the same git-ignored
`.env.map` (or the environment, or `--bbox`); there is no second bbox source.
It extracts from `https://download.mapterhorn.com/planet.pmtiles` with
`--maxzoom=12` by default (the `dem` source is capped at z12), then runs
`pmtiles verify` and `pmtiles show`. It writes to
`/opt/potaeto/maps/terrain.pmtiles` by default
(`MOVEMENT_MAP_TERRAIN_OUT` in `.env.map`/the environment, or `--out`,
overrides it), through a `.partial` file and a rename at mode 0640, exactly
like the vector extract. `--dry-run` passes through to `pmtiles extract
--dry-run`: it prints the estimated archive size for the bbox without
downloading tiles and writes no output file. Run it first to size the
extract before committing to the download.

The existing Caddy `handle /map/*.pmtiles` handler (section 5) serves
`terrain.pmtiles` unchanged: **no Caddy change is needed**. Verify it with
the same range request as the vector tiles in section 5, substituting
`terrain.pmtiles`.

Size guidance (estimate only): with the z12 cap, a metro-scale region —
roughly the 0.9° x 0.85° box discussed above — should come to roughly
single-digit MB. Terrain relief and compression vary by region, so treat
that as an estimate and rely on the `--dry-run` size for a given bbox.

Attribution: the `dem` source carries
`Terrain: Mapterhorn / Copernicus DEM GLO-30 (DLR, Airbus via EU/ESA) © OpenStreetMap`.
Do not remove it (see section 6).

## 4. Install the style, fontstacks, and sprites

```bash
# Style: substitute the pinned build date.
sed 's/<build>/20261123/' deploy/map/style.json > /tmp/style.json
sudo install -m 0640 /tmp/style.json /opt/potaeto/maps/style.json
```

The four Protomaps fontstacks are `Noto Sans Regular`, `Noto Sans Medium`,
`Noto Sans Italic`, and `Noto Sans Bold`; the sprite set is the v4 `light`
flavor. Both come from the `protomaps/basemaps-assets` repository (about 12 MB
for the fonts and sprites together, not committed):

```bash
git clone --depth=1 https://github.com/protomaps/basemaps-assets /tmp/basemaps-assets

for font in "Noto Sans Regular" "Noto Sans Medium" "Noto Sans Italic" "Noto Sans Bold"; do
  sudo cp -r "/tmp/basemaps-assets/fonts/$font" /opt/potaeto/maps/glyphs/
done

# Copy the four sprite files for one flavor (light.json/png and their 2x pair).
sudo cp /tmp/basemaps-assets/sprites/v4/light* /opt/potaeto/maps/sprites/
sudo chown -R <service-user>:<service-user> /opt/potaeto/maps
```

Replace `<service-user>` with the account that runs Caddy (see
`deploy/README.md`).

The style's glyphs URL is `/map/glyphs/{fontstack}/{range}.pbf` and the sprite
assets live at `/map/sprites/`. `deploy/map/style.json` does not declare a
`sprite`: MapLibre 6 requires an absolute sprite URL, and the Movement route
uses only line and circle layers, so no sprite is fetched. If you later add a
symbol layer, declare the sprite with an absolute same-origin URL at install
time (for example the public placeholder `https://potaeto.example.com/map/sprites/light`).

No URL in the style points off-origin. Do not replace the local glyphs or
sprites with a CDN: that would leak every map view to a third party.

## 5. Serve it from Caddy

`deploy/Caddyfile` has two handlers before the SPA catch-all:

```caddy
handle /map/*.pmtiles {
    uri strip_prefix /map
    root * /opt/potaeto/maps
    header Content-Type application/vnd.pmtiles
    header Cache-Control "public, max-age=31536000, immutable"
    file_server
}

handle /map/* {
    uri strip_prefix /map
    root * /opt/potaeto/maps
    header Cache-Control "public, max-age=3600"
    file_server
}
```

Why each part matters:

- `uri strip_prefix /map` maps `/map/<file>` to `/opt/potaeto/maps/<file>`.
- Both handlers come before the catch-all so a missing tile is a real 404, not
  the PWA shell. There is no `try_files` in either block, on purpose.
- The `.pmtiles` handler sets `Content-Type: application/vnd.pmtiles`,
  immutable caching (the filename carries the build date), and leaves the file
  uncompressed: PMTiles is already compressed and range requests must return
  the exact bytes.
- No `encode` directive is enabled for the site, so the map paths are never
  gzip/brotli encoded. No `log` directive is enabled, so range requests do not
  turn into a location log.
- Access is restricted to LAN/Tailscale by the rest of the deployment; the map
  endpoints are not public by themselves.

Verify after reloading Caddy:

```bash
# Style and glyphs resolve.
curl -sI http://127.0.0.1:8080/map/style.json
curl -sI http://127.0.0.1:8080/map/glyphs/Noto%20Sans%20Regular/0-255.pbf
curl -sI http://127.0.0.1:8080/map/sprites/light.json

# Range request: 206 with Content-Range and the PMTiles content type.
curl -sI -H 'Range: bytes=0-127' \
  http://127.0.0.1:8080/map/region-<build>.pmtiles

# Missing tile: 404, never index.html.
curl -sI http://127.0.0.1:8080/map/region-missing.pmtiles
```

## 6. Attribution

The basemap is an OpenStreetMap Produced Work under ODbL. Attribution is
required and always visible:

- The MapLibre style carries `"attribution": "© OpenStreetMap"` for the vector
  source, and
  `"attribution": "Terrain: Mapterhorn / Copernicus DEM GLO-30 (DLR, Airbus via EU/ESA) © OpenStreetMap"`
  for the `dem` source. The terrain archive's own metadata likewise carries
  Mapterhorn attribution.
- `MovementMap` renders a visible "© OpenStreetMap" link to
  <https://www.openstreetmap.org/copyright> over the map. It is a link, not a
  request, so it does not break the no-third-party-requests rule.
- Do not hide the attribution, and do not add analytics or logo requests.

## 7. Back up and restore imported tracks

Raw imported GPX/TCX/FIT bytes are the evidence behind every derived Movement
number, so a database-only backup is not a restore. They live at
`<db parent>/movement/raw/<sha256>.<ext>` (mode 0600, git-ignored) unless
`POTAETO_MOVEMENT_RAW_DIR` overrides the location.

`scripts/backup.sh` takes the SQLite snapshot first, then archives the raw
directory when it holds any files:

- `potaeto-<UTC timestamp>.raw.tar.gz` beside the daily `.db.gz`, and
  `potaeto-<ISO week>.raw.tar.gz` in the weekly rotation.
- Both are written mode 0600 and pruned with the same 7 daily / 4 weekly limits
  as the database archives.

`scripts/restore.sh` finds the sibling `*.raw.tar.gz` automatically for a
`*.db.gz` snapshot (or takes `--raw-archive PATH`), validates it before writing
anything — gzip integrity, a readable listing, relative paths only, a trial
extraction into a private temp directory, no symlinks — and installs each file
at mode 0600 under `<dest parent>/movement/raw` (or `--raw-dir` /
`POTAETO_MOVEMENT_RAW_DIR`). `--no-raw` restores the database only, and
`--dry-run` validates everything without writing.

```bash
# Validate both archives without touching live data.
scripts/restore.sh --backup "$HOME/potaeto-backups/daily/potaeto-<stamp>.db.gz" --dry-run

# Full restore, database plus raw tracks.
scripts/restore.sh --backup "$HOME/potaeto-backups/daily/potaeto-<stamp>.db.gz"
```

Deleting a Movement session deletes its raw file as well; a later backup no
longer contains it. That is intentional — deletion is real.
