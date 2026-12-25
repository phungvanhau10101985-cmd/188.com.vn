/**
 * Rút gọn chuỗi theo số từ (mặc định 3 từ) cho cột tên sản phẩm trên bảng đặt & gửi.
 * Nếu nhiều hơn `maxWords` từ thì giữ đúng `maxWords` từ đầu và thêm dấu `…`.
 */
export function truncateWords(
  text: string | null | undefined,
  maxWords = 3,
): { display: string; full: string; truncated: boolean } {
  const full = (text || '').trim().replace(/\s+/g, ' ');
  if (!full) {
    return { display: '', full: '', truncated: false };
  }
  const limit = Math.max(1, Math.floor(maxWords));
  const words = full.split(' ');
  if (words.length <= limit) {
    return { display: full, full, truncated: false };
  }
  const head = words
    .slice(0, limit)
    .join(' ')
    .replace(/[,;:\-–—]+$/, '')
    .trim();
  return {
    display: `${head || words.slice(0, limit).join(' ')}…`,
    full,
    truncated: true,
  };
}
