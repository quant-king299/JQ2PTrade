import unittest
from code_converter.converters.jq_pandas_index import repair_history_positions

class HistoryIndexTests(unittest.TestCase):
    def test_dataframe(self):
        src="def f():\n    v = attribute_history('a',7,'1d',('volume',))\n    return v['volume'][-1]\n"
        out,n=repair_history_positions(src)
        self.assertEqual(n,1)
        self.assertIn("v['volume'].iloc[-1]",out)
        self.assertEqual(repair_history_positions(out)[1],0)

    def test_arrays_and_unknowns_unchanged(self):
        for suffix in (', df=False', ', df=flag', ', True, False, False'):
            src="def f():\n    v = attribute_history('a',7,'1d',['close']%s)\n    return v['close'][-1]\n"%suffix
            self.assertEqual(repair_history_positions(src),(src,0))
        for expr in ("x[-1]", "d['volume'][-1]", "v['volume'][0]", "v['other'][-1]"):
            src="def f():\n    v = attribute_history('a',7,'1d',['volume'])\n    return %s\n"%expr
            self.assertEqual(repair_history_positions(src),(src,0))

    def test_reassignment(self):
        src="def f():\n    v=attribute_history('a',7,'1d',['volume'])\n    v={'volume':[1]}\n    return v['volume'][-1]\n"
        self.assertEqual(repair_history_positions(src),(src,0))

if __name__=='__main__': unittest.main()
