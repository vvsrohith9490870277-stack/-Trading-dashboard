import {readdirSync, readFileSync} from 'node:fs';
import {describe, it, expect} from 'vitest';

// Audit C3: no backtest or research figure is exposed without the
// survivorship warning. Every screen that shows historical figures must
// contain the word "survivorship", and so must the data files behind
// them. Removing the warning from any one file fails this test.
const SCREENS = [
  'src/App.jsx',
  'src/Beginner.jsx',
  'src/StrategyWorkspace.jsx',
  'src/portal/StrategyTester.jsx',
  'src/portal/PaperVsResearch.jsx',
  'src/portal/StrategyComparison.jsx',
  'src/portal/StockDetail.jsx',
  'src/portal/AdaptiveEngine.jsx',
];

function stockBacktestFiles(dir, out = []) {
  for (const entry of readdirSync(dir, {withFileTypes: true})) {
    const path = `${dir}/${entry.name}`;
    if (entry.isDirectory()) stockBacktestFiles(path, out);
    else if (entry.name.endsWith('.json')) out.push(path);
  }
  return out;
}

describe('survivorship disclosure (audit C3)', () => {
  it('every screen showing historical figures names survivorship', () => {
    for (const file of SCREENS) {
      const text = readFileSync(`${process.cwd()}/${file}`, 'utf8');
      expect(text.toLowerCase(), file).toContain('survivorship');
    }
  });

  it('the shared caveat string names survivorship', () => {
    const utils = readFileSync(`${process.cwd()}/src/utils.js`, 'utf8');
    expect(utils).toContain('survivorship-biased');
  });

  it('the historical export caveats name survivorship', () => {
    const history = JSON.parse(readFileSync(`${process.cwd()}/public/data/historical.json`, 'utf8'));
    expect(history.caveats.join(' ').toLowerCase()).toContain('survivorship');
  });

  it('every per-stock backtest file names survivorship in its caveats', () => {
    const files = stockBacktestFiles(`${process.cwd()}/public/data/stock-backtests`);
    expect(files.length).toBeGreaterThan(0);
    const missing = [];
    for (const file of files) {
      const data = JSON.parse(readFileSync(file, 'utf8'));
      const caveats = (data.caveats ?? []).join(' ').toLowerCase();
      if (!caveats.includes('survivorship')) missing.push(file);
    }
    expect(missing).toEqual([]);
  });
});
