"""B19: tests needing a requirements.txt dependency skip clearly
(with the install step in the reason) instead of failing when the
dependency is not installed in the test interpreter."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import optional_deps as od


class OptionalDepsTests(unittest.TestCase):
    def test_missing_dep_reason_names_install_step(self):
        reason = od.missing_reason('definitely_not_a_real_module_xyz')
        self.assertIn('definitely_not_a_real_module_xyz', reason)
        self.assertIn('install requirements.txt', reason)

    def test_present_dep_has_no_missing_reason(self):
        self.assertIsNone(od.missing_reason('json'))

    def test_requires_skips_only_when_missing(self):
        @od.requires('definitely_not_a_real_module_xyz')
        class Missing(unittest.TestCase):
            def test_never_runs(self):
                self.fail('must be skipped')

        @od.requires('json')
        class Present(unittest.TestCase):
            def test_runs(self):
                pass

        missing = unittest.defaultTestLoader.loadTestsFromTestCase(Missing)
        result = unittest.TestResult()
        missing.run(result)
        self.assertEqual(len(result.skipped), 1)
        self.assertIn('install requirements.txt', result.skipped[0][1])

        present = unittest.defaultTestLoader.loadTestsFromTestCase(Present)
        result = unittest.TestResult()
        present.run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(result.skipped, [])
        self.assertTrue(result.wasSuccessful())

    def test_requires_any_missing_of_several_skips(self):
        reason = od.missing_reason('json', 'definitely_not_a_real_module_xyz')
        self.assertIn('definitely_not_a_real_module_xyz', reason)


if __name__ == '__main__':
    unittest.main()
