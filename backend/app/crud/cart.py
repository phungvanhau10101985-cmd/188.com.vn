# backend/app/crud/cart.py - COMPLETE FIXED VERSION
from sqlalchemy import func
from sqlalchemy.orm import Session
from typing import List, Optional, Dict, Any, Tuple
from datetime import datetime, timezone
import re
from app.models.cart import CartItem, Cart
from app.models.product import Product
from app.schemas.cart import CartItemCreate, CartItemUpdate
from app.crud.deposit_settings import get_rule as _deposit_rule
from app.crud.deposit_settings import line_requires_deposit as _line_requires_deposit


def _warehouse_stock_cap(product: Product) -> Optional[int]:
    from app.services.warehouse_clearance import is_warehouse_cart_product
    from app.services.warehouse_stock import warehouse_sellable_qty

    if not is_warehouse_cart_product(product):
        return None
    return warehouse_sellable_qty(product)


def _cart_line_unit_prices(
    db: Session,
    product: Product,
    *,
    user_id: Optional[int] = None,
    selected_color: Optional[str] = None,
    selected_size: Optional[str] = None,
) -> Tuple[float, float, bool, Optional[int], float]:
    """
    Trả (giá bán đơn vị, giá gốc/list, is_warehouse, cap tồn, % giảm kho).
    Dòng kho: giá bán = giá sau % admin; cap = available trên Product kho.
    Hàng thường: flash / sale lịch đang chạy — hết chương trình thì giá gốc.
    """
    from app.services.warehouse_clearance import (
        get_warehouse_clearance_settings,
        is_warehouse_cart_product,
        resolve_checkout_line_prices,
    )

    is_wh = is_warehouse_cart_product(product)
    cap = _warehouse_stock_cap(product) if is_wh else None
    display, original = resolve_checkout_line_prices(
        db,
        product,
        user_id=user_id,
        selected_color=selected_color,
        selected_size=selected_size,
    )
    if not is_wh:
        return display, original, False, None, 0.0
    _enabled, pct = get_warehouse_clearance_settings(db)
    return display, original, True, cap, float(pct)


def _variant_dict_img(c: Any) -> str:
    if not isinstance(c, dict):
        return ""
    for key in ("img", "image", "image_url", "imageUrl", "thumb", "url", "picture"):
        v = c.get(key)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _color_label_for_cart(colors: List[Any], index: int) -> str:
    """Đồng bộ frontend `colorLabelForCart` — nhãn gửi trong selected_color."""
    if index < 0 or index >= len(colors):
        return ""
    c = colors[index]
    if not isinstance(c, dict):
        return ""
    name = (c.get("name") or "").strip()
    base = name or "Màu"
    name_norm = name
    dup_count = sum(
        1
        for x in colors
        if isinstance(x, dict) and (x.get("name") or "").strip() == name_norm
    )
    if dup_count > 1 or not name_norm:
        return f"{base} ({index + 1})"
    return base


def _color_image_at_index(product: Product, index: int) -> str:
    colors = product.colors or []
    if 0 <= index < len(colors):
        img = _variant_dict_img(colors[index])
        if img:
            return img
    gallery_pool: List[str] = []
    for bucket in (product.gallery or [], product.images or []):
        if isinstance(bucket, list):
            for u in bucket:
                s = str(u or "").strip()
                if s and s not in gallery_pool:
                    gallery_pool.append(s)
    if 0 <= index < len(gallery_pool):
        return gallery_pool[index]
    return ""


def _line_image_from_colors(product: Product, selected_color: Optional[str]) -> Optional[str]:
    colors = product.colors or []
    sel = (selected_color or "").strip()
    if not colors or not sel:
        return None
    for i in range(len(colors)):
        if _color_label_for_cart(colors, i) == sel:
            img = _color_image_at_index(product, i)
            if img:
                return img
            break
    for i, c in enumerate(colors):
        if not isinstance(c, dict):
            continue
        for key in ("name", "value"):
            if (c.get(key) or "").strip() == sel:
                img = _color_image_at_index(product, i)
                if img:
                    return img
    m = re.search(r"\((\d+)\)\s*$", sel)
    if m:
        idx = int(m.group(1)) - 1
        if 0 <= idx < len(colors):
            img = _color_image_at_index(product, idx)
            if img:
                return img
    return None


def _resolve_cart_line_image(
    product: Product,
    selected_color: Optional[str],
    client_product_data: Optional[Dict[str, Any]],
    line_image_url: Optional[str] = None,
) -> str:
    from_colors = _line_image_from_colors(product, selected_color)
    if from_colors:
        return from_colors
    explicit = (line_image_url or "").strip()
    if explicit:
        return explicit
    client = dict(client_product_data or {})
    cimg = (client.get("main_image") or "").strip()
    if cimg:
        return cimg
    return (product.main_image or "").strip()


class CartItemCRUD:
    """CRUD operations for CartItem"""
    
    def get_or_create_cart(self, db: Session, user_id: int) -> Cart:
        """Đảm bảo user có cart record"""
        cart = db.query(Cart).filter(Cart.user_id == user_id).first()
        if not cart:
            cart = Cart(user_id=user_id)
            db.add(cart)
            db.commit()
            db.refresh(cart)
        return cart
    
    def get_cart_item(self, db: Session, cart_item_id: int) -> Optional[CartItem]:
        from sqlalchemy.orm import joinedload

        return (
            db.query(CartItem)
            .options(joinedload(CartItem.product))
            .filter(CartItem.id == cart_item_id)
            .first()
        )
    
    def get_user_cart_items(self, db: Session, user_id: int) -> List[CartItem]:
        from sqlalchemy.orm import joinedload
        from app.services.fulfillment_routing import resolve_product_fulfillment_source
        from app.services.warehouse_clearance import is_warehouse_cart_product

        rows = (
            db.query(CartItem)
            .options(joinedload(CartItem.product))
            .filter(CartItem.user_id == user_id)
            .order_by(
                func.coalesce(CartItem.updated_at, CartItem.created_at, CartItem.added_at).desc(),
                CartItem.id.desc(),
            )
            .all()
        )
        for row in rows:
            if not row.product:
                continue
            data = dict(row.product_data or {})
            is_wh = is_warehouse_cart_product(row.product)
            data["is_warehouse_clearance"] = is_wh
            data["link_default"] = row.product.link_default
            data["fulfillment_source"] = resolve_product_fulfillment_source(row.product)
            row.product_data = data
        return rows
    
    def create_cart_item(self, db: Session, user_id: int, cart_item: CartItemCreate) -> CartItem:
        # 1. Đảm bảo user có cart record
        cart = self.get_or_create_cart(db, user_id)
        
        # 2. Get product info
        product = db.query(Product).filter(Product.id == cart_item.product_id).first()
        if not product:
            raise ValueError(f"Product {cart_item.product_id} not found")
        
        # 3. Check if item already exists in cart
        existing = db.query(CartItem).filter(
            CartItem.cart_id == cart.id,
            CartItem.product_id == cart_item.product_id,
            CartItem.selected_size == cart_item.selected_size,
            CartItem.selected_color == cart_item.selected_color
        ).first()
        
        unit_sale, list_original, is_wh, stock_cap, wh_pct = _cart_line_unit_prices(
            db,
            product,
            user_id=user_id,
            selected_color=cart_item.selected_color,
            selected_size=cart_item.selected_size,
        )
        from app.services.variant_sale_price import selected_color_name_for_line

        color_name = selected_color_name_for_line(
            product,
            cart_item.selected_color,
            cart_item.selected_size,
            cart_item.selected_color_name,
        )

        client_pd = dict(cart_item.product_data or {})
        google_token = (cart_item.google_pv2_token or client_pd.get("google_pv2_token") or "").strip()
        if google_token:
            client_pd["google_pv2_token"] = google_token
        if not is_wh:
            try:
                from app.services.google_automated_discount import (
                    GoogleAutomatedDiscountError,
                    apply_google_discount_to_cart_line,
                )

                unit_sale, list_original, client_pd = apply_google_discount_to_cart_line(
                    product=product,
                    unit_sale=unit_sale,
                    list_original=list_original,
                    product_data=client_pd,
                    google_pv2_token=google_token or None,
                )
            except GoogleAutomatedDiscountError as exc:
                if google_token:
                    raise ValueError(str(exc)) from exc

        if existing:
            new_qty = int(existing.quantity or 0) + int(cart_item.quantity or 0)
            if is_wh:
                if stock_cap is not None and stock_cap <= 0:
                    raise ValueError(
                        f"Sản phẩm kho «{product.product_id}» đã hết hàng — không thể thêm vào giỏ."
                    )
                if stock_cap is not None and new_qty > stock_cap:
                    raise ValueError(
                        f"Sản phẩm kho «{product.product_id}» chỉ còn {stock_cap} — "
                        f"đã có {existing.quantity} trong giỏ, không thể thêm quá {stock_cap}."
                    )
            existing.unit_price = unit_sale
            existing.product_price = unit_sale
            existing.requires_deposit = _line_requires_deposit(
                product.deposit_require, unit_sale, _deposit_rule(db)[2]
            )
            existing.quantity = new_qty
            if color_name:
                existing.selected_color_name = color_name
            existing.total_price = unit_sale * new_qty
            if isinstance(existing.product_data, dict):
                pd = {**existing.product_data, **client_pd}
                pd["price"] = unit_sale
                pd["list_price"] = list_original
                pd["original_price"] = list_original
                if is_wh:
                    pd["is_warehouse_clearance"] = True
                    pd["warehouse_clearance_percent"] = wh_pct
                    if stock_cap is not None:
                        pd["available"] = stock_cap
                    from app.services import warehouse_clearance as wh_clearance_svc

                    wh_clearance_svc.apply_warehouse_cart_product_data_slug(db, product, pd)
                existing.product_data = pd
            existing.updated_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(existing)
            return existing

        qty = int(cart_item.quantity or 1)
        if is_wh:
            if stock_cap is not None and stock_cap <= 0:
                raise ValueError(
                    f"Sản phẩm kho «{product.product_id}» đã hết hàng — không thể thêm vào giỏ."
                )
            if stock_cap is not None and qty > stock_cap:
                raise ValueError(
                    f"Sản phẩm kho «{product.product_id}» chỉ còn {stock_cap} — không thể thêm {qty} vào giỏ."
                )

        total_price = unit_sale * qty

        line_image = _resolve_cart_line_image(
            product,
            cart_item.selected_color,
            cart_item.product_data,
            cart_item.line_image_url,
        )

        product_data: Dict[str, Any] = {
            "id": product.id,
            "product_id": product.product_id,
            "name": product.name,
            "price": unit_sale,
            "list_price": list_original,
            "original_price": list_original if is_wh and list_original > unit_sale else None,
            "main_image": line_image,
            "slug": product.slug,
            "category_id": product.category_id,
            "deposit_require": product.deposit_require,
        }
        from app.services.fulfillment_routing import resolve_product_fulfillment_source

        product_data["link_default"] = product.link_default
        product_data["is_warehouse_clearance"] = is_wh
        product_data["fulfillment_source"] = resolve_product_fulfillment_source(product)
        if is_wh:
            product_data["is_warehouse_clearance"] = True
            product_data["warehouse_clearance_percent"] = wh_pct
            if stock_cap is not None:
                product_data["available"] = stock_cap
            from app.services import warehouse_clearance as wh_clearance_svc

            wh_clearance_svc.apply_warehouse_cart_product_data_slug(db, product, product_data)
        for k, v in client_pd.items():
            if v is None:
                continue
            if k in product_data and product_data[k] == v:
                continue
            product_data[k] = v
        product_data["price"] = unit_sale
        product_data["list_price"] = list_original
        if list_original > unit_sale:
            product_data["original_price"] = list_original
        if not is_wh:
            from app.services.variant_sale_price import resolve_variant_quote

            quote = resolve_variant_quote(product, cart_item.selected_color, cart_item.selected_size)
            if quote:
                if quote.get("sku_code"):
                    product_data["sku_code"] = quote["sku_code"]
                if quote.get("price_cny"):
                    product_data["price_cny"] = quote["price_cny"]

        now = datetime.now(timezone.utc)
        db_cart_item = CartItem(
            cart_id=cart.id,  # QUAN TRỌNG: phải có cart_id (notnull)
            user_id=user_id,
            product_id=cart_item.product_id,
            product_data=product_data,  # QUAN TRỌNG: phải có product_data (notnull)
            quantity=qty,
            selected_size=cart_item.selected_size,
            selected_color=cart_item.selected_color,
            selected_color_name=color_name,
            unit_price=unit_sale,  # QUAN TRỌNG: phải có unit_price (notnull)
            total_price=total_price,  # QUAN TRỌNG: phải có total_price (notnull)
            product_name=product.name,
            product_price=unit_sale,
            product_image=line_image,
            requires_deposit=_line_requires_deposit(
                product.deposit_require, unit_sale, _deposit_rule(db)[2]
            ),
            created_at=now,  # Đảm bảo có giá trị, tránh Pydantic datetime_type lỗi
        )
        
        db.add(db_cart_item)
        db.commit()
        db.refresh(db_cart_item)
        return db_cart_item
    
    def update_cart_item(self, db: Session, cart_item_id: int, cart_item_update: CartItemUpdate) -> Optional[CartItem]:
        db_cart_item = db.query(CartItem).filter(CartItem.id == cart_item_id).first()
        if db_cart_item:
            update_data = cart_item_update.dict(exclude_unset=True)
            for field, value in update_data.items():
                setattr(db_cart_item, field, value)

            product = db.query(Product).filter(Product.id == db_cart_item.product_id).first()
            if product is not None:
                unit_sale, list_original, is_wh, stock_cap, wh_pct = _cart_line_unit_prices(
                    db,
                    product,
                    user_id=db_cart_item.user_id,
                    selected_color=db_cart_item.selected_color,
                    selected_size=db_cart_item.selected_size,
                )
                pd_existing = dict(db_cart_item.product_data or {}) if isinstance(db_cart_item.product_data, dict) else {}
                if not is_wh:
                    from app.services.google_automated_discount import apply_google_discount_to_cart_line

                    unit_sale, list_original, _ = apply_google_discount_to_cart_line(
                        product=product,
                        unit_sale=unit_sale,
                        list_original=list_original,
                        product_data=pd_existing,
                    )
                from app.services.variant_sale_price import selected_color_name_for_line

                if not (db_cart_item.selected_color_name or "").strip():
                    filled_name = selected_color_name_for_line(
                        product,
                        db_cart_item.selected_color,
                        db_cart_item.selected_size,
                        db_cart_item.selected_color_name,
                    )
                    if filled_name:
                        db_cart_item.selected_color_name = filled_name
                qty = int(db_cart_item.quantity or 1)
                if is_wh and stock_cap is not None:
                    if stock_cap <= 0:
                        raise ValueError(
                            f"Sản phẩm kho «{product.product_id}» đã hết hàng."
                        )
                    qty = min(qty, stock_cap)
                    db_cart_item.quantity = qty
                db_cart_item.unit_price = unit_sale
                db_cart_item.product_price = unit_sale
                db_cart_item.requires_deposit = _line_requires_deposit(
                    product.deposit_require, unit_sale, _deposit_rule(db)[2]
                )
                if isinstance(db_cart_item.product_data, dict):
                    pd = {**db_cart_item.product_data}
                    pd["price"] = unit_sale
                    pd["list_price"] = list_original
                    pd["original_price"] = list_original
                    if not is_wh:
                        from app.services.variant_sale_price import resolve_variant_quote

                        quote = resolve_variant_quote(
                            product,
                            db_cart_item.selected_color,
                            db_cart_item.selected_size,
                        )
                        if quote:
                            if quote.get("sku_code"):
                                pd["sku_code"] = quote["sku_code"]
                            if quote.get("price_cny"):
                                pd["price_cny"] = quote["price_cny"]
                    if is_wh:
                        pd["is_warehouse_clearance"] = True
                        pd["warehouse_clearance_percent"] = wh_pct
                        if stock_cap is not None:
                            pd["available"] = stock_cap
                    db_cart_item.product_data = pd

            if "quantity" in update_data or product is not None:
                db_cart_item.total_price = float(db_cart_item.unit_price or 0) * int(
                    db_cart_item.quantity or 0
                )

            db_cart_item.updated_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(db_cart_item)
        return db_cart_item
    
    def delete_cart_item(self, db: Session, cart_item_id: int) -> Optional[CartItem]:
        db_cart_item = db.query(CartItem).filter(CartItem.id == cart_item_id).first()
        if db_cart_item:
            db.delete(db_cart_item)
            db.commit()
        return db_cart_item
    
    def clear_user_cart(self, db: Session, user_id: int) -> int:
        """Clear all cart items for user"""
        # Lấy cart của user
        cart = db.query(Cart).filter(Cart.user_id == user_id).first()
        if not cart:
            return 0
        
        result = db.query(CartItem).filter(CartItem.cart_id == cart.id).delete()
        db.commit()
        return result
    
    def get_cart_summary(self, db: Session, user_id: int) -> dict:
        """Get cart summary (total items, total price)"""
        items = self.get_user_cart_items(db, user_id)
        
        total_items = sum(item.quantity for item in items)
        total_price = sum(item.total_price for item in items)  # Dùng total_price từ database
        
        return {
            "total_items": total_items,
            "total_price": total_price,
            "items_count": len(items),
            "requires_deposit": any(item.requires_deposit for item in items if item.requires_deposit is not None)
        }
    
    def get_cart_item_count(self, db: Session, user_id: int) -> int:
        """Get total number of items in cart (sum of quantities)"""
        items = self.get_user_cart_items(db, user_id)
        return sum(item.quantity for item in items)
    
    def migrate_guest_cart(self, db: Session, user_id: int, guest_items: list) -> dict:
        """Migrate guest cart items to user cart"""
        # Đảm bảo user có cart
        cart = self.get_or_create_cart(db, user_id)
        
        migrated_count = 0
        
        for guest_item in guest_items:
            try:
                gpd = dict(guest_item.product_data) if guest_item.product_data else {}
                gline = (gpd.get("main_image") or "").strip()
                cart_item_data = CartItemCreate(
                    product_id=guest_item.product_id,
                    quantity=guest_item.quantity,
                    selected_size=guest_item.selected_size,
                    selected_color=guest_item.selected_color,
                    selected_color_name=guest_item.selected_color_name,
                    product_data=gpd if gpd else None,
                    line_image_url=gline or None,
                )
                self.create_cart_item(db, user_id, cart_item_data)
                migrated_count += 1
            except Exception as e:
                # Skip items that can't be migrated
                print(f"Failed to migrate item: {e}")
                continue
        
        # Get updated cart
        items = self.get_user_cart_items(db, user_id)
        summary = self.get_cart_summary(db, user_id)
        
        return {
            "message": f"Migrated {migrated_count} items",
            "migrated_items": migrated_count,
            "total_items": summary["total_items"],
            "cart": {
                "id": cart.id,
                "user_id": user_id,
                "items": items,
                "created_at": cart.created_at,
                "updated_at": cart.updated_at,
                **summary
            }
        }

cart = CartItemCRUD()