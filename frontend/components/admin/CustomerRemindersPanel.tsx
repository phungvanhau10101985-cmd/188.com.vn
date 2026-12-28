'use client';

import { useCallback, useEffect, useState } from 'react';
import { adminPromotionsAPI, type AdminReminderOverview } from '@/lib/admin-api';

const FLOW: Record<string, string> = { cart: 'Giỏ chưa đặt', deposit: 'Đơn chưa cọc' };
const VARIANT: Record<string, string> = {
  plain: 'Chỉ nhắc',
  offer: 'Tặng ưu đãi',
  wallet: 'Nhắc mã có sẵn',
  holdout: 'Nhóm đối chứng (không tặng)',
};

function stepLabel(step: number): string {
  return step === 9 ? 'Hỏi lại đơn cũ' : `Lần ${step}`;
}

function planLabel(key: string): string {
  const [flow, step, backlog] = key.split('_');
  return `${FLOW[flow] ?? flow} · ${stepLabel(Number(step))}${backlog ? ' (tồn đọng)' : ''}`;
}

export default function CustomerRemindersPanel() {
  const [data, setData] = useState<AdminReminderOverview | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      setData(await adminPromotionsAPI.getReminders(30));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Không tải được dữ liệu nhắc khách.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <div className="mt-8 bg-white rounded-xl border border-gray-200 p-6 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-lg font-bold text-gray-900">Nhắc giỏ hàng và nhắc cọc</h2>
        <div className="flex items-center gap-3">
          {data ? (
            <span
              className={`rounded-full px-3 py-1 text-xs font-semibold ${
                data.preview.enabled ? 'bg-emerald-100 text-emerald-800' : 'bg-gray-100 text-gray-700'
              }`}
            >
              {data.preview.enabled ? 'Đang bật' : 'Đang tắt'}
            </span>
          ) : null}
          <button
            type="button"
            onClick={() => void load()}
            disabled={loading}
            className="px-3 py-1.5 rounded-lg border border-gray-200 text-sm hover:bg-gray-50 disabled:opacity-50"
          >
            {loading ? 'Đang tải...' : 'Tải lại'}
          </button>
        </div>
      </div>
      <p className="text-sm text-gray-600">
        Giỏ hàng: nhắc sau 3 giờ, tặng mã CARTSAVE188 sau 24 giờ, báo mã sắp hết hạn. Đơn chưa cọc: nhắc sau 1 giờ,
        ưu đãi DEPOSIT10 sau 24 giờ, nhắc cuối trước khi hết hạn. Sửa phần trăm và mức tối đa ở hai mã này phía trên.
      </p>
      {error ? <p className="text-sm text-red-600">{error}</p> : null}

      {data ? (
        <>
          <div>
            <h3 className="text-sm font-semibold text-gray-800">Đang đến lượt nhắc: {data.preview.planned} khách</h3>
            <ul className="mt-1 text-sm text-gray-600 space-y-0.5">
              {Object.entries(data.preview.counts).map(([key, count]) => (
                <li key={key}>
                  {planLabel(key)}: <strong>{count}</strong>
                </li>
              ))}
            </ul>
          </div>
          <div>
            <h3 className="text-sm font-semibold text-gray-800">Kết quả {data.days} ngày qua</h3>
            {data.stats.length === 0 ? (
              <p className="mt-1 text-sm text-gray-500">Chưa gửi email nào.</p>
            ) : (
              <div className="mt-2 overflow-x-auto">
                <table className="min-w-full text-sm">
                  <thead>
                    <tr className="border-b text-left text-gray-500">
                      <th className="py-2 pr-4">Luồng</th>
                      <th className="py-2 pr-4">Lần</th>
                      <th className="py-2 pr-4">Nhóm</th>
                      <th className="py-2 pr-4 text-right">Đã gửi</th>
                      <th className="py-2 pr-4 text-right">Đặt/cọc trong 3 ngày</th>
                      <th className="py-2 text-right">Tỷ lệ</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.stats.map((row) => (
                      <tr key={`${row.flow}-${row.step}-${row.variant}`} className="border-b border-gray-50">
                        <td className="py-2 pr-4">{FLOW[row.flow] ?? row.flow}</td>
                        <td className="py-2 pr-4">{stepLabel(row.step)}</td>
                        <td className="py-2 pr-4">{VARIANT[row.variant] ?? row.variant}</td>
                        <td className="py-2 pr-4 text-right tabular-nums">{row.sent}</td>
                        <td className="py-2 pr-4 text-right tabular-nums">{row.converted}</td>
                        <td className="py-2 text-right tabular-nums">{row.rate}%</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </>
      ) : null}
    </div>
  );
}
