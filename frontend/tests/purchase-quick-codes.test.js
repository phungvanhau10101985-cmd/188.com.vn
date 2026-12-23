const fs = require('fs');
const path = require('path');
const ts = require('typescript');

const source = fs.readFileSync(path.join(__dirname, '..', 'lib', 'purchase-quick-codes.ts'), 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText;
const mod = { exports: {} };
new Function('module', 'exports', 'require', compiled)(mod, mod.exports, require);
const { getQuickCodeConflict } = mod.exports;

const stage = (s) => ({ kind: 'stage', stage: s, label: s });
const PACK = { kind: 'tag', tag: 'Đang đóng hàng', label: 'Đang đóng hàng' };
const CONFIRMED = { kind: 'tag', tag: 'Đã xác nhận', label: 'Đã xác nhận' };
const check = (orderPatch, itemPatch, entries, reset = false) => {
  const item = { purchase_status: null, packing_at: null, ...itemPatch };
  const order = { order_code: 'DH1', status: 'processing', items: [item], ...orderPatch };
  return getQuickCodeConflict(order, item, entries, reset);
};

describe('chặn gõ mã số chồng chéo', () => {
  test.each([{ status: 'shipping' }, { shipped_at: '2026-12-23' }, { tracking_number: 'H23122601' }])(
    'đơn đã gửi %p: chỉ còn hoàn và tag ghi chú',
    (sent) => {
      for (const s of ['need_purchase', 'purchased', 'ready_to_ship', 'out_of_stock']) {
        expect(check(sent, {}, [stage(s)])).toMatch(/đã gửi/);
      }
      expect(check(sent, {}, [PACK])).toMatch(/đã gửi/);
      expect(check(sent, {}, [], true)).toMatch(/đã gửi/);
      expect(check(sent, {}, [stage('returned')])).toBeNull();
      expect(check(sent, {}, [CONFIRMED])).toBeNull();
    },
  );

  test('đơn hoàn: không đóng hàng, vẫn đưa lại về kho được', () => {
    expect(check({ status: 'returned' }, {}, [PACK])).toMatch(/đã hoàn/);
    expect(check({ status: 'returned' }, {}, [stage('ready_to_ship')])).toBeNull();
  });

  test('đơn chưa gửi không gõ hoàn', () => {
    expect(check({}, {}, [stage('returned')])).toMatch(/chưa gửi/);
  });

  test('dòng hết hàng không đóng, không gửi', () => {
    const oos = { purchase_status: 'out_of_stock' };
    expect(check({}, oos, [PACK])).toMatch(/Hết hàng/);
    expect(check({}, oos, [stage('shipped')])).toMatch(/không còn sản phẩm/);
    expect(check({}, oos, [stage('purchased')])).toBeNull();
  });

  test('đang đóng hàng không lùi về đã đặt', () => {
    expect(check({}, { packing_at: 'x' }, [stage('purchased')])).toMatch(/gỡ/);
    expect(check({}, { packing_at: 'x' }, [stage('out_of_stock')])).toBeNull();
  });

  test('không gõ chung mã mâu thuẫn', () => {
    expect(check({}, {}, [stage('purchased'), stage('shipped')])).toMatch(/Không gõ chung/);
    expect(check({}, {}, [PACK, stage('out_of_stock')])).toMatch(/Không gõ chung/);
    expect(check({}, {}, [PACK], true)).toMatch(/Không gõ chung/);
    expect(check({}, {}, [stage('ready_to_ship'), PACK])).toBeNull();
  });

  test('luồng bình thường', () => {
    for (const s of ['need_purchase', 'purchased', 'ready_to_ship', 'shipped', 'out_of_stock']) {
      expect(check({}, {}, [stage(s)])).toBeNull();
    }
    expect(check({}, {}, [PACK])).toBeNull();
  });
});
