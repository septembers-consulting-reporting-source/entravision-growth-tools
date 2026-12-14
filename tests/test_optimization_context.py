import importlib.util
from pathlib import Path
import unittest
spec = importlib.util.spec_from_file_location('context', Path(__file__).parents[1]/'portal/optimization_context.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

class ContextTests(unittest.TestCase):
    def test_missing_context_blocks(self):
        with self.assertRaises(ValueError):
            m.run_input('search_terms', {}, [{'term':'a'}], {})
    def test_thresholds(self):
        self.assertIsNone(m.clean({})['target_cpa'])
        for v in ('nan', -1, 5):
            with self.assertRaises(ValueError): m.clean({'min_cvr':v})
        self.assertEqual(m.clean({'min_cvr':.05})['min_cvr'],.05)
    def test_version_and_tool_boundaries(self):
        held={'context':{k:'Known' for k in m.REQUIRED},'version':1}
        source={'account':'test','start':'2026-01-01','end':'2026-01-07'}
        a=m.run_input('congruence',held,[{'id':'1'}],source)
        b=m.run_input('search_terms',held,[{'id':'1'}],source)
        self.assertNotEqual(a['input_hash'],b['input_hash'])
        held['version']=2
        self.assertNotEqual(a['input_hash'],m.run_input('congruence',held,[{'id':'1'}],source)['input_hash'])
    def test_render_escapes_context(self):
        out=m.render('demo',{'context':{'company':'</textarea><script>x</script>'}},'test')
        self.assertNotIn('<script>',out)
        self.assertIn('Business context',out)

if __name__ == '__main__': unittest.main()
