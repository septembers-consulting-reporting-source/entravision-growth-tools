"""Jefe's copywriting doctrine, as a prompt and as a set of checks.

Round 81 (Jefe), who supplied the whole standard: four primary directives of
which the bottom three are mandatory every time, six further rules, and a
worked output format carrying a character count beside every line.

Two things had to be decided while turning that into code, and both are worth
stating rather than burying.

The first is that three of his four directives are actually testable against
the text, and one is not. Whether a line can be FALSIFIED and whether NOBODY
ELSE COULD SAY IT are properties of the words: a line with no number, no named
thing, no timeframe and no contrast is a line any competitor could paste into
their own ad, and one that asserts nothing cannot be checked by anybody.
Whether a line can be VISUALISED is not something this can read. So the first
two are checked here and reported as checks, the third is the model's own
answer and is labelled as the model's claim, and none of them is ever presented
as a measured result.

The second is about his examples. He supplied several famous brand lines as
calibration. Shipping those verbatim as few shot examples invites the model to
echo a real campaign's line into a client's ad, which is the client's legal
problem and not a theoretical one. So what is encoded here is the MECHANISM
each of those lines uses, with his own lawyer lines as the worked examples,
plus a hard instruction never to reuse a known brand's line.
"""
import re

# The four. The last three are mandatory on every line, by his instruction.
DIRECTIVES = (
    ('visualizable', 'Can I visualise it', False),
    ('falsifiable', 'Can I falsify it', True),
    ('ownable', 'Can nobody else say it', True),
    ('matched', 'Abstract enough to be interesting, concrete enough to match '
                'the intent behind the query', True),
)

# The mechanisms behind the exemplars, rather than the exemplars themselves.
MECHANISMS = (
    'Name the two ends of a range instead of the middle, so the claim covers '
    'more ground than a boast would and is still checkable.',
    'Replace the category word with the unit the person actually wants, so the '
    'product is measured in their terms rather than yours.',
    'Point at what the competitor cannot claim, without naming the competitor.',
    'Set the thing you do against the thing others settle for, in one line, so '
    'the contrast carries the argument instead of an adjective.',
    'Attach a number or a timeframe to the promise, so it can be held to.',
)

# His own lines, which are his to use, shown as the shape to aim at.
EXEMPLARS = (
    'The "nice" lawyers write the smaller checks.',
    'We prep your case for trial. Others prep for a quick check.',
    'Our phone calls are returned. We hear yours. Today.',
    '30+ years in the courtroom. Not just the office.',
    'Your compensation is paid in full. Not in installments.',
)

# Lines any advertiser in any industry could run. If one of these is the whole
# idea, the line is not owned by this business.
FILLER = (
    'best in class', 'world class', 'world-class', 'industry leading',
    'industry-leading', 'we care', 'we care about you', 'quality service',
    'quality you can trust', 'your trusted partner', 'trusted partner',
    'we have got you covered', "we've got you covered", 'we got you covered',
    'one stop shop', 'one-stop shop', 'the best choice', 'best choice',
    'great service', 'great prices', 'unbeatable prices', 'top notch',
    'top-notch', 'second to none', 'satisfaction guaranteed', 'act now',
    'dont wait', "don't wait", 'limited time only', 'call today for a quote',
    'we are here to help', 'your satisfaction is our priority', 'peace of mind',
    'state of the art', 'state-of-the-art', 'cutting edge', 'cutting-edge',
    'leading provider', 'premier provider', 'exceptional service',
)

NUMBER = re.compile(r'\d')
TIME = re.compile(r'\b(today|tonight|tomorrow|same day|overnight|'
                  r'\d+\s*(hour|hours|day|days|week|weeks|month|months|'
                  r'year|years|minute|minutes|second|seconds))\b', re.I)
# The contrast constructions his own lines lean on.
CONTRAST = re.compile(r'\b(not|never|instead of|rather than|without|'
                      r'others|everyone else|unlike|no)\b', re.I)
WORD = re.compile(r"[a-z0-9']+")

# Two tiers, because they are not equally owned. The name of this company, the
# place it serves, the thing it sells and the person it sells to are its own.
# The industry word and the keyword list are shared with every competitor in
# the same auction, so a line resting only on those is not owned by anybody.
SPECIFIC_FIELDS = ('company', 'location', 'customer', 'conversion_goal',
                   'product', 'offer')
GENERAL_FIELDS = ('industry', 'business_model', 'high_value_keywords',
                  'good_signals')
CONTEXT_FIELDS = SPECIFIC_FIELDS + GENERAL_FIELDS
STOP = {'the', 'a', 'an', 'and', 'or', 'of', 'for', 'to', 'in', 'on', 'at',
        'we', 'our', 'you', 'your', 'is', 'are', 'be', 'with', 'that', 'this',
        'it', 'its', 'us', 'from', 'by', 'as', 'do', 'does', 'get', 'more',
        'best', 'new', 'now', 'all', 'can', 'will', 'who', 'what', 'their',
        'they', 'them', 'have', 'has', 'not', 'no', 'but', 'so', 'if', 'when'}


def _words(value):
    return [w for w in WORD.findall(str(value or '').lower()) if w not in STOP]


def _stem(word):
    """Crude, and crude is the right amount here.

    The business writes "Qualified signup" and the ad says "Qualify". Exact
    word matching would call that line untethered, which is the opposite of
    true. Five characters catches ordinary English inflection without dragging
    in a stemmer this does not need.
    """
    return word[:5] if len(word) > 5 else word


def supplied(context, fields=CONTEXT_FIELDS):
    """The business's own words, as written, for showing to a person or a model.

    anchors() below stems these for matching. A prompt that told the model to
    tie its line to "calif" and "incom" would be telling it to write badly.
    """
    out = set()
    for field in fields:
        for word in _words((context or {}).get(field)):
            if len(word) > 2:
                out.add(word)
    return out


def anchors(context, fields=CONTEXT_FIELDS):
    """The words this business is entitled to say because it supplied them.

    Only the business context counts. A word the model liked the sound of is
    not an anchor, which is the whole point: the test is whether the line is
    tied to THIS business's own stated facts.
    """
    out = set()
    for field in fields:
        for word in _words((context or {}).get(field)):
            if len(word) > 2:
                out.add(_stem(word))
    return out


def filler_in(text):
    low = ' ' + re.sub(r'\s+', ' ', str(text or '').lower()) + ' '
    return sorted({phrase for phrase in FILLER if phrase in low})


def check(text, context):
    """The two directives that are properties of the words, plus the filler.

    Returns what was found, not a grade. A line that fails is not rewritten and
    not hidden; it is shown with the reason, because the person writing the ad
    is the one who decides.
    """
    text = str(text or '')
    found = filler_in(text)
    has_number = bool(NUMBER.search(text))
    has_time = bool(TIME.search(text))
    has_contrast = bool(CONTRAST.search(text))
    said = {_stem(w): w for w in _words(text)}
    own = sorted(said[k] for k in set(said) & anchors(context, SPECIFIC_FIELDS))
    shared = sorted(said[k] for k in set(said) & anchors(context, GENERAL_FIELDS))
    tied = sorted(set(own) | set(shared))
    falsifiable = has_number or has_time or has_contrast
    # Owned by the name of the thing, the place, the buyer or the offer; or by
    # a shared word carrying a number or a contrast that makes it this
    # business's claim rather than the category's.
    ownable = (bool(own) or (bool(shared) and (has_number or has_contrast))) \
        and not found
    reasons = []
    if not falsifiable:
        reasons.append('Nothing here can be checked: no number, no timeframe '
                       'and no contrast, so there is nothing to hold it to.')
    if found:
        reasons.append('Filler any advertiser could run: '
                       + ', '.join('"%s"' % f for f in found) + '.')
    elif not ownable and shared and not own:
        reasons.append('This rests only on words every competitor in the same '
                       'auction also uses (' + ', '.join(shared[:4])
                       + '). Tie it to something this business named, or to a '
                       'number or a contrast.')
    elif not ownable:
        reasons.append('Nothing in this line comes from the business context, '
                       'so a competitor could paste it into their own ad.')
    return {'falsifiable': falsifiable, 'ownable': ownable,
            'anchors': own[:6], 'shared': shared[:6], 'filler': found,
            'signals': {'number': has_number, 'timeframe': has_time,
                        'contrast': has_contrast},
            'reasons': reasons,
            'note': 'Checked against the words. Whether a line can be '
                    'visualised is the model’s own answer beside it, not '
                    'a check.'}


def prompt(context):
    """The doctrine, as the instruction block the copy contract carries."""
    owned = ', '.join(sorted(supplied(context))[:24]) or 'nothing supplied'
    return (
        'COPYWRITING STANDARD. Every line you write is judged against four '
        'directives. The last three are mandatory every time:\n'
        '1. Can I visualise it. The reader should see something, not read an '
        'abstraction.\n'
        '2. Can I falsify it. The line must assert something that could be '
        'checked and found wrong. A number, a timeframe, or a contrast.\n'
        '3. Can nobody else say it. If a competitor could paste the line into '
        'their own ad unchanged, it is not written yet. Tie it to what THIS '
        'business supplied: ' + owned + '.\n'
        '4. Abstract enough to be interesting, concrete enough to match the '
        'intent behind the query it answers.\n'
        'Then six rules. Substitute the name of an attribute for a word with '
        'the same connotation and more life. Be precise and simple and catchy '
        'at once. Write with conviction and taste. Perfect it until nothing '
        'can be added or taken away. Know who you are talking to, what you are '
        'saying, and how you are saying it. Obey every character limit '
        'absolutely.\n'
        'Mechanisms that produce lines like this:\n'
        + '\n'.join('- ' + m for m in MECHANISMS) + '\n'
        'The shape to aim at:\n'
        + '\n'.join('- ' + e for e in EXEMPLARS) + '\n'
        'Never reuse or adapt a known brand’s existing line or slogan. '
        'Write this business’s own.\n'
        'Banned outright, because any advertiser in any industry could run '
        'them: ' + ', '.join(FILLER[:16]) + ', and anything like them.\n'
        'For every line also return "visualizable": true or false and '
        '"visual": one short phrase naming what the reader pictures. That is '
        'your claim about your own line and is shown as your claim.\n'
        'TWO variants of every component. Variant 1 and variant 2 must take '
        'different angles, not the same sentence reworded.')
