# ZIP radius (September)

September's own ZIP radius: the ZIP codes within a radius of a ZIP code, a point or an address, built from public data only. It belongs to September Reporting and stays when the LMS estimate tool is removed. It does not import, copy or call anything from the LMS estimate package, any vendor's ZIP service, its key or its crosswalk file, and `tests/test_round570.py` checks that.

## Where it is used (round 607)
Jefe, Oct 28 2026: "i dont need it as a url its only built for the estimate tool". So this module has no page of its own: the round 573 staff tool at /admin/zip-radius was removed and that address is a plain 404. It serves the search estimate's ZIP radius (`portal/lms_host.py`, `zip_source`):

* While the Entravision search estimate tool is in September Reporting, its ZIP radius uses Entravision's ZIP service when that service's key is set. When the key is not set, or the service does not answer, the host uses this module instead and says so on the result ("ZIPs from public Census data."). An input the service refused is never retried here.
* The choice is made in one place in the host, never inside the Entravision package, and this module never imports that package.
* **Standing rule (Jefe, Oct 28 2026):** when the Entravision tool leaves, Entravision's ZIP radius leaves with it (its package and, removed from the deploy settings by Jefe, its key), and this module becomes the only ZIP radius, for September's own estimate and campaign builder. That swap needs no code change beyond removing the package; `tests/test_round607.py` proves the ZIP radius still works with the package's ZIP client and the key both absent.

## Data
The US Census Gazetteer ZCTA national file (public domain).

1. Download the national ZCTA Gazetteer file from https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.html (choose the newest year, "ZIP Code Tabulation Areas", national file). It comes as a zip holding `<year>_Gaz_zcta_national.txt`. Files up to 2024 are tab separated; the 2026 file is pipe separated with an extra GEOIDFQ column. Both are read (round 586): the separator is the one whose header names every needed column.
2. Unzip it and drop the `.txt` file into `.claude-xfer/zip-radius/data/` beside pybuild. The next build shift carries it into `portal/zip_radius/data/`. Never commit the zip.

The newest `<year>_Gaz_zcta_national.txt` in `data/` is read. `ZIP_RADIUS_GAZETTEER` can point at another file or folder.

### County and state (round 580)
The US Census 2020 ZCTA to county relationship file, national (public domain). A second one time download:

1. Download `tab20_zcta520_county20_natl.txt` from https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/tab20_zcta520_county20_natl.txt (listed on https://www.census.gov/geographies/reference-files/time-series/geo/relationship-files.html under 2020, "ZIP Code Tabulation Area (ZCTA5)", "ZCTA to County"). It is a plain pipe separated text file, about 7 MB (UTF-8 with a byte order mark).
2. Drop it into `.claude-xfer/zip-radius/data/` beside the Gazetteer file. The next build shift carries both into `portal/zip_radius/data/`.

How it is used (`county.py`):
* The file is read from the same folder as the Gazetteer file in use. `ZIP_RADIUS_COUNTY_FILE` can point at another file or folder. The newest `tab<yy>_zcta5<yy>_county<yy>_natl.txt` wins.
* A ZIP that crosses county lines gets the county holding most of its land (ties: most water, then the lower county code).
* The state is the USPS code for the first two digits of the county code (the FIPS state code). Nothing comes from a vendor file. A ZIP that crosses a state line takes the state of its main county.
* DMA stays empty. Nielsen DMAs are not public data, and this module never copies them from anywhere.
* No file: county and state are empty and everything else works. A file that cannot be read, or a `ZIP_RADIUS_COUNTY_FILE` folder with no file in it: the same, with a notice on the result saying so.
* When a county is known, the search estimate's Area card shows County and State columns, and `to_csv` adds `county` and `state`.

## Known gaps
* ZIP codes created after the 2020 Census are not in the Census ZCTA files, so they are missing from this module's results. Vendor ZIP lists that add them place each one by a single point; this module does not.
* A ZCTA is the Census area for a ZIP code, not the Postal Service's delivery route, so a few ZIPs (PO boxes, single buildings) have no ZCTA.
* Counties are the 2020 Census counties. Connecticut's 2022 change to planning regions is not reflected.
* Boundary method is approximate (see Methods).

## Methods
* **Centroid:** the ZIP's Census internal point is inside the radius (haversine, mean earth radius 3,958.7613 miles). Exact for that definition.
* **Boundary (approximate):** each ZIP is treated as a circle with its land area. It counts when that circle reaches the radius. The result's notices say so. Exact boundaries from Census ZCTA shapes are a later option.

## Contract
`lookup(center, radius_mi, method)` returns `{location, method_applied, count, zips: [{zip, distance_mi, centroid_in_radius, county, state, dma, source, zip_type}], notices, data_version}`. This is the same shape as the LMS package's ZIP radius client, so screens can use either. County and state come from the county file when it is present (see County and state); DMA is always empty. `data_version` names both files when both are used. Errors are `ZipRadiusError` with a code: `not_configured`, `invalid_input`, `not_found` or `unavailable`.

The center can be a 5 digit ZIP, a latitude and longitude, or an address (see Addresses). `to_csv(result)` gives a CSV of a result.

## Addresses
Any center that is not a 5 digit ZIP and not a point is taken as an address and placed by the public US Census geocoder (`geocode.py`), on the server. The result's `location.matched_address` is the address the Census matched and `location.geocoder` is `census`. A 5 digit ZIP still uses its Gazetteer point and never calls the network.

Why the Census geocoder: it is free, public and needs no key, it uses the same Census data family as the Gazetteer, and it keeps the module free of any vendor.

Limits:
* The request is `GET https://geocoding.geo.census.gov/geocoder/locations/onelineaddress` with the address, `benchmark=Public_AR_Current` and `format=json`. Only that host is called, on https and port 443, and redirects are refused.
* The address must be 5 to 200 characters after tidying spaces, with no control characters (`invalid_input` otherwise).
* No match is `not_found`. A timeout, a dropped connection, any status other than 200, or a reply that is not JSON, is malformed or is over 1 MB is `unavailable`.
* Each request waits at most 15 seconds. Statuses 429, 500, 502, 503 and 504 are retried, at most 3 tries in all, waiting 1 then 2 seconds (a 429 Retry-After is honored up to 30 seconds), and never once 60 seconds would have passed since the first try. Timeouts and dropped connections are not retried.
* Successful results are kept for one day, at most 256 addresses, keyed by the tidied lowercase address. Failures are not kept. `geocode.clear_cache()` empties it.
* Error messages are fixed plain text: they never carry the address or the library's error text, and nothing is logged.

## Tests
`python3 tests/test_round570.py`, `python3 tests/test_round572.py`, `python3 tests/test_round580.py`, `python3 tests/test_round586.py` and `python3 tests/test_round607.py` from the repo root. They run on a small fixture Gazetteer, plus the real file when one is present. The geocoder tests use a fake opener and never call the network.
