import hashlib, json, os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import support_agent as sa

def make_rows(n, tamper_seq=None):
    rows, prev = [], sa.GENESIS
    for seq in range(1, n + 1):
        payload = {'quantity': 1, 'price': 10}
        body = {'namespace': 'paper_v2', 'seq': seq, 'correlation_id': f'c{seq}',
                'decision_type': 'ENTRY', 'strategy': 'S1', 'symbol': 'ABC',
                'signal_id': None, 'cause': 'x', 'rule': 'r',
                'execution_path': 'paper', 'source_at': '2027-01-01T09:16:00+05:30',
                'recorded_at': '2027-01-01T09:16:01+05:30', 'payload': payload}
        entry = hashlib.sha256((prev + '\n' + sa._stable_json(body)).encode()).hexdigest()
        rows.append({'namespace': 'paper_v2', 'seq': seq, 'correlation_id': f'c{seq}',
                     'decision_type': 'ENTRY', 'strategy': 'S1', 'symbol': 'ABC',
                     'signal_id': None, 'cause': 'x', 'rule': 'r',
                     'execution_path': 'paper', 'source_at': body['source_at'],
                     'recorded_at': body['recorded_at'],
                     'payload_json': json.dumps(payload),
                     'prev_hash': prev,
                     'entry_hash': 'bad' if seq == tamper_seq else entry})
        prev = rows[-1]['entry_hash']
    return rows

class FakeReader:
    def __init__(self, rows): self.rows, self.calls = rows, []
    def query(self, sql, args=()):
        self.calls.append((sql, args))
        assert 'LIMIT ?' in sql, sql
        _, after, limit = args
        return [r for r in self.rows if r['seq'] > after][:limit]

class PagedChainTests(unittest.TestCase):
    def test_pages_bounded_and_same_failures(self):
        rows = make_rows(23, tamper_seq=17)
        reader = FakeReader(rows)
        fails, last, _ = sa.paged_decision_chain_failures(reader, 'paper_v2', page_rows=5)
        self.assertEqual(last, 23)
        self.assertEqual([f['seq'] for f in fails],
                         [f['seq'] for f in sa.verify_decision_reconstruction(rows)])
        self.assertTrue(all(a[2] == 5 for _, a in reader.calls))
        self.assertEqual(len(reader.calls), 5)
    def test_exact_page_multiple_and_empty(self):
        reader = FakeReader(make_rows(10))
        fails, last, _ = sa.paged_decision_chain_failures(reader, 'paper_v2', page_rows=5)
        self.assertEqual((fails, last), ([], 10))
        fails, last, prev = sa.paged_decision_chain_failures(FakeReader([]), 'paper_v2')
        self.assertEqual((fails, last, prev), ([], 0, sa.GENESIS))
    def test_invalid_page_rows_fail_closed(self):
        with self.assertRaises(ValueError):
            sa.paged_decision_chain_failures(FakeReader([]), 'paper_v2', page_rows=0)
    def test_no_unbounded_decision_load_left(self):
        src = open(os.path.join(os.path.dirname(__file__), '..', 'support_agent.py')).read()
        self.assertNotIn("SELECT * FROM paper_decisions WHERE namespace=? ORDER BY seq'", src)
        self.assertNotIn("SELECT * FROM support_findings WHERE namespace=? ORDER BY rowid'", src)

if __name__ == '__main__':
    unittest.main()
