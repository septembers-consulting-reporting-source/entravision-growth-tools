"""Round 74. The three corrections, each written as a reproduction first.

Jefe: "Do not downgrade my product in any capacity ... if something doesn't work
you figure out how to make it work not take the easy way out and downgrade it."

Codex was right on the point underneath it, and so was I wrong: a term written
into the business context negatives field is not a term excluded in Google Ads.
Round 72 treated those as the same thing, which made the only proposable term
the one already written down. These tests hold the replacement in place.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'portal'))
import optimization_engine as engine          # noqa: E402
import optimization_negatives as negatives    # noqa: E402

CONTEXT = dict(
    company='Example Nonprofit', industry='Nonprofit', location='California',
    customer='Income eligible household', conversion_goal='Qualified signup',
    business_model='Subsidized internet service',
    exclusions='We do not sell phones or phone plans',
    negatives='refurbished laptops',
    high_value_keywords='low cost internet, free internet near me',
    good_signals='', bad_signals='', approved_claims='',
    target_cpa=None, max_cpc=None, min_cvr=None)
HELD = {'version': 7, 'context': dict(CONTEXT)}
SOURCE = {'account': '2400847791', 'start': '2026-08-15', 'end': '2026-09-13',
          'timezone': 'America/Los_Angeles'}
COHORT = [
    {'term': 'cheap phones for seniors', 'cost': 42.10, 'clicks': 9, 'conversions': 0},
    {'term': 'phones with free internet', 'cost': 18.00, 'clicks': 4, 'conversions': 1},
    {'term': 'free internet near me', 'cost': 5.00, 'clicks': 2, 'conversions': 3},
]


def row(term='cheap phones for seniors', **over):
    base = next((dict(r) for r in COHORT if r['term'] == term),
                {'term': term, 'cost': 1.0, 'clicks': 1, 'conversions': 0})
    base.update(id='g:' + term, cohort=COHORT, account_negatives=[])
    base.update(over)
    return base


def model(**over):
    def answer(system, inputs):
        term = inputs['evidence']['row']['term']
        reply = {'fit': 'excluded', 'intent': 'shopping for a handset',
                 'why': 'The account states it does not sell phones.',
                 'context_fields': ['exclusions'], 'evidence_ids': ['row'],
                 'evidence_quotes': [{'id': 'row', 'quote': term}],
                 'exclusion_basis_field': 'exclusions',
                 'exclusion_basis': 'We do not sell phones',
                 'trigger': 'phones',
                 'proposed_negative': {'text': 'phones', 'match_type': 'PHRASE'}}
        reply.update(over)
        return reply
    return answer


def only(result):
    return result['results'][0]


class QuoteVerification(unittest.TestCase):
    """Round 72 checked the quote against json.dumps of the evidence, so the
    serialisation's own furniture satisfied it."""

    def test_a_field_name_is_not_a_quote(self):
        # REPRODUCTION: 'conversions' is a key in the row, never something the
        # account said. It passed in round 72.
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE,
                                  model(evidence_quotes=[{'id': 'row',
                                                          'quote': 'conversions'}])))
        self.assertEqual(out['state'], 'failed')
        self.assertIn('field name', out['error'])

    def test_json_punctuation_is_not_a_quote(self):
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE,
                                  model(evidence_quotes=[{'id': 'row',
                                                          'quote': '"cost"'}])))
        self.assertEqual(out['state'], 'failed')

    def test_the_search_term_itself_is_a_quote(self):
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE, model()))
        self.assertEqual(out['state'], 'complete')

    def test_a_short_whole_value_still_quotes(self):
        """A two letter query is still what the person typed."""
        out = only(engine.analyze('search_terms', HELD, [row('tv')], SOURCE,
                                  model(trigger='tv',
                                        proposed_negative={'text': 'tv',
                                                           'match_type': 'EXACT'},
                                        evidence_quotes=[{'id': 'row',
                                                          'quote': 'tv'}])))
        self.assertEqual(out['state'], 'complete')


class FailedRunState(unittest.TestCase):
    """A run in which nothing succeeded reported 'partial' and reached the
    caller as a success."""

    def test_no_row_complete_is_a_failed_run(self):
        out = engine.analyze('search_terms', HELD, [row()], SOURCE,
                             lambda *a: {'fit': 'nonsense'})
        self.assertEqual(out['state'], 'failed')

    def test_some_rows_complete_is_still_partial(self):
        calls = []

        def flaky(system, inputs):
            calls.append(1)
            return {'fit': 'nonsense'} if len(calls) == 2 else model()(system, inputs)

        out = engine.analyze('search_terms', HELD, [row(), row(), row()],
                             SOURCE, flaky)
        self.assertEqual(out['state'], 'partial')
        self.assertEqual([r['state'] for r in out['results']],
                         ['complete', 'failed', 'complete'])


class TheProposalIsGrounded(unittest.TestCase):
    """The product keeps proposing negatives. What is checked is the grounding,
    not whether the term was already written down somewhere."""

    def test_a_term_nobody_listed_can_still_be_proposed(self):
        # This is the case round 72 could not reach at all: the term is not in
        # the business context negatives field, and it is exactly the term
        # worth proposing.
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE, model()))
        self.assertEqual(out['fit'], 'excluded')
        self.assertEqual(out['recommendation'], 'Propose negative')
        self.assertEqual(out['negativeProposal']['negative']['text'], 'phones')
        self.assertEqual(out['negativeProposal']['negative']['matchType'], 'PHRASE')

    def test_the_basis_must_be_quoted_from_a_real_field(self):
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE,
                                  model(exclusion_basis='we refuse all handsets')))
        self.assertEqual(out['fit'], 'uncertain')
        self.assertIn('does not occur', out['exclusion_check'])
        self.assertNotIn('negativeProposal', out)

    def test_an_empty_field_excludes_nothing(self):
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE,
                                  model(exclusion_basis_field='bad_signals',
                                        exclusion_basis='anything')))
        self.assertEqual(out['fit'], 'uncertain')
        self.assertIn('empty', out['exclusion_check'])

    def test_the_trigger_must_be_in_the_search_term(self):
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE,
                                  model(trigger='handsets')))
        self.assertEqual(out['fit'], 'uncertain')
        self.assertIn('not part of the search term', out['exclusion_check'])

    def test_the_negative_cannot_be_invented(self):
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE,
                                  model(proposed_negative={'text': 'handsets',
                                                           'match_type': 'PHRASE'})))
        self.assertEqual(out['fit'], 'uncertain')
        self.assertIn('taken from this search term', out['exclusion_check'])

    def test_a_valuable_phrase_is_never_negated(self):
        """'free internet near me' is in high_value_keywords."""
        out = only(engine.analyze('search_terms', HELD,
                                  [row('phones with free internet')], SOURCE,
                                  model(trigger='free internet',
                                        proposed_negative={'text': 'free internet',
                                                           'match_type': 'PHRASE'},
                                        evidence_quotes=[{'id': 'row',
                                                          'quote': 'free internet'}])))
        self.assertEqual(out['fit'], 'uncertain')
        self.assertIn('high_value_keywords', out['exclusion_check'])

    def test_a_bare_common_word_is_refused_as_a_phrase(self):
        out = only(engine.analyze('search_terms', HELD, [row('phones for me')],
                                  SOURCE,
                                  model(trigger='for',
                                        proposed_negative={'text': 'for',
                                                           'match_type': 'PHRASE'},
                                        evidence_quotes=[{'id': 'row',
                                                          'quote': 'phones for me'}])))
        self.assertEqual(out['fit'], 'uncertain')
        self.assertIn('too common', out['exclusion_check'])

    def test_exact_must_be_the_whole_query(self):
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE,
                                  model(proposed_negative={'text': 'phones',
                                                           'match_type': 'EXACT'})))
        self.assertEqual(out['fit'], 'uncertain')
        self.assertIn('whole search term', out['exclusion_check'])

    def test_broad_is_not_proposed(self):
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE,
                                  model(proposed_negative={'text': 'phones',
                                                           'match_type': 'BROAD'})))
        self.assertEqual(out['fit'], 'uncertain')
        self.assertIn('EXACT or PHRASE', out['exclusion_check'])

    def test_nothing_is_ever_applied(self):
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE, model()))
        self.assertTrue(out['negativeProposal']['requiresApproval'])
        self.assertFalse(out['negativeProposal']['applied'])


class TheBlastRadiusIsCounted(unittest.TestCase):
    """The check a media buyer does by hand, computed from Google's own rows."""

    def test_it_counts_the_other_terms_the_negative_would_block(self):
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE, model()))
        blast = out['negativeProposal']['blastRadius']
        # 'phones' as a phrase blocks two of the three cohort rows, and one of
        # them converted. That is the fact that stops a bad negative.
        self.assertEqual(blast['termsBlocked'], 2)
        self.assertEqual(blast['cost'], 60.10)
        self.assertEqual(blast['conversions'], 1.0)
        self.assertIn('phones with free internet',
                      [e['term'] for e in blast['examples']])

    def test_the_model_contributes_nothing_to_it(self):
        """Counted from rows, so a model that lies about the effect cannot
        change the figure."""
        out = only(engine.analyze('search_terms', HELD, [row()], SOURCE,
                                  model(blastRadius={'termsBlocked': 0})))
        self.assertEqual(out['negativeProposal']['blastRadius']['termsBlocked'], 2)


class TheAccountIsAskedWhatIsBlocked(unittest.TestCase):
    """The business context is not the account."""

    def test_a_failed_negatives_read_is_unknown_not_unblocked(self):
        out = only(engine.analyze('search_terms', HELD,
                                  [row(account_negatives=None)], SOURCE, model()))
        state = out['negativeProposal']['accountState']
        self.assertEqual(state['state'], 'unknown')
        self.assertIn('not known to be unblocked', state['note'])

    def test_an_existing_negative_is_reported_rather_than_repeated(self):
        held = [{'text': 'phones', 'matchType': 'PHRASE', 'level': 'campaign'}]
        out = only(engine.analyze('search_terms', HELD,
                                  [row(account_negatives=held)], SOURCE, model()))
        self.assertEqual(out['negativeProposal']['accountState']['state'],
                         'already_blocked')

    def test_a_term_in_business_context_is_not_a_term_google_blocks(self):
        """The correction. 'refurbished laptops' is in the context negatives
        field and nothing in the account blocks it."""
        out = only(engine.analyze('search_terms', HELD,
                                  [row('refurbished laptops', account_negatives=[])],
                                  SOURCE,
                                  model(exclusion_basis_field='negatives',
                                        exclusion_basis='refurbished laptops',
                                        trigger='refurbished laptops',
                                        proposed_negative={'text': 'refurbished laptops',
                                                           'match_type': 'EXACT'},
                                        evidence_quotes=[{'id': 'row',
                                                          'quote': 'refurbished laptops'}])))
        self.assertEqual(out['fit'], 'excluded')
        self.assertEqual(out['negativeProposal']['accountState']['state'],
                         'not_blocked')


class GoogleNegativeMatching(unittest.TestCase):
    def test_exact_blocks_only_the_whole_query(self):
        self.assertTrue(negatives.blocks('cheap phones', 'EXACT', 'Cheap Phones'))
        self.assertFalse(negatives.blocks('phones', 'EXACT', 'cheap phones'))

    def test_phrase_blocks_the_words_in_order(self):
        self.assertTrue(negatives.blocks('cheap phones', 'PHRASE',
                                         'buy cheap phones online'))
        self.assertFalse(negatives.blocks('cheap phones', 'PHRASE',
                                          'phones that are cheap'))

    def test_broad_blocks_the_words_in_any_order(self):
        self.assertTrue(negatives.blocks('cheap phones', 'BROAD',
                                         'phones that are cheap'))


if __name__ == '__main__':
    unittest.main()
