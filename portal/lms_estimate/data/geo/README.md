# City file

The area picker reads `cities_<cc>_<YYYY-MM-DD>.csv` here (cc = country code, lowercase), with the columns `criteria_id, name, canonical_name, state, lat, lng`: one row per active Google Ads city location with its center.

Make it offline from two public downloads, no sign in anywhere:

1. Google Ads geo targets CSV: https://developers.google.com/google-ads/api/data/geotargets
2. US Census national places gazetteer: https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.html

Then run `python3 tools/build_geo.py <geotargets.csv> <gazetteer places .txt>`. It writes the dated file here and prints how many cities matched. The newest file by the date in its name is used; set `LMS_GEO_SOURCE` to read a file or folder elsewhere. Without a file the screen keeps the sample's area.

# Postal code file (round 574)

The ZIP radius push reads `postal_us_<YYYY-MM-DD>.csv` here, with the columns `zip, criteria_id`: the Google location id of each US ZIP code. Make it offline from the same Google Ads geo targets CSV:

    python3 tools/build_postal.py <geotargets.csv>

It keeps active US postal codes, drops any ZIP Google lists twice, and writes the dated file here. `LMS_POSTAL_SOURCE` reads a file or folder elsewhere. Without it every ZIP stays "Google ids pending" and the push stays blocked.
