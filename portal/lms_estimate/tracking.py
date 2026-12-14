"""Tracking patterns for a build (round 762, the owner's decision of Nov 12
2026, item 11). Stdlib only, pure functions, no network.

The owner: "final url UTMs (can be pre saved one)"; "pretty standard but there
are situations where the client wants a specific one per ad."

A pattern is a final URL suffix: `name=value` pairs joined with `&`, with no
address in front. A value may hold two kinds of tag, both written in braces:

  build tags   {client} {campaign} {adgroup} {ad}: filled here, from the build
               (the client's name, the campaign's and the ad group's names and
               the ad's label), lower case, with every run of other characters
               turned into one underscore;
  value tags   {campaignid} {adgroupid} {keyword} {matchtype} {device} and the
               rest of VALUE_TAGS: left exactly as written, because Google
               fills them when the ad is clicked.

Any other tag is refused, so a typing mistake never reaches an ad.

Five levels can hold a pattern. The narrower wins and replaces the wider one
whole (patterns are never mixed): ad, then ad group, then campaign, then
client, then the standard. `resolve` gives the pattern and the level it came
from; `tag_ad` gives one ad's full tagged landing URL with its checks.

Checks (each a finding in the shape push.preflight uses: level, code, message,
where; level "block" or "warn"):
  tracking_unreadable        the pattern does not parse, or names an unknown tag
  tracking_value_missing     a build tag has nothing to fill it
  tracking_parameter_twice   a parameter is there twice, in the pattern or
                             together with the landing URL's own query
  tracking_personal_data     an email address or a phone number in a parameter
  tracking_long_number       (warn) a bare ten or eleven digit number that could
                             be a United States phone number
  tracking_bad_url           the landing URL is not a clean http or https address
  tracking_off_site          the tagged URL is not on the client's own website
  tracking_url_too_long      the landing URL or the tagged URL is over URL_MAX
                             characters; this is looked at first, and an address
                             that is too long gets this finding only (round 764)

The phone number rule (round 764), the same text as HANDOFF.md section 7.21.
Each parameter's name and value are read as typed and decoded up to three
times (an address escaped twice or three times hides nothing).

  Blocks (tracking_personal_data), at any of those readings:
  a. three digits, three digits, four digits with one to three separators
     between the groups, with or without a 1 or +1 in front and with or without
     brackets round the first three. A separator is a space, a hyphen or a
     dash, a dot, an underscore, a slash or a plus sign (a plus sign typed in a
     query is a space);
  b. brackets round the first three digits, then seven more digits, with or
     without separators: (310)5550100;
  c. +1 and ten digits, with or without separators, where the ten digits can be
     a United States number (the first and the fourth digit are 2 to 9) and no
     letter or digit stands right before the plus sign: +13105550100;
  d. after decoding only: a plus sign, then 8 to 19 digits and separators (a
     number of another country, typed as %2B44...).

  Warns (tracking_long_number), in the value only: a run of exactly ten digits
  that can be a United States number (first and fourth digit 2 to 9), or of
  eleven digits that is a 1 and then such a number, standing alone: no digit
  and no letter right before or after it. An escape still left in the text
  (%2D) counts as a break, never as digits. The same number glued to one short
  word also warns (tel3105550100, 3105550100x): 1 to 8 letters on one side
  only, with no letter or digit on the other side and none before the word.

  Not flagged, on purpose: a ZIP code, a year, a date, a price, any run of
  another length, a ten digit number that cannot be a United States number
  (a time stamp such as 1731400000), and digits inside a longer run of letters
  and digits such as a Google click id (letters on both sides, more than 8
  letters, or other digits in the same run). A warning is the most a bare number
  gets, because a ten digit id and a phone number look the same.

The model never writes tracking: nothing here takes a model.
"""
import re
import urllib.parse

try:
    from . import push
except ImportError:  # run from this folder
    import push

LEVELS = ("ad", "ad_group", "campaign", "client", "standard")
LEVEL_WORDS = {"ad": "this ad", "ad_group": "the ad group", "campaign": "the campaign",
               "client": "the client", "standard": "the standard"}
BUILD_TAGS = ("client", "campaign", "adgroup", "ad")
# Google's own tags for a search campaign. Left as written; Google fills them at the click.
VALUE_TAGS = frozenset("""
campaignid adgroupid keyword matchtype device devicemodel network creative placement target targetid
feeditemid extensionid loc_interest_ms loc_physical_ms gclid random
""".split())
STANDARD_PATTERN = ("utm_source=google&utm_medium=cpc&utm_campaign={campaign}&utm_content={adgroup}"
                    "&utm_term={keyword}&campaignid={campaignid}&adgroupid={adgroupid}"
                    "&matchtype={matchtype}&device={device}")
PATTERN_MAX = 1000      # a ceiling of our own for one pattern
PARAMETERS_MAX = 40
URL_MAX = 2048          # Google's limit for a final URL
SLUG_MAX = 100
SLUG_INPUT_MAX = 2000   # round 764: only this much of a build value is read to make a slug
DECODE_LEVELS = 3       # round 764: how many times a parameter is decoded when looking for personal data

_NAME_RE = re.compile(r"[A-Za-z0-9_.\-]{1,60}")
_VALUE_PART_RE = re.compile(r"\{([^{}]*)\}|%[0-9A-Fa-f]{2}|[A-Za-z0-9._~\-]+")
# Round 764: personal_data never gives these patterns more than URL_MAX
# characters (the email pattern alone takes seconds on 50,000 characters with
# no @ in them, and hours on 200,000), and each phone pattern below reads a
# bounded number of characters from any place it starts.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
# A separator between the groups of a phone number: a space (also a tab or a
# space that does not break), a hyphen or a dash, a dot, an underscore, a slash,
# or a plus sign (a plus sign typed in a query is a space).
_SEP = r"[-. _+/\t\u00a0\u2010-\u2015\u2212]"
_ONE = r"(?:\+?1" + _SEP + r"{0,2})?"
# Rule a: 3, 3 and 4 digits with separators between the groups.
_PHONE_RE = re.compile(r"(?<![0-9])" + _ONE + r"\(?[0-9]{3}\)?" + _SEP + r"{1,3}[0-9]{3}" + _SEP
                       + r"{1,3}[0-9]{4}(?![0-9])")
# Rule b: brackets round the first three digits, separators or none after.
_BRACKET_PHONE_RE = re.compile(r"(?<![0-9])" + _ONE + r"\([0-9]{3}\)" + _SEP + r"{0,3}[0-9]{3}" + _SEP
                               + r"{0,3}[0-9]{4}(?![0-9])")
# Rule c: +1 and a number that can be a United States one, separators or none.
_PLUS_ONE_RE = re.compile(r"(?<![A-Za-z0-9])\+1" + _SEP + r"{0,2}\(?[2-9][0-9]{2}\)?" + _SEP
                          + r"{0,3}[2-9][0-9]{2}" + _SEP + r"{0,3}[0-9]{4}(?![0-9])")
# Rule d: after decoding only, a plus sign and a number of any country.
_PLUS_PHONE_RE = re.compile(r"\+[0-9][0-9\-. ]{6,17}[0-9]")
# The warning: ten digits that can be a United States number, or a 1 and ten such digits, standing alone.
_BARE_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9])(1?)[2-9][0-9]{2}[2-9][0-9]{6}(?![A-Za-z0-9])")
# The same number glued to one short word (tel3105550100, 3105550100x): 1 to GLUED_MAX letters on one
# side only, nothing else joined on. A click id is a long run of mixed letters and digits and never fits.
GLUED_MAX = 8
_GLUED_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z]{1,%d}(1?)[2-9][0-9]{2}[2-9][0-9]{6}(?![A-Za-z0-9])"
                              r"|(1?)[2-9][0-9]{2}[2-9][0-9]{6}[A-Za-z]{1,%d}(?![A-Za-z0-9]))" % (GLUED_MAX, GLUED_MAX))
_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}")
_TAG_RE = re.compile(r"\{[a-z_]+\}")


class TrackingError(ValueError):
    """A pattern that cannot be used. The message is plain; `code` names the check."""

    def __init__(self, message, code="tracking_unreadable"):
        super().__init__(message)
        self.code = code


def key(name):
    """How a campaign, ad group or ad label is matched: case and spacing aside."""
    return " ".join(str(name if name is not None else "").casefold().split())


def is_set(pattern):
    """True when a level holds a pattern (blank text and None mean it holds none)."""
    return isinstance(pattern, str) and bool(pattern.strip())


def parse(pattern):
    """[{"name", "value", "tags"}] for a pattern, in order. Raises TrackingError
    with a plain message when the pattern cannot be read."""
    if not isinstance(pattern, str):
        raise TrackingError("The tracking pattern must be text.")
    text = pattern.strip()
    if text.startswith("?"):
        text = text[1:]
    if not text:
        raise TrackingError("The tracking pattern is empty.")
    if len(text) > PATTERN_MAX:
        raise TrackingError(f"The tracking pattern is {len(text):,} characters; the limit is {PATTERN_MAX:,}.")
    if any(ch.isspace() for ch in text):
        raise TrackingError("The tracking pattern has a space or a line break in it.")
    if "#" in text or "://" in text or text.startswith("/") or "?" in text:
        raise TrackingError("The tracking pattern holds only what goes after the question mark of an address: "
                            "name=value pairs joined with &, and no address of its own.")
    parts = text.split("&")
    if len(parts) > PARAMETERS_MAX:
        raise TrackingError(f"The tracking pattern has {len(parts)} parameters; the limit is {PARAMETERS_MAX}.")
    out, seen = [], set()
    for n, part in enumerate(parts, 1):
        if not part:
            raise TrackingError(f"The tracking pattern has an empty part (parameter {n}); check for a doubled &.")
        name, eq, value = part.partition("=")
        if not eq or not _NAME_RE.fullmatch(name):
            raise TrackingError(f"Parameter {n} of the tracking pattern is not written as name=value: {part[:60]}")
        if not value:
            raise TrackingError(f"Parameter {name} of the tracking pattern has no value.")
        tags, pos = [], 0
        while pos < len(value):
            m = _VALUE_PART_RE.match(value, pos)
            if not m:
                raise TrackingError(f"Parameter {name} of the tracking pattern has a character that cannot go "
                                    f"in an address as typed: {value[pos]!r}")
            if m.group(1) is not None:
                tag = m.group(1)
                if tag not in BUILD_TAGS and tag not in VALUE_TAGS:
                    raise TrackingError(f"Parameter {name} of the tracking pattern uses {{{tag[:40]}}}, "
                                        "which is not a tag this tool or Google knows.")
                tags.append(tag)
            pos = m.end()
        if name.casefold() in seen:
            raise TrackingError(f"The tracking pattern has the parameter {name} twice.", "tracking_parameter_twice")
        seen.add(name.casefold())
        out.append({"name": name, "value": value, "tags": tags})
    return out


def problem(pattern):
    """Why a pattern cannot be saved, as a plain sentence, or "" when it parses."""
    try:
        parse(pattern)
    except TrackingError as exc:
        return str(exc)
    return ""


def slug(text):
    """A build value as it goes into an address: lower case, every run of other
    characters one underscore, anything outside plain letters and digits escaped."""
    words = re.findall(r"[^\W_]+", str(text if text is not None else "")[:SLUG_INPUT_MAX].lower())
    return urllib.parse.quote("_".join(words)[:SLUG_MAX].strip("_"), safe="")


def fill(pattern, build):
    """The suffix with the build tags filled from `build` ({"client", "campaign",
    "adgroup", "ad"}) and Google's value tags left as written. Raises
    TrackingError when the pattern does not parse or a build tag has no value."""
    parts = []
    for p in parse(pattern):
        def put(m, name=p["name"]):
            tag = m.group(1)
            if tag in VALUE_TAGS:
                return m.group(0)
            value = slug((build or {}).get(tag))
            if not value:
                raise TrackingError(f"Parameter {name} of the tracking pattern uses {{{tag}}}, "
                                    f"and this build has no {_TAG_WORDS[tag]} to fill it.", "tracking_value_missing")
            return value
        parts.append(p["name"] + "=" + re.sub(r"\{([^{}]*)\}", put, p["value"]))
    return "&".join(parts)


_TAG_WORDS = {"client": "client name", "campaign": "campaign name", "adgroup": "ad group name", "ad": "ad label"}


def join(landing_url, suffix):
    """The landing URL with the suffix added to its query, before any fragment."""
    url = str(landing_url or "").strip()
    base, mark, fragment = url.partition("#")
    if not suffix:
        return url
    if "?" not in base:
        base += "?"
    elif not base.endswith(("?", "&")):
        base += "&"
    return base + suffix + mark + fragment


def resolve(levels, ad):
    """(pattern, level) for one ad: the narrowest level that holds a pattern.

    `levels` is {"standard": pattern, "client": pattern, "campaign": {campaign:
    pattern}, "ad_group": {campaign: {ad group: pattern}}, "ad": {label:
    pattern}}; names are matched with `key` (case and spacing aside). `ad` is
    {"label", "campaign", "ad_group"}. With nothing saved anywhere the standard
    is STANDARD_PATTERN."""
    levels = levels if isinstance(levels, dict) else {}
    ad = ad if isinstance(ad, dict) else {}
    campaign, group, label = key(ad.get("campaign")), key(ad.get("ad_group")), key(ad.get("label"))

    def keyed(d, k):
        if not isinstance(d, dict) or not k:
            return None
        for name, value in d.items():
            if key(name) == k:
                return value
        return None

    found = {
        "ad": keyed(levels.get("ad"), label),
        "ad_group": keyed(keyed(levels.get("ad_group"), campaign), group),
        "campaign": keyed(levels.get("campaign"), campaign),
        "client": levels.get("client"),
        "standard": levels.get("standard"),
    }
    for level in LEVELS:
        if is_set(found[level]):
            return found[level].strip(), level
    return STANDARD_PATTERN, "standard"


def _finding(level, code, message, where):
    return {"level": level, "code": code, "message": message, "where": where}


def _decoded(text):
    """The text as typed and decoded up to DECODE_LEVELS times, each reading once
    (an address escaped twice or three times hides nothing)."""
    out = [text]
    for _ in range(DECODE_LEVELS):
        nxt = urllib.parse.unquote(out[-1])
        if nxt == out[-1]:
            break
        out.append(nxt)
    return out


TOO_LONG_TO_CHECK = "more characters than an address can hold, so it was not read for personal data"


def personal_data(name, value):
    """("block" or "warn", what was found) for one parameter, or None. The rule
    is in the note at the top of this file.

    Round 764: the length is looked at before any pattern runs. A name and a
    value that together are over URL_MAX characters cannot be part of an address
    Google takes, so they are refused as they stand ("block") and never read."""
    name, value = str(name), str(value)
    if len(name) + len(value) > URL_MAX:
        return "block", TOO_LONG_TO_CHECK
    value = _TAG_RE.sub("", value)
    for raw in (name, value):
        for text in _decoded(raw):
            if "@" in text and _EMAIL_RE.search(text):
                return "block", "an email address"
            # Rule d: a plus sign typed in a query is a space, so only an escaped one (%2B) starts
            # a number of another country.
            if (_PHONE_RE.search(text) or _BRACKET_PHONE_RE.search(text) or _PLUS_ONE_RE.search(text)
                    or (text != raw and _PLUS_PHONE_RE.search(text))):
                return "block", "a phone number"
    for text in _decoded(value):
        blanked = _ESCAPE_RE.sub(" ", text)
        m = _BARE_NUMBER_RE.search(blanked) or _GLUED_NUMBER_RE.search(blanked)
        if m:
            return "warn", ("an eleven digit number that starts with 1" if any(m.groups()) else "a ten digit number") \
                + ", which may be a phone number"
    return None


def _too_long(what, length, where):
    return _finding("block", "tracking_url_too_long", f"the {what} address is {length:,} characters; Google's limit "
                    f"is {URL_MAX:,}, so nothing else about it was checked", where)


def url_findings(url, site, where):
    """The checks on one tagged URL: a clean http or https address, on the
    client's own site, no parameter twice, no personal data, not too long.
    `site` is the client's website address (or what push._site_of returns)."""
    out = []
    url = str(url or "")
    if len(url) > URL_MAX:   # round 764: first, before any pattern runs; the other checks are skipped
        return [_too_long("tagged", len(url), where)]
    if not re.match(r"^https?://[^/?#]", url, re.I) or not push._url_clean(url):  # noqa: SLF001 - the push's own rule
        out.append(_finding("block", "tracking_bad_url", "the landing address must be a full http or https address "
                            f"with no user name, password or hidden characters, got {url[:120]!r}", where))
        return out
    own = site if isinstance(site, dict) else push._site_of(site)  # noqa: SLF001 - the push's own reading of a site
    if not own:
        out.append(_finding("block", "tracking_off_site", "the client has no website address of its own to check "
                            "the landing address against", where))
    elif not push.on_site(url, own):
        out.append(_finding("block", "tracking_off_site", f"the landing address {url[:120]!r} is not on the client's "
                            f"website {own['host'] + own['path']}", where))
    query = url.partition("#")[0].partition("?")[2]
    seen, twice = set(), []
    for part in [p for p in query.split("&") if p]:
        name, _, value = part.partition("=")
        folded = urllib.parse.unquote(name).casefold()
        if folded in seen and name not in twice:
            twice.append(name)
        seen.add(folded)
        found = personal_data(name, value)
        if found and found[0] == "block":
            out.append(_finding("block", "tracking_personal_data", f"the parameter {name[:60]} holds {found[1]}; "
                                "personal data never goes into an address", where))
        elif found:
            out.append(_finding("warn", "tracking_long_number", f"the parameter {name[:60]} holds {found[1]}; "
                                "check that it is not one", where))
    for name in twice:
        out.append(_finding("block", "tracking_parameter_twice", f"the parameter {name[:60]} is in the address twice "
                            "once the tracking is added to the landing address's own; take it out of one of them", where))
    return out


def tag_ad(ad, levels, *, client_name, site):
    """One ad's tracking, as plain data:

      {"label", "campaign", "ad_group", "landing_url", "level", "pattern",
       "suffix", "url", "findings"}

    `level` is where the pattern came from (one of LEVELS), `suffix` the pattern
    with the build tags filled (Google's value tags left in), `url` the full
    tagged landing address. When the pattern cannot be used, `suffix` is "" and
    `url` is the landing address untagged, with a blocking finding saying why.

    Round 764: a landing address over URL_MAX characters is refused first, with
    the length finding only; no pattern is filled and nothing else is checked."""
    ad = ad if isinstance(ad, dict) else {}
    label = str(ad.get("label") or "")
    landing = str(ad.get("final_url") or "").strip()
    where = f"tracking, ad {label[:120]}" if label else "tracking"
    pattern, level = resolve(levels, ad)
    if len(landing) > URL_MAX:
        return {"label": label, "campaign": str(ad.get("campaign") or ""), "ad_group": str(ad.get("ad_group") or ""),
                "landing_url": landing, "level": level, "pattern": pattern, "suffix": "", "url": landing,
                "findings": [_too_long("landing", len(landing), where)]}
    findings, suffix = [], ""
    try:
        suffix = fill(pattern, {"client": client_name, "campaign": ad.get("campaign"),
                                "adgroup": ad.get("ad_group"), "ad": label})
    except TrackingError as exc:
        findings.append(_finding("block", exc.code, f"{exc} The pattern comes from {LEVEL_WORDS[level]}", where))
    url = join(landing, suffix)
    findings.extend(url_findings(url, site, where))
    return {"label": label, "campaign": str(ad.get("campaign") or ""), "ad_group": str(ad.get("ad_group") or ""),
            "landing_url": landing, "level": level, "pattern": pattern, "suffix": suffix, "url": url,
            "findings": findings}
