# ZIP reference file (round 620)

The ZIP radius reads `zip_reference_<YYYY-MM-DD>.json` here: the ZIP Code Mapping app's own `server/data/zip-reference.json`, renamed with the date in its `generatedAt`. Fields `zip, lat, lng, zcta, type, parent, state, county, dma`, one row per ZIP (2020 Census ZCTA points plus the internal ZIP XREF workbooks).

To refresh it, in the ZIP Code Mapping app run `npm run build:zip-reference`, copy the file here under the dated name, then run:

    python3 tests/check_ziplocal.py
    python3 tools/ziplocal_parity.py --js <zipcode-mapping-main>/server/zip-radius.js

The newest file by the date in its name is used; set `LMS_ZIP_REFERENCE` to read a file or folder elsewhere (a file named directly must follow the same name). Without a file the host uses its next ZIP radius source. This file gives no Google location ids: those come from the postal code file in `data/geo/`.
