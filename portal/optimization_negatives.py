"""Negative keyword proposals, grounded in evidence rather than in a model's word.

Round 74 (Jefe: "do not downgrade my product in any capacity"). Round 72 stopped
a model talking its way into a negative by allowing one only when the search term
was character for character something already typed into the business context.
That is safe and it is useless: the one term it would propose is the one already
written down.

Codex was right about the thing underneath it, and so was Jefe. A term sitting in
the business context negatives field is NOT a term excluded in Google Ads. Those
are two different places. September's business context is what a person told us
about the business. The account's negative keyword lists are what Google is
actually blocking. A term can be in the first and still be spending money in the
second, which is exactly the term worth proposing.

So a proposal is allowed here, and what makes it safe is not a narrow rule about
which terms qualify. It is that every part of the claim is checked against
something the account or the person actually said:

  the basis      an exact quote from a populated exclusion bearing context field
  the trigger    an exact span of the search term itself
  the negative   a contiguous run of words taken from the term, never invented
  the protection never a phrase the business named as valuable
  the blast      what else it would block, counted from the account's own report
  the state      whether Google is already blocking it, read from the account

None of that proves the model's semantic judgment is correct. It is not meant
to. It means a person reviewing the proposal can see what it rests on and what
it would cost, and no proposal is applied without them.
"""
import re

# The fields a person fills in to say what the business does not want. Absence
# from a description is not one of them: not mentioning a service has never
# meant refusing it, and a model reading silence as prohibition is the single
# easiest way for this tool to negate something profitable.
EXCLUSION_FIELDS = ('exclusions', 'negatives', 'bad_signals')

# The fields a person fills in to say what the business does want. Nothing in
# here can be negated, whatever the model concluded.
PROTECTED_FIELDS = ('high_value_keywords', 'good_signals')

MATCH_TYPES = ('EXACT', 'PHRASE')

# A one word phrase negative blocks every query containing that word anywhere.
# For a short or structural word that is most of the account. These are refused
# as phrase negatives rather than trusted to the model's judgment.
PHRASE_MIN_CHARS = 4
STOPWORDS = frozenset('''a an and are as at be but by for from how if in into is it
near no not of off on or our out over the this to up us via was what when where
which who why will with you your'''.split())


class ProposalRefused(ValueError):
    """A proposal that cannot be grounded, with the reason a person can act on."""


def tokens(value):
    """A query as Google compares it: lowercase words, punctuation dropped."""
    return re.findall(r"[a-z0-9']+", str(value or '').casefold())


def _contains_run(haystack, needle):
    """Does this token run appear contiguously, in order, inside that one."""
    if not needle or len(needle) > len(haystack):
        return False
    return any(haystack[i:i + len(needle)] == needle
               for i in range(len(haystack) - len(needle) + 1))


def _entries(value):
    """One context field, split the way a person writes a list into a box."""
    return [x.strip() for x in re.split(r'[\n;,]', str(value or '')) if x.strip()]


def basis(response, context):
    """The exclusion quotes a populated field a person filled in to exclude.

    The quote is checked against the field's real value, so a model cannot
    paraphrase an exclusion into existence or cite a field that is empty.
    """
    field = response.get('exclusion_basis_field')
    if field not in EXCLUSION_FIELDS:
        raise ProposalRefused(
            'An exclusion must name which business context field states it: '
            + ', '.join(EXCLUSION_FIELDS) + '.')
    value = context.get(field)
    if not value or not str(value).strip():
        raise ProposalRefused(
            f'The {field} field is empty, so nothing in it can exclude '
            'anything. Absence from a description is not an exclusion.')
    quote = response.get('exclusion_basis')
    if not isinstance(quote, str) or not quote.strip():
        raise ProposalRefused('An exclusion must quote the text that states it.')
    if quote.strip().casefold() not in str(value).casefold():
        raise ProposalRefused(
            'That quote does not occur in the business context field it cites.')
    return {'field': field, 'quote': quote.strip()}


def trigger(response, term):
    """The conflicting part of the query, checked to be part of the query.

    Without this the reason and the query can drift apart: a model can explain
    a conflict in words that never appear in what the person typed.
    """
    value = response.get('trigger')
    if not isinstance(value, str) or not value.strip():
        raise ProposalRefused('An exclusion must name the part of the search '
                              'term that conflicts.')
    run, whole = tokens(value), tokens(term)
    if not run or not _contains_run(whole, run):
        raise ProposalRefused(
            'The named trigger is not part of the search term. A reason that '
            'quotes words the person never searched for is not evidence.')
    return ' '.join(run)


def _protected(run, context):
    """Is this exactly something the business named as valuable."""
    for field in PROTECTED_FIELDS:
        for entry in _entries(context.get(field)):
            if _contains_run(tokens(entry), run) or _contains_run(run, tokens(entry)):
                return field, entry
    return None


def proposal(response, term, context, trigger_run):
    """The negative itself: taken from the query, never invented.

    Google applies a negative to every future query, not to the one row a person
    is looking at. The three rules here are the ones that keep that blast from
    being a surprise.

    It has to be words out of this search term, so the account cannot be handed
    a negative for something nobody searched. It has to contain the trigger, so
    the negative and the reason are about the same thing. And a phrase negative
    cannot be one short or structural word, because "free" as a phrase negative
    blocks every query containing the word free.
    """
    value = response.get('proposed_negative')
    if not isinstance(value, dict):
        raise ProposalRefused('An exclusion must propose the negative itself.')
    match_type = str(value.get('match_type') or '').upper()
    if match_type not in MATCH_TYPES:
        raise ProposalRefused(
            'A proposed negative must be EXACT or PHRASE. Broad negatives are '
            'not proposed here: they block on words in any order and the effect '
            'cannot be shown from one row.')
    run, whole = tokens(value.get('text')), tokens(term)
    if not run:
        raise ProposalRefused('A proposed negative needs text.')
    if not _contains_run(whole, run):
        raise ProposalRefused(
            'A proposed negative must be words taken from this search term. '
            'This one is not in it, so its effect cannot be read from this row.')
    if not _contains_run(run, tokens(trigger_run)):
        raise ProposalRefused(
            'The proposed negative does not contain the trigger it is meant to '
            'block, so the negative and the reason are about different things.')
    if match_type == 'EXACT' and run != whole:
        raise ProposalRefused(
            'An exact negative blocks only the whole query, so it must be the '
            'whole search term. Use phrase to block part of it.')
    if match_type == 'PHRASE':
        weak = [t for t in run if len(t) < PHRASE_MIN_CHARS or t in STOPWORDS]
        if len(run) == 1 and weak:
            raise ProposalRefused(
                f'"{run[0]}" is too common to use as a phrase negative on its '
                'own; it would block every query containing that word.')
    guarded = _protected(run, context)
    if guarded:
        field, entry = guarded
        raise ProposalRefused(
            f'"{" ".join(run)}" overlaps "{entry}", which this account listed '
            f'under {field}. A phrase the business called valuable is not '
            'negated on a model\'s reading of one query.')
    return {'text': ' '.join(run), 'matchType': match_type,
            'derivedFrom': str(term)}


def blocks(negative, match_type, term):
    """Google's own negative matching, for the three types an account can hold.

    Negatives do not match close variants. Exact blocks the whole query, phrase
    blocks the words in order, broad blocks the words in any order.
    """
    run, whole = tokens(negative), tokens(term)
    if not run:
        return False
    kind = str(match_type or '').upper()
    if kind == 'EXACT':
        return run == whole
    if kind == 'PHRASE':
        return _contains_run(whole, run)
    if kind == 'BROAD':
        return all(t in whole for t in run)
    return False


def blast_radius(negative, cohort):
    """What else this negative would block, counted from the account's report.

    This is the check a media buyer does by hand before adding a negative, and
    it is the reason a proposal can be trusted enough to review. It is computed
    entirely from rows Google returned; the model contributes nothing to it.

    The cohort is one ad group's search terms for the window, so this is what
    the negative would have blocked over that window in that ad group. It is not
    an account wide figure and it does not predict the future, and the caller
    says so rather than letting the number imply either.
    """
    text, kind = negative['text'], negative['matchType']
    also, cost, conversions, clicks = [], 0.0, 0.0, 0
    for row in cohort or []:
        term = row.get('term')
        if term is None or not blocks(text, kind, term):
            continue
        also.append({'term': term, 'cost': row.get('cost'),
                     'clicks': row.get('clicks'),
                     'conversions': row.get('conversions')})
        value = row.get('cost')
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            cost += float(value)
        value = row.get('conversions')
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            conversions += float(value)
        value = row.get('clicks')
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            clicks += int(value)
    also.sort(key=lambda r: (-(r.get('cost') or 0), str(r.get('term'))))
    return {'termsBlocked': len(also), 'cost': round(cost, 2),
            'clicks': clicks, 'conversions': round(conversions, 4),
            'examples': also[:10],
            'scope': 'Counted in this ad group over the analysed window only. '
                     'A negative applies to every future query, so this is what '
                     'it would have blocked, not what it will block.'}


def account_state(term, negatives):
    """Whether Google is already blocking this query, read from the account.

    Three answers, and the third one matters. `negatives` is None when a read
    failed, and an unavailable read is not an empty one: reporting "nothing is
    blocking this" because a query errored is how a person is told to add a
    negative that is already there.
    """
    if negatives is None:
        return {'state': 'unknown',
                'note': 'The account\'s negative keywords could not be read, so '
                        'whether Google is already blocking this query is not '
                        'known. It is not known to be unblocked.'}
    hits = [n for n in negatives
            if blocks(n.get('text'), n.get('matchType'), term)]
    if hits:
        return {'state': 'already_blocked', 'blockedBy': hits[:5],
                'note': 'Google is already blocking this query, so the proposal '
                        'would change nothing. It served during the analysed '
                        'window, so the negative was added after that window or '
                        'does not apply to every campaign in it.'}
    return {'state': 'not_blocked',
            'note': 'No negative keyword on this ad group, its campaign or its '
                    'attached lists blocks this query today.'}
