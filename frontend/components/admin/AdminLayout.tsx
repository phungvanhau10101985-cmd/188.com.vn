'use client';

import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { useEffect, useMemo, useState, ReactNode } from 'react';
import {
  defaultAdminHomeFromState,
  getStoredAdminRole,
  getStoredAdminModules,
  isAdminNavLinkVisible,
  isAdminPathAllowedForState,
  isPrivilegedAdminRole,
} from '@/lib/admin-role';
import { ADMIN_NAV_GROUPS, type AdminNavGroup } from '@/lib/admin-nav-config';
import { clearAdminStepUp } from '@/lib/admin-step-up';
import { getStorefrontOrigin } from '@/lib/admin-origin';

function adminNavPathFromHref(href: string): string {
  return href.split('#')[0]?.split('?')[0] || href;
}

export default function AdminLayout({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [clearingCache, setClearingCache] = useState(false);
  const [cacheMessage, setCacheMessage] = useState<string | null>(null);
  const [hydrated, setHydrated] = useState(false);
  const [adminRole, setAdminRole] = useState<string | null>(null);
  const [adminModules, setAdminModules] = useState<string[] | null>(null);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    setAdminRole(getStoredAdminRole());
    setAdminModules(getStoredAdminModules());
    setHydrated(true);
  }, [pathname]);

  useEffect(() => {
    setSidebarOpen(false);
  }, [pathname]);

  useEffect(() => {
    if (!sidebarOpen) return;
    const prev = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = prev;
    };
  }, [sidebarOpen]);

  const visibleGroups = useMemo(() => {
    if (!hydrated) return [];
    const filterItem = (l: AdminNavGroup['items'][number]) =>
      isAdminNavLinkVisible(l, adminRole, adminModules);

    return ADMIN_NAV_GROUPS.map((g) => ({
      ...g,
      items: g.items.filter(filterItem),
    })).filter((g) => g.items.length > 0);
  }, [hydrated, adminRole, adminModules]);

  const showClearCacheButton = hydrated && (adminRole === null || isPrivilegedAdminRole(adminRole));

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const token = localStorage.getItem('admin_token');
    const isPublicAuthPath =
      pathname === '/admin/login' || pathname.startsWith('/admin/auth/handoff');
    if (!token && !isPublicAuthPath) {
      router.replace('/admin/login');
    }
  }, [pathname, router]);

  useEffect(() => {
    if (pathname === '/admin/login' || pathname.startsWith('/admin/auth/handoff')) return;
    const role = getStoredAdminRole();
    const mods = getStoredAdminModules();
    if (!isAdminPathAllowedForState(pathname, role, mods)) {
      const home = defaultAdminHomeFromState(role, mods);
      router.replace(home);
    }
  }, [pathname, router]);

  const handleLogout = () => {
    clearAdminStepUp();
    localStorage.removeItem('admin_token');
    localStorage.removeItem('admin_role');
    localStorage.removeItem('admin_modules');
    router.push('/admin/login');
  };

  const handleClearCache = async () => {
    setClearingCache(true);
    setCacheMessage(null);
    try {
      const token = typeof window !== 'undefined' ? localStorage.getItem('admin_token') : null;
      const res = await fetch('/admin/clear-cache', {
        method: 'POST',
        headers: token ? { Authorization: `Bearer ${token}` } : undefined,
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok && data.ok) {
        setCacheMessage('Đã xóa cache.');
      } else {
        setCacheMessage(data?.message || 'Lỗi xóa cache.');
      }
    } catch {
      setCacheMessage('Lỗi kết nối.');
    } finally {
      setClearingCache(false);
    }
  };

  const closeMobileNav = () => setSidebarOpen(false);

  const renderNavLinks = () =>
    visibleGroups.map((group) => (
      <div key={group.title} className="mb-4 last:mb-2">
        <p className="px-3 mb-1.5 text-[10px] font-semibold uppercase tracking-wider text-slate-500">
          {group.title}
        </p>
        <div className="space-y-0.5">
          {group.items.map(({ href, label }) => {
            const hrefPath = adminNavPathFromHref(href);
            const hrefPaths = visibleGroups.flatMap((g) =>
              g.items.map((item) => adminNavPathFromHref(item.href)),
            );
            const matches = pathname === hrefPath || pathname.startsWith(`${hrefPath}/`);
            const active =
              matches &&
              !hrefPaths.some(
                (other) =>
                  other !== hrefPath &&
                  other.length > hrefPath.length &&
                  (pathname === other || pathname.startsWith(`${other}/`)),
              );
            return (
              <Link
                key={href}
                href={href}
                onClick={closeMobileNav}
                className={`block rounded-lg px-3 py-2.5 text-sm transition-colors lg:py-2 ${
                  active
                    ? 'bg-slate-600 font-medium text-white'
                    : 'text-slate-300 hover:bg-slate-700 hover:text-white'
                }`}
              >
                {label}
              </Link>
            );
          })}
        </div>
      </div>
    ));

  const sidebarInner = (
    <>
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-slate-700 px-3 py-3 lg:px-4">
        <a
          href={`${getStorefrontOrigin()}/`}
          className="min-w-0 text-lg font-bold text-white truncate"
          title="Về trang chủ 188.com.vn"
        >
          188 Admin
        </a>
        <button
          type="button"
          className="rounded-lg p-2 text-slate-300 hover:bg-slate-700 hover:text-white lg:hidden"
          aria-label="Đóng menu"
          onClick={closeMobileNav}
        >
          <svg className="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" aria-hidden>
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
          </svg>
        </button>
      </div>
      <nav className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-2 py-3 pb-6 lg:py-2 lg:pb-8">
        {hydrated ? renderNavLinks() : <p className="px-3 py-2 text-sm text-slate-400">Đang tải menu...</p>}
      </nav>
      <div className="border-t border-slate-700 p-2 shrink-0 pb-[max(0.5rem,env(safe-area-inset-bottom))] space-y-1">
        <a
          href={`${getStorefrontOrigin()}/`}
          onClick={closeMobileNav}
          className="block w-full rounded-lg px-3 py-2.5 text-left text-sm text-slate-300 hover:bg-slate-700 hover:text-white lg:py-2"
        >
          Về cửa hàng 188.com.vn
        </a>
        <button
          type="button"
          onClick={() => {
            closeMobileNav();
            handleLogout();
          }}
          className="w-full rounded-lg px-3 py-2.5 text-left text-sm text-slate-300 hover:bg-slate-700 hover:text-white lg:py-2"
        >
          Đăng xuất
        </button>
      </div>
    </>
  );

  return (
    <div className="flex min-h-[100svh] flex-col bg-slate-100 lg:flex-row lg:items-start">
      {sidebarOpen ? (
        <button
          type="button"
          className="fixed inset-0 z-40 bg-black/45 backdrop-blur-[1px] lg:hidden"
          aria-label="Đóng menu điều hướng"
          onClick={closeMobileNav}
        />
      ) : null}

      <aside
        id="admin-sidebar"
        className={`fixed inset-y-0 left-0 z-50 flex h-[100svh] max-h-[100svh] w-[min(18.5rem,calc(100vw-2.5rem))] flex-col overflow-hidden bg-slate-800 text-white shadow-xl transition-transform duration-200 ease-out lg:sticky lg:top-0 lg:z-auto lg:h-[100svh] lg:max-h-[100svh] lg:w-56 lg:max-w-none lg:translate-x-0 lg:self-start lg:shadow-none xl:w-60 ${
          sidebarOpen ? 'translate-x-0' : '-translate-x-full lg:translate-x-0'
        }`}
      >
        {sidebarInner}
      </aside>

      <div className="flex min-h-[100svh] min-w-0 flex-1 flex-col lg:min-h-0">
        <header className="sticky top-0 z-30 flex shrink-0 flex-wrap items-center gap-2 border-b border-gray-200 bg-white px-3 py-2 pt-[max(0.5rem,env(safe-area-inset-top,0px))] sm:px-4 lg:justify-end lg:px-6 lg:py-2.5">
          <div className="flex w-full items-center gap-2 lg:hidden">
            <button
              type="button"
              className="rounded-lg border border-slate-200 bg-white p-2 text-slate-700 shadow-sm hover:bg-slate-50"
              aria-expanded={sidebarOpen}
              aria-controls="admin-sidebar"
              onClick={() => setSidebarOpen(true)}
            >
              <svg className="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" aria-hidden>
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6h16M4 12h16M4 18h16" />
              </svg>
            </button>
            <a
              href={`${getStorefrontOrigin()}/`}
              className="min-w-0 truncate text-base font-bold text-slate-800"
              title="Về trang chủ 188.com.vn"
              onClick={closeMobileNav}
            >
              188 Admin
            </a>
          </div>

          <div className="flex w-full flex-wrap items-center justify-end gap-2 sm:flex-nowrap lg:w-auto lg:ml-auto">
            {showClearCacheButton ? (
              <>
                <button
                  type="button"
                  onClick={handleClearCache}
                  disabled={clearingCache}
                  className="shrink-0 rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50 sm:text-sm"
                  title="Xóa cache danh mục/sản phẩm để thấy thay đổi ngay trên site"
                >
                  {clearingCache ? 'Đang xóa…' : 'Xóa cache'}
                </button>
                {cacheMessage ? (
                  <span className="max-w-[min(100%,14rem)] truncate text-xs text-slate-600 sm:max-w-xs sm:text-sm">
                    {cacheMessage}
                  </span>
                ) : null}
              </>
            ) : null}
          </div>
        </header>

        <main className="flex-1 overflow-x-auto overflow-y-auto">{children}</main>
      </div>
    </div>
  );
}
