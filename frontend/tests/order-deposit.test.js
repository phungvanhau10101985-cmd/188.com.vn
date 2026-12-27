const fs = require('fs');
const path = require('path');
const ts = require('typescript');

const source = fs.readFileSync(path.join(__dirname, '..', 'lib', 'order-deposit.ts'), 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText;

const mockBusinessInfo = {
  DEPOSIT_MIN_VND: 100_000,
  DEPOSIT_PERCENT: 30,
  HIGH_UNIT_MIN_PERCENT: 30,
  HIGH_UNIT_PRICE_VND: 3_000_000,
};

const customRequire = (id) => {
  if (id === '@/lib/business-info') return mockBusinessInfo;
  return require(id);
};

const mod = { exports: {} };
new Function('module', 'exports', 'require', compiled)(mod, mod.exports, customRequire);
const { partialDepositAmount } = mod.exports;

describe('partialDepositAmount rounding parity with backend', () => {
  test.each([
    [828_000, 20, 100_000, 166_000],
    [595_840, 20, 100_000, 120_000],
    [400_000, 30, 100_000, 120_000],
    [200_000, 30, 100_000, 100_000],
    [80_500, 30, 100_000, 80_500],
    [2_999_999, 10, 100_000, 300_000],
    [0, 30, 100_000, 0],
  ])('goods=%i percent=%i min=%i -> %i', (goods, percent, minAmount, expected) => {
    expect(partialDepositAmount(goods, percent, minAmount)).toBe(expected);
  });
});
