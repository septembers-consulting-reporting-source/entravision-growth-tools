# Category library

Drop the four files that `exporter/lms_bulk_export.js` writes here:

* `lms_<root>_library_<YYYY-MM-DD>.json` (the one the tool reads)
* `lms_<root>_categories_<date>.csv`, `lms_<root>_keywords_<date>.csv`, `lms_<root>_ads_<date>.csv` (for people)

The tool reads every group here: the newest library JSON of each `<root>`, by the date in its name, merged into one library (round 568). Drop a whole new export, or just the four files of the groups you exported again; older files of a group are ignored. To read one from somewhere else, set `LMS_LIBRARY_SOURCE` to a file, a folder or an https URL. Nobody pulls the library from advertiserreports automatically: a person runs the exporter and drops the files here.
