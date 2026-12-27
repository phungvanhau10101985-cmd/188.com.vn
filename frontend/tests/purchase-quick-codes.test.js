const fs = require('fs');
const path = require('path');
const ts = require('typescript');

const source = fs.readFileSync(path.join(__dirname, '..', 'lib', 'purchase-quick-codes.ts'), 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText;
const mod = { exports: {} };
new Function('module', 'exports', 'require', compiled)(mod, mod.exports, require);
const {
  TYPED_CONFIRM_PHRASE,
  getCodeFieldConfirmPrompt,
  getQuickCodeConfirmPrompt,
  getQuickCodeConflict,
  getVietnamChinaFlowStageLabel,
  isChinaSourceUrl,
  isTypedConfirmationValid,
  isVietnamOrder,
  orderHasChinaSignals,
} = mod.exports;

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

  test('đơn Kho VN không bấm được Đã đặt / Về kho / Chưa đặt, vẫn bấm được Hết hàng / Đóng hàng / Đã gửi', () => {
    const vn = { fulfillment_source: 'vietnam' };
    expect(isVietnamOrder(vn)).toBe(true);
    expect(isVietnamOrder({ fulfillment_source: 'china' })).toBe(false);

    for (const s of ['need_purchase', 'purchased', 'no_tracking', 'waiting_arrival', 'ready_to_ship']) {
      expect(check(vn, {}, [stage(s)])).toMatch(/Kho VN/);
      expect(getVietnamChinaFlowStageLabel(vn, [stage(s)], false)).toBe(s);
    }
    expect(check(vn, {}, [], true)).toMatch(/Kho VN/);
    expect(getVietnamChinaFlowStageLabel(vn, [], true)).toBe('Chưa đặt');

    expect(check(vn, {}, [stage('out_of_stock')])).toBeNull();
    expect(check(vn, {}, [stage('shipped')])).toBeNull();
    expect(check(vn, {}, [PACK])).toBeNull();
    expect(check(vn, {}, [CONFIRMED])).toBeNull();
    expect(getVietnamChinaFlowStageLabel(vn, [PACK], false)).toBeNull();
  });

  test('nhận diện link TQ / shop TQ trên đơn', () => {
    expect(isChinaSourceUrl('https://detail.1688.com/offer/910266490683.html')).toBe(true);
    expect(isChinaSourceUrl('https://item.taobao.com/item.htm?id=123')).toBe(true);
    expect(isChinaSourceUrl('https://188.com.vn/products/ao')).toBe(false);
    expect(
      orderHasChinaSignals({ items: [{ product_url: 'https://detail.1688.com/offer/1.html', shop_name_chinese: null }] }),
    ).toBe(true);
    expect(orderHasChinaSignals({ items: [{ product_url: null, shop_name_chinese: '东莞市千晓服饰有限公司' }] })).toBe(
      true,
    );
    expect(orderHasChinaSignals({ items: [{ product_url: null, shop_name_chinese: '' }] })).toBe(false);
  });
});

describe('popup xác nhận nhập chữ «xác nhận» khi sửa / gỡ / nhập lại trạng thái', () => {
  const confirm = (orderPatch, itemPatch, entries, reset = false, packing = false) => {
    const item = {
      purchase_status: null,
      packing_at: packing ? '2026-12-27T00:00:00Z' : null,
      purchased_at: null,
      received_at: null,
      tq_order_no: null,
      tq_tracking_no: null,
      ...itemPatch,
    };
    const order = { order_code: 'DH1', status: 'processing', admin_tags: [], items: [item], ...orderPatch };
    return getQuickCodeConfirmPrompt(order, item, entries, reset, packing);
  };

  test('kiểm tra chuỗi xác nhận hợp lệ', () => {
    expect(TYPED_CONFIRM_PHRASE).toBe('xác nhận');
    expect(isTypedConfirmationValid('xác nhận')).toBe(true);
    expect(isTypedConfirmationValid('  XÁC   NHẬN  ')).toBe(true);
    expect(isTypedConfirmationValid('xac nhan')).toBe(false);
    expect(isTypedConfirmationValid('xác')).toBe(false);
    expect(isTypedConfirmationValid('')).toBe(false);
  });

  test('đánh dấu mới / tiến tới bình thường không hiện popup', () => {
    expect(confirm({}, {}, [stage('purchased')])).toBeNull();
    expect(confirm({}, {}, [stage('out_of_stock')])).toBeNull();
    expect(confirm({}, {}, [stage('ready_to_ship')])).toBeNull();
    expect(confirm({}, { purchased_at: '2026-12-25T08:00:00Z' }, [stage('ready_to_ship')])).toBeNull();
    expect(confirm({}, { purchased_at: '2026-12-25', received_at: '2026-12-27' }, [PACK])).toBeNull();
    expect(confirm({}, { purchased_at: '2026-12-25', received_at: '2026-12-27' }, [stage('shipped')])).toBeNull();
    expect(confirm({}, {}, [CONFIRMED])).toBeNull();
  });

  test('gỡ về Chưa đặt (0) khi đã có trạng thái → bắt xác nhận & cảnh báo nhảy ngày đặt', () => {
    const p1 = confirm({}, { purchased_at: '2026-12-25T08:00:00Z' }, [], true);
    expect(p1).not.toBeNull();
    expect(p1.warning).toMatch(/ngày đặt/);

    const p2 = confirm({}, { purchase_status: 'out_of_stock' }, [], true);
    expect(p2).not.toBeNull();

    const p3 = confirm({}, { received_at: '2026-12-27' }, [stage('need_purchase')]);
    expect(p3).not.toBeNull();

    expect(confirm({}, {}, [], true)).toBeNull();
  });

  test('nhập lại số trạng thái / tag đã bấm hoặc lùi / đổi chéo trạng thái → bắt xác nhận', () => {
    expect(confirm({}, { purchased_at: '2026-12-25' }, [stage('purchased')])).not.toBeNull();
    expect(confirm({}, { purchased_at: '2026-12-25', received_at: '2026-12-27' }, [stage('purchased')])).not.toBeNull();
    expect(confirm({}, { purchased_at: '2026-12-25', received_at: '2026-12-27' }, [stage('ready_to_ship')])).not.toBeNull();
    expect(confirm({}, { purchased_at: '2026-12-25' }, [stage('out_of_stock')])).not.toBeNull();
    expect(confirm({}, { purchase_status: 'out_of_stock' }, [stage('purchased')])).not.toBeNull();
    expect(confirm({}, { purchase_status: 'out_of_stock' }, [stage('ready_to_ship')])).not.toBeNull();
    expect(confirm({}, { purchase_status: 'out_of_stock' }, [stage('out_of_stock')])).not.toBeNull();
    expect(confirm({}, { received_at: '2026-12-27' }, [PACK], false, true)).not.toBeNull();
    expect(confirm({ admin_tags: ['Đã xác nhận'] }, {}, [CONFIRMED])).not.toBeNull();
    expect(confirm({ status: 'shipping' }, {}, [stage('returned')])).not.toBeNull();
    expect(confirm({ status: 'shipping' }, {}, [stage('shipped')])).not.toBeNull();
  });

  test('sửa hoặc xoá Mã đơn TQ / Mã VC TQ đã có → bắt xác nhận; nhập mới vào ô trống → không hỏi', () => {
    expect(getCodeFieldConfirmPrompt('tq_order_no', '', '33170001')).toBeNull();
    expect(getCodeFieldConfirmPrompt('tq_order_no', '33170001', '33170001')).toBeNull();

    const delOrder = getCodeFieldConfirmPrompt('tq_order_no', '33170001', '');
    expect(delOrder).not.toBeNull();
    expect(delOrder.warning).toMatch(/ngày/);

    const editOrder = getCodeFieldConfirmPrompt('tq_order_no', '33170001', '33170002');
    expect(editOrder).not.toBeNull();
    expect(editOrder.title).toMatch(/sửa/);

    expect(getCodeFieldConfirmPrompt('tq_tracking_no', null, 'YT123')).toBeNull();
    expect(getCodeFieldConfirmPrompt('tq_tracking_no', 'YT123', '')).not.toBeNull();
    expect(getCodeFieldConfirmPrompt('tq_tracking_no', 'YT123', 'YT456')).not.toBeNull();
  });
});
