# LMS forecast kit

Internal Entravision tool. It pulls Local Marketing Solutions categories exactly as advertiserreports stores them and turns them into a client forecast PDF.

## Flow

1. **Auto categories** (`exporter/lms_category_export.js`)
   Paste into the browser console on entravision.advertiserreports.com while signed in, then run:
   `await lmsExport({ url: "https://dealer-site.com", preparedFor: "Dealer name", geo: {...} })`
   It does the same auto match the Estimates screen uses (`getCategorySuggestions`, similarity of 0.7 or higher, top 10), picks the best selectable category, pulls its keywords, negatives and RSA (`getCategoryDetail`), and downloads `lms_package_<id>.json`.
   Pass `categoryIds: [...]` to choose categories yourself.
   Inside the tool, `match.py` does our own version of this match from the category library in `data/library/` (see HANDOFF.md section 7.5), so no one has to be signed in to advertiserreports.

2. **Forecast points**
   Run the category's positive keywords through Google Ads Keyword Planner (Forecast tab, Maximize clicks, target geography) at several monthly budgets. Run a few budgets twice; Google's results vary between runs and that spread becomes the range. Add them to the package as `forecast_points`, plus `keyword_volumes` from the Saved keywords tab.
   Next step: replace this manual step with the Google Ads API `GenerateKeywordForecastMetrics` call on an Entravision developer token.

3. **Render** (`render.py`)
   `python3 render.py data/<package>.json out/<name>.pdf [--logo lms_logo.png]`

## What the model does (`forecast.py`)

* Fits power and log diminishing returns curves through every forecast run and keeps the better fit.
* Likely range = 10th to 90th percentile of how far Google's own runs landed from the curve (replaces Matchcraft's fixed divide by 3).
* Market rate = Google top of page bid (high), weighted by search volume.
  Efficient zone: the next click costs no more than the market rate. Competitive: up to 2x.
* Recommended plan = largest tier still in the efficient zone.
* Leads = expected clicks x scenario rates (default 3%, 5%, 8%).

`negatives.py` groups the negatives into readable themes and checks that no negative blocks one of the category's own keywords.

## Files

* `data/ford_dealers_la.json` sample package (Ford Dealers - General, 20 mi around 90012, Keyword Planner runs from Oct 12, 2026)
* `fonts/` Inter Tight and JetBrains Mono (SIL OFL), embedded into the PDF
* Requires Python 3 with numpy, scipy, playwright (Chromium)
