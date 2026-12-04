# Urban Water Body Analyzer (100 Smart Cities)

A web application for the water bodies of India's Smart Cities. It is a Python port of the
GEE app v8 ("Urban Water Body Analyzer"), turned into a batch pipeline plus a public website.

- **Pipeline** (`pipeline/`): Python + Google Earth Engine. Detects water, builds a fixed
  inventory of water bodies with stable IDs, measures monthly area and water quality inside
  each one, and makes rasters and download bundles.
- **Backend** (`backend/`): Flask, no database. Reads the pipeline files directly; users and
  logs are JSON files in `backend/storage/`. API, Google sign-in, role checks, gated downloads,
  admin tools.
- **Frontend** (`frontend/`): React + Vite + Tailwind CSS + MapLibre + ECharts. Layout in the
  style of the WRI regional sites, set in Times New Roman.
- **TiTiler** (Docker): serves map tiles from the raster files.

```
GEE  ->  pipeline (files in data/processed)  ->  Flask API (reads files)  ->  React
                                         \->  bundle (data/release)  ->  gated downloads
```

The website never calls Earth Engine. All numbers come from pipeline runs, so your GEE quota
is used once per city and month, not once per visitor.

## Folder map

```
uwba/
  shared/parameters.json      water quality parameters and indicative limits (single source)
  data/raw/Smart_Cities_Merged/   the 100 Smart City boundaries (provided)
  pipeline/                   python -m wbpipe ...
  backend/                    flask --app wsgi ...
  frontend/                   npm run dev
  reports/                    Word reports of a city: python reports/generate_city.py --city indore --out <folder>
  docker-compose.yml          TiTiler (optional, map pixel layers)
  deploy/                     Nginx and systemd examples
  docs/                       SETUP, PIPELINE, API, DEPLOYMENT
```

## Quick start (local)

Full step-by-step instructions, including Google Cloud setup, are in [docs/SETUP.md](docs/SETUP.md).

```bash
docker compose up -d                                  # optional: TiTiler on 8001

cd pipeline && python -m venv .venv && .venv\Scripts\activate   # Windows (Linux/Mac: source .venv/bin/activate)
pip install -r requirements.txt
earthengine authenticate
# edit config.yaml: gee.project
python -m wbpipe boundaries
python -m wbpipe detect --city indore --period 2025-03      # parity check vs the GEE app
python -m wbpipe run --city indore
python -m wbpipe bundle --city indore

cd ../backend && python -m venv .venv && .venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env        # then fill SECRET_KEY, GOOGLE_CLIENT_ID, ADMIN_EMAILS
flask --app wsgi check
flask --app wsgi run --port 5000

cd ../frontend && npm install && npm run dev         # http://localhost:5173
```

## Access rules

| Who | Can do |
|---|---|
| Visitor (not signed in) | Home, Cities list, Methods, About, see the download catalog |
| Any Google account | Maps, charts, rankings, search (when `REQUIRE_LOGIN_TO_VIEW=true`) |
| Verified email on `IIT_DOMAINS` | Everything above + all release files + custom exports + city Word reports (Reports page) |
| Admin | Users, roles, access requests, download log, rename / add water bodies |

All checks are done in Flask. Hiding a button in React is only for convenience.

## Data rules

- Water body ID `wb_uid` is a geohash of the polygon centre and stays the same across runs.
- Months without images have empty values (`qc_flag = no_images`). Nothing is interpolated.
- Water quality values are indicative. They are not calibrated with field data.
