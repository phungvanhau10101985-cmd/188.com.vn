"""Mẫu email nhắc khách (giỏ chưa đặt / đơn chưa cọc). Chỉ dựng nội dung, không đọc DB."""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from typing import List, Optional

ZALO_URL = "https://zalo.me/1714121106420519241"


@dataclass
class ReminderLine:
    name: str
    quantity: int = 1
    price: Optional[int] = None
    image: str = ""


@dataclass
class ReminderEmail:
    subject: str
    name: str
    intro: str
    cta_label: str
    cta_url: str
    lines: List[ReminderLine] = field(default_factory=list)
    offer_title: str = ""
    offer_detail: str = ""
    facts: List[tuple[str, str]] = field(default_factory=list)
    qr_url: str = ""
    show_support: bool = False
    marketing: bool = False


def vnd(value) -> str:
    return f"{int(round(float(value or 0))):,}".replace(",", ".") + "đ"


def render(mail: ReminderEmail, to_email: str) -> tuple[str, str]:
    """(text, html)."""
    from app.services.email_service import _marketing_unsubscribe_html, _marketing_unsubscribe_text

    name = (mail.name or "").strip() or "Quý khách"
    esc = lambda v: html.escape(str(v or ""), quote=True)  # noqa: E731

    text = [f"Xin chào {name},", "", mail.intro, ""]
    for ln in mail.lines:
        text.append(f"  • {ln.name} × {ln.quantity}" + (f" — {vnd(ln.price)}" if ln.price else ""))
    if mail.lines:
        text.append("")
    text += [f"{k}: {v}" for k, v in mail.facts]
    if mail.offer_title:
        text += ["", mail.offer_title, mail.offer_detail]
    text += ["", f"{mail.cta_label}: {mail.cta_url}"]
    if mail.show_support:
        text += ["", f"Cần hỗ trợ? Trả lời email này hoặc nhắn Zalo: {ZALO_URL}"]
    text += ["", "Trân trọng,", "188.com.vn"]
    if mail.marketing:
        text.append(_marketing_unsubscribe_text(to_email))

    rows = ""
    for ln in mail.lines:
        img = (
            f'<img src="{esc(ln.image)}" width="64" height="64" alt="" '
            'style="display:block;border-radius:8px;object-fit:cover;" />'
            if ln.image.startswith("http")
            else ""
        )
        price = f" · <strong>{vnd(ln.price)}</strong>" if ln.price else ""
        rows += (
            f'<tr><td width="76" style="padding:6px 0;">{img}</td>'
            f'<td style="padding:6px 0;font-size:14px;">{esc(ln.name)}<br/>'
            f'<span style="color:#6b7280;">Số lượng: {ln.quantity}</span>{price}</td></tr>'
        )
    items = f'<table role="presentation" width="100%" style="margin:12px 0;">{rows}</table>' if rows else ""
    facts = "".join(f"<p style=\"margin:4px 0;\">{esc(k)}: <strong>{esc(v)}</strong></p>" for k, v in mail.facts)
    offer = (
        '<div style="margin:16px 0;padding:14px 16px;background:#fff7ed;border:1px solid #fdba74;border-radius:10px;">'
        f'<p style="margin:0;font-size:17px;font-weight:700;color:#c2410c;">{esc(mail.offer_title)}</p>'
        f'<p style="margin:6px 0 0;">{esc(mail.offer_detail)}</p></div>'
        if mail.offer_title
        else ""
    )
    qr = (
        f'<p style="margin:16px 0;"><img src="{esc(mail.qr_url)}" width="220" alt="Mã QR chuyển khoản đặt cọc" /></p>'
        if mail.qr_url.startswith("http")
        else ""
    )
    support = (
        f'<p>Cần hỗ trợ? Trả lời email này hoặc <a href="{ZALO_URL}">nhắn Zalo cho shop</a>.</p>'
        if mail.show_support
        else ""
    )
    body = f"""
<div style="font-family:system-ui,-apple-system,'Segoe UI',sans-serif;font-size:15px;line-height:1.55;color:#111827;max-width:560px;">
  <p>Xin chào <strong>{esc(name)}</strong>,</p>
  <p>{esc(mail.intro)}</p>
  {items}{facts}{offer}{qr}
  <p style="margin:20px 0;">
    <a href="{esc(mail.cta_url)}" style="display:inline-block;padding:12px 22px;background:#ea580c;color:#ffffff !important;text-decoration:none;border-radius:10px;font-weight:600;">{esc(mail.cta_label)}</a>
  </p>
  {support}
  <p style="margin-top:24px;">Trân trọng,<br/>188.com.vn</p>
  {_marketing_unsubscribe_html(to_email) if mail.marketing else ""}
</div>
"""
    return "\n".join(text), body
