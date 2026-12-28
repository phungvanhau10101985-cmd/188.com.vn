const fs = require('fs');
const path = require('path');
const ts = require('typescript');

const source = fs.readFileSync(path.join(__dirname, '..', 'lib', 'order-discount-limits.ts'), 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText;
const mod = { exports: {} };
new Function('module', 'exports', compiled)(mod, mod.exports);
const { pickSingleOffer } = mod.exports;

// Cùng bộ số với backend/tests/test_customer_reminders.py::test_single_offer_and_cap
describe('pickSingleOffer', () => {
  test.each([
    [3000000, 0, 150000, 0, 180000, [0, 0, 180000]],
    [1000000, 0, 100000, 0, 60000, [100000, 0, 0]],
    [1000000, 0, 0, 100000, 60000, [0, 100000, 0]],
    [1000000, 100000, 90000, 0, 0, [50000, 0, 0]],
    [1000000, 200000, 80000, 0, 80000, [0, 0, 0]],
  ])('list=%d sale=%d', (list, sale, code, birthday, tier, expected) => {
    const r = pickSingleOffer(list, sale, code, birthday, tier);
    expect([r.welcome, r.birthday, r.loyalty]).toEqual(expected);
  });
});

// Giá trang sản phẩm (displayPrice − loyaltySavings) phải bằng giá ở giỏ hàng.
describe('applyCatalogStackedDiscount', () => {
  test.each([
    [1000000, 1000000, 10, 5, 100000, 0], // sinh nhật lợi hơn: không cộng thêm hạng
    [1000000, 1000000, 5, 12, 50000, 70000], // hạng lợi hơn: chỉ cộng phần chênh
    [1000000, 1000000, 0, 6, 0, 60000],
    [1000000, 900000, 10, 12, 50000, 0], // trần 15% đã hết
  ])('list=%d line=%d bday=%d tier=%d', (list, line, bday, tier, birthday, loyalty) => {
    const r = mod.exports.applyCatalogStackedDiscount({
      listPrice: list,
      afterLinePrograms: line,
      birthdayActive: bday > 0,
      birthdayPercent: bday,
      loyaltyPercent: tier,
    });
    expect([r.birthdaySavings, r.loyaltySavings]).toEqual([birthday, loyalty]);
    const cart = pickSingleOffer(list, list - line, 0, (line * bday) / 100, (line * tier) / 100);
    expect(r.displayPrice - r.loyaltySavings).toBe(line - cart.birthday - cart.loyalty);
  });
});
