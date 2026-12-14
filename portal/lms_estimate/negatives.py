"""Group a category's negative keyphrases into readable themes for the proposal."""
import functools
import re

THEMES = [
    ("Other brands", "Searches for a competing make", [
        "chevy", "chevys", "chevrolet", "chevrolets", "buick", "buicks", "vw", "volkswagen", "volkswagens", "volkswagon",
        "toyota", "toyotas", "bmw", "lexus", "mazda", "mazdas", "infiniti", "suzuki", "suzukis", "jaguar", "saab", "saabs",
        "mercedes", "mercedes benz", "mercedez benz", "benz", "honda", "hondas", "nissan", "altima", "maxima", "land rover",
        "range rover", "rover", "jeep", "jeeps", "genesis", "lincoln", "bentley", "lotus", "mini", "mini cooper", "alfa romeo",
        "ferrari", "vs ferrari", "rivian", "subaru", "subarus", "hyundai", "hyundais", "volvo", "audi", "aston martin", "acura",
        "gmc", "dodge", "dodges", "porsche", "lamborghini", "mitsubishi", "bugatti", "cadillac", "rolls royce", "mclaren", "kia",
        "maserati", "tesla", "fiat", "chrysler", "holden", "ram", "montero", "monte carlo"]),
    ("Other Ford lines", "Ford models this category does not cover", [
        "rangers", "ranger", "super duty", "sport trac", "sport tracs", "e series", "model t", "t model", "henry ford",
        "truck", "trucks", "experience center"]),
    ("Marketplaces and retailers", "People shopping a third party site", [
        "autotrader", "auto trader", "carmax", "car max", "carvana", "cars.com", "craigslist", "craigs list", "ebay", "e bay",
        "amazon", "walmart", "wallmart", "home depot", "lowes", "lowe's", "autozone", "napa", "pep boys", "pepboys", "oreilly",
        "reilly", "costco", "cargurus", "carguru", "iseecars", "kragen", "jegs", "jiffy", "jiffey", "by owner", "auction"]),
    ("Leasing, rental and finance", "Intent this category routes elsewhere", [
        "lease", "leases", "leasing", "rent", "rental", "rentals", "renting", "finance", "financing", "payment", "payments",
        "pay", "paypal", "credit", "insurance", "condos"]),
    ("Research and do it yourself", "Researchers, not buyers", [
        "how to", "howto", "how", "how can i", "diy", "do it yourself", "yourself", "guide", "guides", "review", "reviews",
        "rating", "ratings", "compare", "comparison", "vs", "difference", "specs", "instructions", "tutorial", "wiki",
        "wikipedia", "diagram", "examples", "examples of", "blog", "blogs", "forum", "forums", "edmunds", "edmund",
        "kelley blue book", "blue book", "bluebook", "car and driver", "car & driver", "caranddriver", "car driver",
        "autoblog", "howstuffworks", "howcast", "buzzfeed", "webmd", "average price", "average cost", "definition",
        "dictionary", "history", "info", "information", "list of", "what", "tips", "ideas", "idea", "step by step", "101",
        "article", "articles", "news", "checklist", "chart", "answer sheet", "answer key", "worksheet", "work sheet", "pdf",
        "carfax", "hack", "homemade", "home made", "make your own", "create your own", "problem", "codes", "mpg", "hp", "horsepower",
        "recall", "recalls", "smog", "smog check", "emission", "emissions", "patterns", "directions", "alternative",
        "alternatives", "diagnose", "fake", "crash", "crashed", "accident", "collision", "racing"]),
    ("Jobs", "Job seekers", [
        "job", "jobs", "career", "careers", "apprentice", "apprentices", "apprenticeship", "apprenticeships", "application",
        "applications", "manufacturing", "plant", "association", "club"]),
    ("Media, logins and social", "Navigational or entertainment searches", [
        "facebook", "youtube", "you tube", "utube", "instagram", "pinterest", "tinder", "login", "log in", "logon", "log on",
        "signin", "sign in", "signon", "sign on", "games", "xbox", "memes", "meme", "gif", "gifs", "movie", "video", "videos",
        "video of", "vlog", "stream", "streaming", "channel", "dvd", "mp3", "download", "downloads", "pictures", "picture",
        "pics", "pic", "photo", "photos", "photographs", "image", "images", "show me pics", "show me pictures", "logo",
        "magazine", "actor", "film", "fax", "faxes", "phone number", "announcements", "map", "maps", "return policy"]),
    ("Off topic and adult", "Irrelevant or unsafe matches", [
        "sex", "sexy", "lesbian", "lesbians", "boobs", "naughty", "murdered", "edible", "goats", "horse", "horses", "pets",
        "treadmill", "treadmills", "tractor", "whitney", "harrison", "rubycar", "weather", "tries", "senor", "jc", "board",
        "boards", "units", "unit", "weight", "heat", "heating", "hvac", "sound", "electronics", "generators", "insulation"]),
]
PARTS = ("Parts, accessories and repair", "Parts and service shoppers, not car buyers")


def group(negatives):
    lookup = {}
    for name, why, terms in THEMES:
        for t in terms:
            lookup.setdefault(t, name)
    out = {name: [] for name, _, _ in THEMES}
    out[PARTS[0]] = []
    for n in negatives:
        key = n.strip().lower()
        out[lookup.get(key, PARTS[0])].append(n)
    why = {name: w for name, w, _ in THEMES}
    why[PARTS[0]] = PARTS[1]
    rows = [{"theme": k, "why": why[k], "count": len(v), "examples": ([] if k == "Off topic and adult" else v[:8])} for k, v in out.items() if v]
    rows.sort(key=lambda r: -r["count"])
    return rows


@functools.lru_cache(maxsize=32768)
def _phrase(text):
    """The compiled phrase pattern for one negative. Round 568: cached, because
    the real library repeats each negative across hundreds of categories and
    re's own cache (512) thrashed, and conflicts() checks the text first: the library
    check took 30 s, now about 2 s."""
    return re.compile(r"(^|\s)" + re.escape(text) + r"(\s|$)")


def conflicts(positives, negatives):
    """Negatives that would block one of the category's own positives (phrase match logic)."""
    pos = [re.sub(r'[\[\]"]', "", p).lower() for p in positives]
    hits = []
    for n in negatives:
        low = n.lower()
        pat = _phrase(low)
        for p in pos:
            if low in p and pat.search(p):   # the substring test is a fast exact prefilter
                hits.append((n, p))
    return hits


if __name__ == "__main__":
    import json, sys
    pkg = json.load(open(sys.argv[1]))
    c = pkg["category"]
    for r in group(c["negatives"]):
        print(r["count"], r["theme"], "|", ", ".join(r["examples"]))
    print("conflicts:", conflicts(c["positives"], c["negatives"]))
