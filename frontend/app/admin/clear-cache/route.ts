import { revalidateTag } from "next/cache";
import { NextRequest, NextResponse } from "next/server";
import { CACHE_TAG_CATEGORY_SEO } from "@/lib/category-seo";

function backendBase(): string {
  return (process.env.API_INTERNAL_ORIGIN || "http://127.0.0.1:8001").replace(/\/$/, "");
}

async function verifyAdminBearer(req: NextRequest): Promise<boolean> {
  const auth = (req.headers.get("authorization") || "").trim();
  if (!auth.toLowerCase().startsWith("bearer ") || auth.length < 16) {
    return false;
  }
  try {
    const res = await fetch(`${backendBase()}/api/v1/admin/me`, {
      method: "GET",
      headers: { Authorization: auth },
      cache: "no-store",
      signal: AbortSignal.timeout(5000),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/**
 * POST /admin/clear-cache
 * Tránh xung đột với Nginx: `location /api/` thường proxy hết sang FastAPI → /api/clear-cache
 * không tới được Next. Đường dẫn /admin/* đi qua `location /` tới Next.
 * Bắt buộc xác thực admin token qua FastAPI trước khi revalidate cache.
 */
export async function POST(req: NextRequest) {
  if (!(await verifyAdminBearer(req))) {
    return NextResponse.json(
      { ok: false, message: "Cần đăng nhập quản trị để xóa cache." },
      { status: 401 }
    );
  }
  try {
    revalidateTag(CACHE_TAG_CATEGORY_SEO, "max");
    return NextResponse.json({
      ok: true,
      message: "Đã xóa sạch cache danh mục và sản phẩm.",
    });
  } catch (e) {
    console.error("clear-cache error:", e);
    return NextResponse.json(
      { ok: false, message: "Lỗi xóa cache." },
      { status: 500 }
    );
  }
}
