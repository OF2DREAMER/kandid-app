#!/usr/bin/env python3
"""Search input is normalized the same way on the frontend and the backend.

Runs the real ``performSearch()`` from app_core.js in a Node VM with a fake
DOM and records the endpoint it requests. No server, no database, no network.
"""

import json
import os
import subprocess
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

const src = fs.readFileSync(process.argv[2], 'utf8');
const out = { fatal: null, calls: [] };

const start = src.indexOf('async function performSearch(query, category) {');
const end = src.indexOf('window.performSearch = performSearch;', start);
if (start < 0 || end < 0) {
  out.fatal = 'performSearch block not found';
  process.stdout.write(JSON.stringify(out));
  process.exit(0);
}
const SEARCH = src.slice(start, end + 'window.performSearch = performSearch;'.length);

const sandbox = {
  state: { searchQuery: '', searchCategory: 'people', lastSearchResults: null, lastSearchResultsQuery: '' },
  console,
  _invalidatePendingSearch: () => 1,
  _searchShowView: () => {},
  loadSearchDiscovery: () => {},
  closeSearchActivitySheet: () => {},
  _searchRequestToken: 1,
  renderPeopleSearchResults: () => {},
  renderMomentsSearchResults: () => {},
  renderPlacesSearchResults: () => {},
  renderCommunitiesSearchResults: () => {},
  selectSearchCategory: () => {},
  saveRecentSearch: () => {},
  apiRequest: async (endpoint) => {
    out.calls.push(endpoint);
    return { success: true, people: [], moments: [], places: [], communities: [] };
  }
};
sandbox.window = sandbox;

vm.createContext(sandbox);
vm.runInContext(SEARCH, sandbox);

(async () => {
  const cases = ['@Salena', '  @  salena  ', 'Salena   Khan'];
  for (const q of cases) {
    sandbox.state.searchQuery = q;
    await sandbox.performSearch(q, 'people');
  }
  out.callsBeforeEmpty = out.calls.length;
  sandbox.state.searchQuery = '';
  await sandbox.performSearch('', 'people');
  await sandbox.performSearch(null, 'people');
  out.callsAfterEmpty = out.calls.length;
  process.stdout.write(JSON.stringify(out));
})().catch(e => {
  out.fatal = String(e && e.stack || e);
  process.stdout.write(JSON.stringify(out));
});
"""


class SearchQueryNormalizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kindid_search_norm_")
        js_path = os.path.join(cls._tmpdir, "harness.js")
        with open(js_path, "w", encoding="utf-8") as f:
            f.write(HARNESS)
        proc = subprocess.run(
            ["node", js_path, os.path.join(PROJECT_DIR, "app_core.js")],
            capture_output=True, text=True, timeout=120,
        )
        if proc.returncode != 0:
            raise AssertionError("node harness failed: %s\n%s" % (proc.stderr[-2000:], proc.stdout[-2000:]))
        cls.out = json.loads(proc.stdout.strip().splitlines()[-1])
        if cls.out.get("fatal"):
            raise AssertionError("harness fatal: %s" % cls.out["fatal"])

    def test_01_leading_at_is_stripped_and_case_folded(self):
        self.assertEqual(self.out["calls"][0], "/api/search?q=salena&type=all")

    def test_02_whitespace_and_at_are_stripped(self):
        self.assertEqual(self.out["calls"][1], "/api/search?q=salena&type=all")

    def test_03_internal_spaces_collapse(self):
        self.assertEqual(self.out["calls"][2], "/api/search?q=salena%20khan&type=all")

    def test_04_exactly_one_request_per_search(self):
        self.assertEqual(len(self.out["calls"]), 3, self.out["calls"])

    def test_05_empty_input_sends_no_request(self):
        self.assertEqual(self.out["callsBeforeEmpty"], 3)
        self.assertEqual(self.out["callsAfterEmpty"], 3,
                         "an empty or null query must not hit /api/search")


if __name__ == "__main__":
    unittest.main(verbosity=2)
