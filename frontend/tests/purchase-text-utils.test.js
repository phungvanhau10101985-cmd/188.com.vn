const fs = require('fs');
const path = require('path');
const ts = require('typescript');

const source = fs.readFileSync(path.join(__dirname, '..', 'lib', 'purchase-text-utils.ts'), 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText;
const mod = { exports: {} };
new Function('module', 'exports', 'require', compiled)(mod, mod.exports, require);
const { truncateWords } = mod.exports;

describe('truncateWords', () => {
  test('rút gọn đúng 3 từ đầu và ẩn phần còn lại', () => {
    const res = truncateWords('Áo khoác phao nam dáng ngắn nhẹ cổ ve áo', 3);
    expect(res).toEqual({
      display: 'Áo khoác phao…',
      full: 'Áo khoác phao nam dáng ngắn nhẹ cổ ve áo',
      truncated: true,
    });
  });

  test('giữ nguyên khi tên có tối đa 3 từ', () => {
    expect(truncateWords('Áo Len Nam', 3)).toEqual({
      display: 'Áo Len Nam',
      full: 'Áo Len Nam',
      truncated: false,
    });
    expect(truncateWords('Ví da', 3)).toEqual({
      display: 'Ví da',
      full: 'Ví da',
      truncated: false,
    });
  });

  test('chuẩn hoá khoảng trắng thừa và dấu câu dính cuối từ thứ 3', () => {
    expect(truncateWords('  Áo   khoác,  nam — cao cấp  ', 3)).toEqual({
      display: 'Áo khoác, nam…',
      full: 'Áo khoác, nam — cao cấp',
      truncated: true,
    });
    expect(truncateWords('Quần jean nữ, dáng suông đẹp', 3)).toEqual({
      display: 'Quần jean nữ…',
      full: 'Quần jean nữ, dáng suông đẹp',
      truncated: true,
    });
  });

  test('xử lý chuỗi rỗng / null / undefined', () => {
    expect(truncateWords('', 3)).toEqual({ display: '', full: '', truncated: false });
    expect(truncateWords('   ', 3)).toEqual({ display: '', full: '', truncated: false });
    expect(truncateWords(null, 3)).toEqual({ display: '', full: '', truncated: false });
    expect(truncateWords(undefined, 3)).toEqual({ display: '', full: '', truncated: false });
  });
});
