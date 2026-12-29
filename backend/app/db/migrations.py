# backend/app/db/migrations.py
"""
Professional migration system for database schema updates - PostgreSQL / SQLite
"""

import logging
import secrets
import uuid
from datetime import datetime, timezone
from typing import List, Dict, Any
from sqlalchemy import inspect, text
from app.db.base import Base
from app.models.product import Product
from app.models.product_deletion import ProductDeletion
from app.models.pending_bunny_delete import PendingBunnyDelete
from app.models.category import Category
from app.models.product_import_draft import ProductImportDraft
from app.models.listing_import_queue_snapshot import ListingImportQueueRevocation, ListingImportQueueSnapshot
from app.models.order import (
    Order,
    OrderItem,
    OrderStatus,
    DepositType,
    PaymentMethod,
    PaymentStatus,
    Payment,
    OrderStatusOverride,
    OrderRevision,
)
from app.models.product_question import ProductQuestion, ProductQuestionUsefulVote
from app.models.product_review import ProductReview, ProductReviewUsefulVote
from app.models.search_mapping import SearchMapping
from app.models.search_log import SearchLog
from app.models.push_subscription import UserPushSubscription
from app.models.email_login_challenge import EmailLoginChallenge
from app.models.email_trusted_device import EmailTrustedDevice
from app.models.auth_challenge import AuthActionChallenge, AdminTrustedDevice
from app.models.birthday_promo import BirthdayPromoEmailLog
from app.models.promotion import Promotion, PromotionUsage, UserPromotionGrant
from app.models.admin_feature_test import AdminFeatureTestSetting
from app.models.order_shipment import (
    EmsCodSettlementBatch,
    EmsCodSettlementRow,
    EmsFreightSettlementBatch,
    EmsFreightSettlementRow,
    EmsShippingImportBatch,
    EmsShippingImportBatchRow,
    EmsShippingRecord,
    OrderShipmentEvent,
)
from app.models.affiliate import (
    AffiliateApplication,
    AffiliateBankAccountOtp,
    AffiliateCommission,
    AffiliateProfile,
    AffiliateSettings,
    UserBankAccount,
    UserWallet,
    WalletTransaction,
    WalletWithdrawal,
)
from app.models.bank_account import BankAccount
from app.models.deposit_settings import DepositSettings
from app.models.site_embed_code import SiteEmbedCode
from app.models.category_seo import CategorySeoGeminiTarget, CategorySeoSettings
from app.models.category_final_mapping import CategoryFinalMapping
from app.models.guest_behavior import GuestProductView, GuestFavorite, GuestSearchHistory
from app.models.admin import AdminUser
from app.models.source_stock_worker_state import SourceStockWorkerState
from app.models.newsletter_subscriber import NewsletterSubscriber
from app.models.marketing_email_suppression import MarketingEmailSuppression
from app.models.marketing_banner import MarketingBannerAsset
from app.models.marketing_icon import MarketingIconAsset
from app.models.notification import Notification
from app.db.session import engine
from app.core.config import settings
import os

logger = logging.getLogger(__name__)
IS_POSTGRESQL = getattr(settings, "IS_POSTGRESQL", False)


class MigrationManager:
    """Manager for database migrations"""
    
    def __init__(self, db_path: str = None):
        self.db_path = db_path or os.path.join(os.path.dirname(__file__), "..", "..", "app.db")
        
    def check_database_consistency(self) -> Dict[str, Any]:
        """Kiểm tra sự nhất quán giữa model và database"""
        inspector = inspect(engine)
        
        try:
            # Lấy cột hiện có trong database
            existing_columns = inspector.get_columns('products')
            db_columns = [col['name'] for col in existing_columns]
            
            # Lấy cột từ model Product
            model_columns = [col.name for col in Product.__table__.columns]
            
            # Tìm sự khác biệt
            missing_in_db = [col for col in model_columns if col not in db_columns]
            missing_in_model = [col for col in db_columns if col not in model_columns]
            
            return {
                "database_columns": db_columns,
                "model_columns": model_columns,
                "missing_in_database": missing_in_db,
                "missing_in_model": missing_in_model,
                "is_consistent": len(missing_in_db) == 0 and len(missing_in_model) == 0
            }
        except Exception as e:
            logger.error(f"Error checking database consistency: {str(e)}")
            return {"error": str(e)}

    def migrate_users_optional_columns_nullable(self) -> bool:
        """
        PostgreSQL: bỏ NOT NULL ở các cột tùy chọn trên `users` (schema cũ) để khớp model
        (Gmail, email-OTP: phone, email, DOB, … có thể NULL khi tạo user).
        """
        optional = (
            "phone",
            "email",
            "full_name",
            "date_of_birth",
            "gender",
            "address",
            "avatar",
            "last_login",
        )
        try:
            inspector = inspect(engine)
            if "users" not in inspector.get_table_names():
                return True
            if not IS_POSTGRESQL:
                return True
            with engine.connect() as conn:
                for col in optional:
                    r = conn.execute(
                        text(
                            """
                            SELECT is_nullable
                            FROM information_schema.columns
                            WHERE table_schema = 'public'
                              AND table_name = 'users'
                              AND column_name = :cname
                            """
                        ),
                        {"cname": col},
                    )
                    row = r.fetchone()
                    if not row:
                        continue
                    if (row[0] or "").upper() == "YES":
                        continue
                    conn.execute(
                        text(f'ALTER TABLE users ALTER COLUMN "{col}" DROP NOT NULL')
                    )
                    conn.commit()
                    logger.info("✅ users.%s: dropped NOT NULL", col)
            return True
        except Exception as e:
            logger.error("❌ migrate_users_optional_columns_nullable: %s", e)
            return False

    def migrate_add_sub_subcategory(self) -> bool:
        """Migration để thêm cột sub_subcategory"""
        try:
            # Kiểm tra cột đã tồn tại chưa
            inspector = inspect(engine)
            existing_columns = inspector.get_columns('products')
            column_names = [col['name'] for col in existing_columns]
            
            if 'sub_subcategory' in column_names:
                logger.info("✅ Column sub_subcategory already exists")
                return True
            
            # Thực hiện migration
            with engine.connect() as conn:
                # Thêm cột mới
                conn.execute(text("ALTER TABLE products ADD COLUMN sub_subcategory TEXT"))
                conn.commit()
                
                # Đặt giá trị mặc định
                conn.execute(text("UPDATE products SET sub_subcategory = '' WHERE sub_subcategory IS NULL"))
                conn.commit()
                
                logger.info("✅ Successfully added sub_subcategory column")
                return True
                
        except Exception as e:
            logger.error(f"❌ Migration failed: {str(e)}")
            return False

    def _dialect_type_for_column(self, col) -> str:
        """Map SQLAlchemy column to database-specific type for ALTER TABLE."""
        from sqlalchemy import Float, Integer, String, Text, Boolean, DateTime, Date, Numeric
        from sqlalchemy.types import Enum as EnumType, JSON as SA_JSON_TYPE
        t = type(col.type)
        default_empty = "" if not getattr(col, "nullable", True) else " DEFAULT NULL"
        if isinstance(col.type, SA_JSON_TYPE) or type(col.type).__name__ in ("JSON", "JSONB"):
            return ("JSONB" + default_empty) if IS_POSTGRESQL else ("TEXT" + default_empty)
        if t == Integer:
            return "INTEGER DEFAULT 0" if not getattr(col, "nullable", True) else "INTEGER DEFAULT NULL"
        if t == Boolean:
            return "INTEGER DEFAULT 0" if not IS_POSTGRESQL else "BOOLEAN DEFAULT FALSE"
        if t == String:
            length = getattr(col.type, "length", None) or 255
            return f"VARCHAR({length}) DEFAULT ''"
        if t == Text:
            return "TEXT" + default_empty
        if t == DateTime:
            if not IS_POSTGRESQL:
                return "DATETIME" + default_empty
            # Thiếu WITH TIME ZONE thì giờ đọc lên mất múi giờ, code hiểu là UTC → lệch 7 tiếng.
            tz = " WITH TIME ZONE" if col.type.timezone else ""
            return f"TIMESTAMP{tz}{default_empty}"
        impl = getattr(col.type, "impl", None)
        if t == Date or impl == Date or getattr(impl, "__visit_name__", None) == "date":
            return "DATE" + default_empty
        if t == Numeric or t == Float:
            if not getattr(col, "nullable", True):
                return "REAL DEFAULT 0" if not IS_POSTGRESQL else "DOUBLE PRECISION DEFAULT 0"
            return "REAL" if not IS_POSTGRESQL else "DOUBLE PRECISION"
        if t == EnumType:
            return "VARCHAR(50)" + default_empty
        return "TEXT" + default_empty

    def _orders_deadlines_with_time_zone(self, conn, existing_columns) -> None:
        """Các mốc hạn trên orders từng được thêm thiếu múi giờ; giá trị cũ là giờ của phiên Postgres."""
        if not IS_POSTGRESQL:
            return
        deadlines = {
            "stock_hold_expires_at",
            "stock_hold_released_at",
            "deposit_offer_expires_at",
            "deposit_offer_applied_at",
        }
        for col in existing_columns:
            name = col["name"]
            if name not in deadlines or getattr(col["type"], "timezone", False):
                continue
            try:
                conn.execute(
                    text(
                        f"ALTER TABLE orders ALTER COLUMN {name} TYPE TIMESTAMP WITH TIME ZONE "
                        f"USING {name} AT TIME ZONE current_setting('TimeZone')"
                    )
                )
                conn.commit()
                logger.info("  orders.%s → TIMESTAMP WITH TIME ZONE", name)
            except Exception as e:
                logger.warning("  orders.%s giữ kiểu cũ: %s", name, e)
                conn.rollback()

    def migrate_orders_sync_columns(self) -> bool:
        """Thêm mọi cột thiếu của bảng orders theo model Order."""
        try:
            inspector = inspect(engine)
            try:
                existing_columns = inspector.get_columns('orders')
            except Exception:
                logger.info("Table orders does not exist yet, skip orders sync")
                return True
            existing_names = {col['name'] for col in existing_columns}
            with engine.connect() as conn:
                self._orders_deadlines_with_time_zone(conn, existing_columns)
                for col in Order.__table__.columns:
                    if col.name in existing_names:
                        continue
                    try:
                        sql_type = self._dialect_type_for_column(col)
                        stmt = text(f"ALTER TABLE orders ADD COLUMN {col.name} {sql_type}")
                        conn.execute(stmt)
                        conn.commit()
                        logger.info(f"  Added column orders.{col.name}")
                    except Exception as e:
                        logger.warning(f"  Skip/add column {col.name}: {e}")
                        conn.rollback()
                # Backfill order_code for existing rows if we just added it
                if 'order_code' not in existing_names:
                    try:
                        conn.execute(text("UPDATE orders SET order_code = 'ORD' || id WHERE order_code = '' OR order_code IS NULL"))
                        conn.commit()
                    except Exception:
                        conn.rollback()
                logger.info("✅ orders table columns synced")
                return True
        except Exception as e:
            logger.error(f"❌ migrate_orders_sync_columns failed: {str(e)}")
            return False

    def migrate_orders_add_order_code(self) -> bool:
        """Migration: thêm cột order_code vào bảng orders nếu chưa có (legacy, kept for back compat)."""
        return self.migrate_orders_sync_columns()

    def _create_table_if_not_exists(self, table_name: str, model_class) -> bool:
        """Tạo bảng từ model nếu chưa tồn tại."""
        try:
            inspector = inspect(engine)
            if table_name in inspector.get_table_names():
                logger.info(f"  Table {table_name} already exists, skip create")
                return True
            model_class.__table__.create(engine, checkfirst=True)
            logger.info(f"  Created table {table_name}")
            return True
        except Exception as e:
            logger.warning(f"  _create_table_if_not_exists({table_name}): {e}")
            return False

    def migrate_category_final_mappings_apply_future_imports(self) -> bool:
        """Thêm cột apply_to_future_imports: bản ghi cũ = true (giữ hành vi); mapping tạo từ form admin = false."""
        try:
            from app.models.category_final_mapping import CategoryFinalMapping as CFM

            inspector = inspect(engine)
            if "category_final_mappings" not in inspector.get_table_names():
                return True
            cols = {c["name"] for c in inspector.get_columns("category_final_mappings")}
            if "apply_to_future_imports" in cols:
                return True
            with engine.connect() as conn:
                if IS_POSTGRESQL:
                    conn.execute(
                        text(
                            "ALTER TABLE category_final_mappings "
                            "ADD COLUMN apply_to_future_imports BOOLEAN NOT NULL DEFAULT true"
                        )
                    )
                else:
                    conn.execute(
                        text(
                            "ALTER TABLE category_final_mappings "
                            "ADD COLUMN apply_to_future_imports INTEGER NOT NULL DEFAULT 1"
                        )
                    )
                conn.commit()
            logger.info("✅ category_final_mappings.apply_to_future_imports added (existing rows default ON)")
            self._sync_table_columns("category_final_mappings", CFM)
            return True
        except Exception as e:
            logger.error("migrate_category_final_mappings_apply_future_imports: %s", e)
            return False

    def _seed_category_seo_settings_singleton(self) -> bool:
        """Hàng id=1 mặc định: không auto Gemini cho đến khi admin bật trong /admin."""
        try:
            from app.db.session import SessionLocal
            from app.models.category_seo import CategorySeoSettings as _Css

            db = SessionLocal()
            try:
                if db.query(_Css).filter(_Css.id == 1).first() is None:
                    db.add(_Css(id=1, gemini_auto_enabled=False))
                    db.commit()
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("  _seed_category_seo_settings_singleton: %s", e)
            return False

    def _seed_taxonomy_settings_singleton(self) -> bool:
        """Hàng id=1: lấy giá trị env lần đầu, sau đó admin đổi trên /admin/taxonomy."""
        try:
            from app.db.session import SessionLocal
            from app.models.taxonomy_settings import TaxonomySettings as _Ts

            db = SessionLocal()
            try:
                if db.query(_Ts).filter(_Ts.id == 1).first() is None:
                    enabled = bool(getattr(settings, "IMPORT_LINK_TAXONOMY_AUTO_CREATE_ENABLED", True))
                    db.add(_Ts(id=1, auto_create_enabled=enabled))
                    db.commit()
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("  _seed_taxonomy_settings_singleton: %s", e)
            return False

    def _seed_affiliate_settings_singleton(self) -> bool:
        """Seed cấu hình affiliate từ .env để giữ hành vi cũ sau khi có bảng admin."""
        try:
            from app.db.session import SessionLocal
            from app.models.affiliate import AffiliateSettings as _AffiliateSettings

            db = SessionLocal()
            try:
                if db.query(_AffiliateSettings).filter(_AffiliateSettings.id == 1).first() is None:
                    db.add(
                        _AffiliateSettings(
                            id=1,
                            enabled=True,
                            commission_percent=getattr(settings, "AFFILIATE_COMMISSION_PERCENT", 10),
                            min_withdrawal=getattr(settings, "AFFILIATE_MIN_WITHDRAWAL", 100000),
                            ref_cookie_days=getattr(settings, "AFFILIATE_REF_COOKIE_DAYS", 30),
                        )
                    )
                    db.commit()
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("  _seed_affiliate_settings_singleton: %s", e)
            return False

    def migrate_admin_feature_test_site_sale_expires_timestamptz(self) -> bool:
        """Chuẩn hóa site_sale_test_expires_at sang timestamptz (cột cũ có thể là timestamp without time zone)."""
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text(
                        """
                        SELECT data_type
                        FROM information_schema.columns
                        WHERE table_name = 'admin_feature_test_settings'
                          AND column_name = 'site_sale_test_expires_at'
                        """
                    )
                ).fetchone()
                if not row:
                    return True
                if row[0] == "timestamp with time zone":
                    return True
                conn.execute(
                    text(
                        """
                        ALTER TABLE admin_feature_test_settings
                        ALTER COLUMN site_sale_test_expires_at
                        TYPE TIMESTAMP WITH TIME ZONE
                        USING site_sale_test_expires_at AT TIME ZONE 'UTC'
                        """
                    )
                )
                conn.commit()
                logger.info("✅ admin_feature_test site_sale_test_expires_at -> timestamptz")
            return True
        except Exception as e:
            logger.warning("  migrate_admin_feature_test_site_sale_expires_timestamptz: %s", e)
            return False

    def _sync_table_columns(self, table_name: str, model_class) -> bool:
        """Thêm mọi cột thiếu của bảng theo model (dùng chung cho orders, order_items, ...)."""
        try:
            inspector = inspect(engine)
            try:
                existing_columns = inspector.get_columns(table_name)
            except Exception:
                logger.info(f"Table {table_name} does not exist yet, skip sync")
                return True
            existing_names = {col["name"] for col in existing_columns}
            with engine.connect() as conn:
                for col in model_class.__table__.columns:
                    if col.name in existing_names:
                        continue
                    try:
                        sql_type = self._dialect_type_for_column(col)
                        stmt = text(f"ALTER TABLE {table_name} ADD COLUMN {col.name} {sql_type}")
                        conn.execute(stmt)
                        conn.commit()
                        logger.info(f"  Added column {table_name}.{col.name}")
                    except Exception as e:
                        logger.warning(f"  Skip/add column {table_name}.{col.name}: {e}")
                        conn.rollback()
                logger.info(f"✅ {table_name} columns synced")
                return True
        except Exception as e:
            logger.error(f"❌ _sync_table_columns({table_name}) failed: {str(e)}")
            return False

    def migrate_category_rating_group_unique(self) -> bool:
        """Unique index cho categories.rating_group_id (nhiều NULL vẫn hợp lệ)."""
        try:
            inspector = inspect(engine)
            if "categories" not in inspector.get_table_names():
                return True
            columns = {col["name"] for col in inspector.get_columns("categories")}
            if "rating_group_id" not in columns:
                return True
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_categories_rating_group_id "
                        "ON categories (rating_group_id)"
                    )
                )
            return True
        except Exception as e:
            logger.warning("  migrate_category_rating_group_unique: %s", e)
            return False

    def migrate_auth_action_challenge_public_ids(self) -> bool:
        """Backfill opaque challenge identifiers for upgrades from early auth hardening builds."""
        try:
            inspector = inspect(engine)
            if "auth_action_challenges" not in inspector.get_table_names():
                return True
            columns = {col["name"] for col in inspector.get_columns("auth_action_challenges")}
            if "public_id" not in columns:
                return False
            with engine.begin() as conn:
                rows = conn.execute(
                    text("SELECT id FROM auth_action_challenges WHERE public_id IS NULL OR public_id = ''")
                ).fetchall()
                for row in rows:
                    conn.execute(
                        text("UPDATE auth_action_challenges SET public_id = :public_id WHERE id = :id"),
                        {"public_id": secrets.token_urlsafe(32), "id": row[0]},
                    )
                if IS_POSTGRESQL:
                    conn.execute(
                        text(
                            "ALTER TABLE auth_action_challenges "
                            "ALTER COLUMN public_id SET NOT NULL"
                        )
                    )
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS "
                        "ix_auth_action_challenges_public_id ON auth_action_challenges (public_id)"
                    )
                )
            return True
        except Exception as exc:
            logger.error("❌ migrate_auth_action_challenge_public_ids failed: %s", exc)
            return False

    def migrate_order_items_product_id_nullable(self) -> bool:
        """Đơn ngoài (Zalo/FB) có dòng hàng chưa có SP trên web → product_id được NULL."""
        if not IS_POSTGRESQL:
            return True
        try:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE order_items ALTER COLUMN product_id DROP NOT NULL")
                )
                for col in ("tq_order_no", "tq_tracking_no", "received_at"):
                    conn.execute(
                        text(
                            f"CREATE INDEX IF NOT EXISTS ix_order_items_{col} "
                            f"ON order_items ({col})"
                        )
                    )
            return True
        except Exception as e:
            logger.warning("  migrate_order_items_product_id_nullable: %s", e)
            return False

    def migrate_orders_external_ref_unique(self) -> bool:
        """Đơn kéo từ cổng xuất ngoài: 1 đơn nguồn ↔ 1 đơn 188 (chống trùng khi 2 lần đồng bộ chạy song song)."""
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_external_source_ref "
                        "ON orders (external_source_id, external_ref) "
                        "WHERE external_source_id IS NOT NULL AND external_ref IS NOT NULL"
                    )
                )
            return True
        except Exception as e:
            logger.warning("  migrate_orders_external_ref_unique: %s", e)
            return False

    def migrate_external_order_sources_sync(self) -> bool:
        """Tạo/đồng bộ bảng external_order_sources kèm cột cổng xuất ngược outbound_token."""
        try:
            from app.models.external_order_source import ExternalOrderSource

            self._create_table_if_not_exists("external_order_sources", ExternalOrderSource)
            self._sync_table_columns("external_order_sources", ExternalOrderSource)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_external_order_sources_outbound_token "
                        "ON external_order_sources (outbound_token) "
                        "WHERE outbound_token IS NOT NULL"
                    )
                )
            return True
        except Exception as e:
            logger.warning("  migrate_external_order_sources_sync: %s", e)
            return False

    def migrate_order_items_sync_columns(self) -> bool:
        """Thêm mọi cột thiếu của bảng order_items theo model OrderItem."""
        return self._sync_table_columns("order_items", OrderItem)

    def migrate_variant_label_column_widths(self) -> bool:
        """Nới nhãn biến thể trên giỏ/đơn. Tên màu nguồn có thể dài hơn varchar(50)."""
        if not IS_POSTGRESQL:
            return True
        targets = (
            ("cart_items", "selected_size"),
            ("cart_items", "selected_color"),
            ("cart_items", "selected_color_name"),
            ("order_items", "selected_size"),
            ("order_items", "selected_color"),
            ("order_items", "selected_color_name"),
        )
        try:
            with engine.begin() as conn:
                for table, column in targets:
                    row = conn.execute(
                        text(
                            """
                            SELECT character_maximum_length
                            FROM information_schema.columns
                            WHERE table_schema = 'public'
                              AND table_name = :table
                              AND column_name = :column
                            """
                        ),
                        {"table": table, "column": column},
                    ).fetchone()
                    current = row[0] if row else None
                    if current is None or int(current) >= 500:
                        continue
                    conn.execute(
                        text(
                            f"ALTER TABLE {table} ALTER COLUMN {column} TYPE VARCHAR(500)"
                        )
                    )
                    logger.info("Widened %s.%s from varchar(%s) to varchar(500)", table, column, current)
            return True
        except Exception as e:
            logger.error("migrate_variant_label_column_widths failed: %s", e)
            return False

    def migrate_order_fulfillment_backfill(self) -> bool:
        """Snapshot nguồn cho dữ liệu cũ mà không thay đổi timeline lịch sử."""
        from sqlalchemy import and_, func, or_
        from sqlalchemy.orm import selectinload

        from app.db.session import SessionLocal
        from app.services.fulfillment_routing import (
            FULFILLMENT_CHINA,
            FULFILLMENT_VIETNAM,
            classify_legacy_item_source,
            source_platform_from_url,
        )

        db = SessionLocal()
        try:
            legacy_ids = {
                row[0]
                for row in db.query(Order.id)
                .filter(
                    or_(
                        Order.checkout_group_id.is_(None),
                        Order.checkout_group_id == "",
                        Order.fulfillment_source.is_(None),
                        Order.fulfillment_source == "",
                        Order.fulfillment_needs_review.is_(True),
                    )
                )
                .all()
            }
            unknown_ids = {
                row[0]
                for row in db.query(OrderItem.order_id)
                .outerjoin(Product, Product.id == OrderItem.product_id)
                .filter(
                    and_(
                        or_(OrderItem.source_url.is_(None), OrderItem.source_url == ""),
                        Product.id.is_(None),
                    )
                )
                .distinct()
                .all()
            }
            mixed_ids = {
                row[0]
                for row in db.query(OrderItem.order_id)
                .group_by(OrderItem.order_id)
                .having(func.count(func.distinct(OrderItem.fulfillment_source)) > 1)
                .all()
            }
            candidate_ids = legacy_ids | unknown_ids | mixed_ids
            if not candidate_ids:
                return True
            orders = (
                db.query(Order)
                .options(selectinload(Order.items).selectinload(OrderItem.product))
                .filter(Order.id.in_(candidate_ids))
                .all()
            )
            for order in orders:
                sources = set()
                needs_review = False
                for item in order.items or []:
                    source, source_url, item_needs_review = classify_legacy_item_source(
                        snapshot_url=item.source_url,
                        product_url=item.product.link_default if item.product else None,
                        product_exists=item.product is not None,
                        snapshot_source=item.fulfillment_source,
                    )
                    needs_review = needs_review or item_needs_review
                    if not item.source_url:
                        item.source_url = source_url or None
                    if not item.source_platform:
                        item.source_platform = source_platform_from_url(source_url)
                    is_wh_item = bool(
                        getattr(item.product, "is_warehouse_clearance", False)
                    )
                    if is_wh_item:
                        source = FULFILLMENT_VIETNAM
                    item.fulfillment_source = source
                    item.product_sku_snapshot = item.product_sku_snapshot or (
                        item.product.code if item.product else None
                    )
                    item.is_warehouse_item = is_wh_item
                    sources.add(source)
                if len(sources) > 1:
                    needs_review = True
                if not order.fulfillment_source:
                    order.fulfillment_source = (
                        FULFILLMENT_CHINA
                        if FULFILLMENT_CHINA in sources
                        else FULFILLMENT_VIETNAM
                    )
                order.fulfillment_needs_review = needs_review
                order.checkout_group_id = order.checkout_group_id or str(
                    uuid.uuid5(uuid.NAMESPACE_URL, f"188.com.vn/order/{order.id}")
                )
                order.split_index = int(order.split_index or 1)
            db.commit()
            return True
        except Exception as exc:
            db.rollback()
            logger.error("migrate_order_fulfillment_backfill failed: %s", exc)
            return False
        finally:
            db.close()

    def migrate_repair_polluted_order_item_sku_snapshots(self) -> bool:
        """
        Sửa các dòng order_items cũ bị lưu nhầm skuId số 1688 (vd 6130592272410) hoặc tên màu
        vào product_sku_snapshot → khôi phục đúng mã SP chuẩn của shop (products.code, vd W8059).
        Idempotent & nhanh (chỉ cập nhật các dòng bị sai).
        """
        from sqlalchemy.orm import selectinload
        from app.db.session import SessionLocal
        from app.models.order import (
            OrderItem,
            extract_product_short_code,
            is_polluted_variant_sku_snapshot,
        )

        db = SessionLocal()
        try:
            rows = (
                db.query(OrderItem)
                .options(selectinload(OrderItem.product))
                .filter(
                    OrderItem.product_id.isnot(None),
                    OrderItem.product_sku_snapshot.isnot(None),
                )
                .all()
            )
            fixed = 0
            for item in rows:
                snap = (item.product_sku_snapshot or "").strip()
                if not snap or not is_polluted_variant_sku_snapshot(snap):
                    continue
                clean_code = extract_product_short_code(item.product)
                if clean_code and clean_code != snap:
                    item.product_sku_snapshot = clean_code
                    fixed += 1
            if fixed:
                db.commit()
                logger.info("  ✓ Đã khôi phục %s dòng order_items có Mã SP bị lưu nhầm skuId 1688 → mã SP chuẩn", fixed)
            return True
        except Exception as exc:
            db.rollback()
            logger.warning("migrate_repair_polluted_order_item_sku_snapshots: %s", exc)
            return False
        finally:
            db.close()

    def migrate_order_fulfillment_indexes(self) -> bool:
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_orders_fulfillment_source "
                    "ON orders (fulfillment_source)"
                ))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_orders_checkout_group_id "
                    "ON orders (checkout_group_id)"
                ))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_order_items_fulfillment_source "
                    "ON order_items (fulfillment_source)"
                ))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_orders_fulfillment_needs_review "
                    "ON orders (fulfillment_needs_review)"
                ))
            return True
        except Exception as exc:
            logger.error("migrate_order_fulfillment_indexes failed: %s", exc)
            return False

    def migrate_hardening_unique_indexes(self) -> bool:
        """Read-only startup audit; destructive reconciliation is an operator action."""
        try:
            inspector = inspect(engine)
            tables = set(inspector.get_table_names())
            counts = {}
            with engine.connect() as conn:
                if "payments" in tables:
                    counts["payments"] = int(conn.execute(text(
                        "SELECT COUNT(*) FROM ("
                        "SELECT transaction_code FROM payments "
                        "WHERE payment_type LIKE 'deposit_sepay%' "
                        "AND transaction_code IS NOT NULL AND TRIM(transaction_code) <> '' "
                        "GROUP BY transaction_code HAVING COUNT(*) > 1"
                        ") d"
                    )).scalar() or 0)
                if "product_reviews" in tables:
                    counts["product_reviews"] = int(conn.execute(text(
                        "SELECT COUNT(*) FROM ("
                        "SELECT user_id, product_id FROM product_reviews "
                        "WHERE user_id IS NOT NULL AND product_id IS NOT NULL "
                        "GROUP BY user_id, product_id HAVING COUNT(*) > 1"
                        ") d"
                    )).scalar() or 0)
                if "notifications" in tables:
                    columns = {c["name"] for c in inspector.get_columns("notifications")}
                    if "dedupe_key" in columns:
                        counts["notifications"] = int(conn.execute(text(
                            "SELECT COUNT(*) FROM ("
                            "SELECT dedupe_key FROM notifications "
                            "WHERE dedupe_key IS NOT NULL AND TRIM(dedupe_key) <> '' "
                            "GROUP BY dedupe_key HAVING COUNT(*) > 1"
                            ") d"
                        )).scalar() or 0)
            pending = {name: count for name, count in counts.items() if count}
            if pending:
                logger.warning(
                    "Parity reconcile pending (startup is read-only): %s. "
                    "Run backend/scripts/reconcile_order_schema_parity.py, then --apply.",
                    pending,
                )
            else:
                logger.info("Parity reconcile startup audit: no duplicate groups found")
            return True
        except Exception as exc:
            logger.error("migrate_hardening_unique_indexes audit failed: %s", exc)
            return False

    def migrate_ems_shop_return_received_backfill(self) -> bool:
        """Gỡ cờ hoàn gắn nhầm, rồi backfill chỉ vận đơn EMS thực sự báo hoàn."""
        try:
            from app.db.session import SessionLocal
            from app.services.shipping_operations import (
                is_ems_record_shop_return_received,
                shipment_qualifies_as_shop_return,
            )

            db = SessionLocal()
            try:
                stamped = (
                    db.query(EmsShippingRecord)
                    .filter(EmsShippingRecord.shop_return_received_at.isnot(None))
                    .all()
                )
                cleared = 0
                for row in stamped:
                    if is_ems_record_shop_return_received(row):
                        continue
                    row.shop_return_received_at = None
                    cleared += 1

                rows = (
                    db.query(EmsShippingRecord)
                    .filter(
                        EmsShippingRecord.shop_return_received_at.is_(None),
                        EmsShippingRecord.order_status == OrderStatus.RETURNED.value,
                    )
                    .all()
                )
                now = datetime.now(timezone.utc)
                filled = 0
                for row in rows:
                    if not shipment_qualifies_as_shop_return(
                        ems_status=row.ems_status,
                        ems_phase=row.ems_phase,
                        cod_settlement_status=row.cod_settlement_status,
                    ):
                        continue
                    row.shop_return_received_at = row.updated_at or row.created_at or now
                    filled += 1
                if cleared or filled:
                    db.commit()
                    logger.info(
                        "✅ ems shop_return_received cleanup cleared=%s backfill=%s",
                        cleared,
                        filled,
                    )
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("migrate_ems_shop_return_received_backfill: %s", e)
            return False

    def migrate_orders_enum_values(self) -> bool:
        """Chuẩn hóa enum trong DB: tên enum (PERCENT_30) -> value (percent_30), legacy (unpaid) -> valid value."""
        name_to_value = {
            "deposit_type": [(e.name, e.value) for e in DepositType],
            "status": [(e.name, e.value) for e in OrderStatus],
            "payment_method": [(e.name, e.value) for e in PaymentMethod],
            "payment_status": [(e.name, e.value) for e in PaymentStatus],
        }
        # Legacy/removed values -> map to current enum value
        legacy_payment_status = [
            ("unpaid", PaymentStatus.PENDING.value),
        ]
        try:
            inspector = inspect(engine)
            for table in ("orders", "payments"):
                try:
                    cols = {c["name"] for c in inspector.get_columns(table)}
                except Exception:
                    continue
                with engine.connect() as conn:
                    if IS_POSTGRESQL:
                        # Ensure postgres enums contain lowercase values before updates
                        for col_name, pairs in name_to_value.items():
                            if col_name not in cols:
                                continue
                            type_row = conn.execute(
                                text(
                                    "SELECT udt_name FROM information_schema.columns "
                                    "WHERE table_name = :table AND column_name = :col"
                                ),
                                {"table": table, "col": col_name},
                            ).fetchone()
                            if not type_row:
                                continue
                            enum_type = type_row[0]
                            existing = conn.execute(
                                text(
                                    "SELECT e.enumlabel FROM pg_enum e "
                                    "JOIN pg_type t ON t.oid = e.enumtypid "
                                    "WHERE t.typname = :type"
                                ),
                                {"type": enum_type},
                            ).fetchall()
                            existing_set = {r[0] for r in existing}
                            for _, enum_value in pairs:
                                if enum_value in existing_set:
                                    continue
                                try:
                                    conn.execute(text(f'ALTER TYPE "{enum_type}" ADD VALUE \'{enum_value}\''))
                                    conn.commit()
                                    existing_set.add(enum_value)
                                except Exception as e:
                                    logger.warning(f"  Enum add value {enum_type}.{enum_value}: {e}")
                                    conn.rollback()

                    for col_name, pairs in name_to_value.items():
                        if col_name not in cols:
                            continue
                        for enum_name, enum_value in pairs:
                            try:
                                if IS_POSTGRESQL:
                                    conn.execute(
                                        text(f"UPDATE {table} SET {col_name} = :val WHERE {col_name}::text = :name"),
                                        {"val": enum_value, "name": enum_name},
                                    )
                                else:
                                    conn.execute(
                                        text(f"UPDATE {table} SET {col_name} = :val WHERE {col_name} = :name"),
                                        {"val": enum_value, "name": enum_name},
                                    )
                                conn.commit()
                            except Exception as e:
                                logger.warning(f"  Enum update {table}.{col_name} {enum_name}: {e}")
                                conn.rollback()
                    # Fix legacy payment_status values
                    if "payment_status" in cols:
                        for old_val, new_val in legacy_payment_status:
                            try:
                                if IS_POSTGRESQL:
                                    conn.execute(
                                        text(
                                            "UPDATE {0} SET payment_status = :val "
                                            "WHERE payment_status::text = :old".format(table)
                                        ),
                                        {"val": new_val, "old": old_val},
                                    )
                                else:
                                    conn.execute(
                                        text(
                                            "UPDATE {0} SET payment_status = :val "
                                            "WHERE payment_status = :old".format(table)
                                        ),
                                        {"val": new_val, "old": old_val},
                                    )
                                conn.commit()
                            except Exception as e:
                                logger.warning(f"  Legacy payment_status {old_val}: {e}")
                                conn.rollback()
            logger.info("✅ orders/payments enum values normalized")
            return True
        except Exception as e:
            logger.error(f"❌ migrate_orders_enum_values failed: {str(e)}")
            return False

    def migrate_category_seo_meta_seo_body(self) -> bool:
        """Thêm cột seo_body (TEXT) vào bảng category_seo_meta nếu chưa có."""
        try:
            inspector = inspect(engine)
            if "category_seo_meta" not in inspector.get_table_names():
                logger.info("Table category_seo_meta chưa tồn tại, bỏ qua migration seo_body")
                return True
            existing = inspector.get_columns("category_seo_meta")
            if any(col["name"] == "seo_body" for col in existing):
                logger.info("Column category_seo_meta.seo_body đã tồn tại")
                return True
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE category_seo_meta ADD COLUMN seo_body TEXT"))
                conn.commit()
            logger.info("✅ Added category_seo_meta.seo_body")
            return True
        except Exception as e:
            logger.error("❌ migrate_category_seo_meta_seo_body failed: %s", e)
            return False

    def migrate_admin_users_linked_user_unique_index(self) -> bool:
        """Unique index linked_user_id — tương đương scripts/add_admin_linked_user_id.sql (không cần psql sau deploy)."""
        try:
            inspector = inspect(engine)
            if "admin_users" not in inspector.get_table_names():
                return True
            col_names = {c["name"] for c in inspector.get_columns("admin_users")}
            if "linked_user_id" not in col_names:
                return True
            with engine.connect() as conn:
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS ix_admin_users_linked_user_id "
                        "ON admin_users(linked_user_id)"
                    )
                )
                conn.commit()
            logger.info("✅ ix_admin_users_linked_user_id ensured (IF NOT EXISTS)")
            return True
        except Exception as e:
            logger.warning("migrate_admin_users_linked_user_unique_index: %s", e)
            return True

    def migrate_same_shop_recommendation_indexes(self) -> bool:
        """
        Index phục vụ same-shop recommendations:
        - user_product_views (user_id, viewed_at): lịch sử xem gần nhất
        - products lower(trim(shop_name_chinese)) + id khi is_active: pool candidate theo shop TQ
        - guest_product_views (session_id, viewed_at): đảm bảo index trên DB cũ
        """
        try:
            inspector = inspect(engine)
            tables = set(inspector.get_table_names())
            with engine.connect() as conn:
                if "user_product_views" in tables:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_user_product_views_user_viewed "
                            "ON user_product_views (user_id, viewed_at)"
                        )
                    )
                    conn.commit()

                if "guest_product_views" in tables:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_guest_pv_session_viewed "
                            "ON guest_product_views (session_id, viewed_at)"
                        )
                    )
                    conn.commit()

                if "products" in tables:
                    if IS_POSTGRESQL:
                        conn.execute(
                            text(
                                "CREATE INDEX IF NOT EXISTS ix_products_active_shop_cn_lower_id "
                                "ON products (lower(trim(shop_name_chinese)), id) "
                                "WHERE is_active IS TRUE"
                            )
                        )
                    else:
                        conn.execute(
                            text(
                                "CREATE INDEX IF NOT EXISTS ix_products_active_shop_cn_lower_id "
                                "ON products (lower(trim(shop_name_chinese)), id) "
                                "WHERE is_active = 1"
                            )
                        )
                    conn.commit()

            logger.info("✅ same_shop_recommendation_indexes ensured")
            return True
        except Exception as e:
            logger.warning("migrate_same_shop_recommendation_indexes: %s", e)
            return True

    def migrate_product_view_traffic_indexes(self) -> bool:
        """Index (viewed_at, product_id) để quét «SP có lượt xem gần đây» bằng range scan, không seq scan."""
        statements = (
            (
                "user_product_views",
                "ix_user_product_views_viewed_at_product_id",
                "CREATE INDEX {concurrently} IF NOT EXISTS "
                "ix_user_product_views_viewed_at_product_id "
                "ON user_product_views (viewed_at, product_id)",
            ),
            (
                "guest_product_views",
                "ix_guest_pv_viewed_at_product_id",
                "CREATE INDEX {concurrently} IF NOT EXISTS "
                "ix_guest_pv_viewed_at_product_id "
                "ON guest_product_views (viewed_at, product_id)",
            ),
        )
        try:
            inspector = inspect(engine)
            tables = set(inspector.get_table_names())
            if IS_POSTGRESQL:
                with engine.connect() as conn:
                    conn = conn.execution_options(isolation_level="AUTOCOMMIT")
                    for table, index_name, sql in statements:
                        if table not in tables:
                            continue
                        invalid = conn.execute(
                            text(
                                "SELECT 1 FROM pg_index i "
                                "JOIN pg_class c ON c.oid = i.indexrelid "
                                "WHERE c.relname = :name AND NOT i.indisvalid"
                            ),
                            {"name": index_name},
                        ).scalar()
                        if invalid:
                            conn.execute(text(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"))
                        conn.execute(text(sql.format(concurrently="CONCURRENTLY")))
            else:
                with engine.connect() as conn:
                    for table, _index_name, sql in statements:
                        if table not in tables:
                            continue
                        conn.execute(text(sql.format(concurrently="")))
                    conn.commit()
            logger.info("✅ product view traffic indexes ensured")
            return True
        except Exception as e:
            logger.warning("migrate_product_view_traffic_indexes: %s", e)
            return True

    def migrate_product_search_cache_permanent(self) -> bool:
        """Cache JSON tìm kiếm vĩnh viễn: expires_at NULL + backfill norm_q từ JSON.

        Không kéo cả response_json vào RAM. Bảng này có thể vài GB; một fetchall
        làm process Python ~10GB và bị OOM killer giữa deploy.
        """
        try:
            inspector = inspect(engine)
            if "product_search_cache" not in inspector.get_table_names():
                return True
            from app.crud import product_search_cache as psc_crud
            import gc

            with engine.connect() as conn:
                if IS_POSTGRESQL:
                    conn.execute(
                        text(
                            "ALTER TABLE product_search_cache "
                            "ALTER COLUMN expires_at DROP NOT NULL"
                        )
                    )
                pending_expiry = conn.execute(
                    text(
                        "SELECT 1 FROM product_search_cache "
                        "WHERE expires_at IS NOT NULL LIMIT 1"
                    )
                ).fetchone()
                if pending_expiry:
                    conn.execute(
                        text(
                            "UPDATE product_search_cache SET expires_at = NULL "
                            "WHERE expires_at IS NOT NULL"
                        )
                    )
                conn.commit()

            from app.db.session import SessionLocal

            db = SessionLocal()
            try:
                batch_size = 10
                last_key = ""
                updated_total = 0
                while True:
                    rows = db.execute(
                        text(
                            "SELECT cache_key, response_json FROM product_search_cache "
                            "WHERE (norm_q IS NULL OR btrim(norm_q) = '') "
                            "AND cache_key > :last "
                            "ORDER BY cache_key "
                            "LIMIT :lim"
                        ),
                        {"last": last_key, "lim": batch_size},
                    ).fetchall()
                    if not rows:
                        break
                    for cache_key, response_json in rows:
                        last_key = cache_key
                        hint = psc_crud.hint_from_cached_json(response_json or "")
                        if not hint:
                            continue
                        db.execute(
                            text(
                                "UPDATE product_search_cache SET norm_q = :nq "
                                "WHERE cache_key = :ck"
                            ),
                            {"nq": hint[:500], "ck": cache_key},
                        )
                        updated_total += 1
                    db.commit()
                    db.expire_all()
                    del rows
                    gc.collect()
            finally:
                db.close()
            logger.info(
                "✅ product_search_cache: permanent cache + norm_q backfill (%s rows)",
                updated_total,
            )
            return True
        except Exception as e:
            logger.warning("migrate_product_search_cache_permanent: %s", e)
            return True

    def migrate_product_category_active_index(self) -> bool:
        """Index COUNT menu/catalog: is_active + category_id."""
        try:
            inspector = inspect(engine)
            tables = inspector.get_table_names()
            if "products" not in tables:
                return True
            with engine.connect() as conn:
                if IS_POSTGRESQL:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_active_category_id "
                            "ON products (is_active, category_id) "
                            "WHERE is_active IS TRUE"
                        )
                    )
                else:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_active_category_id "
                            "ON products (is_active, category_id) "
                            "WHERE is_active = 1"
                        )
                    )
                conn.commit()
            logger.info("✅ ix_products_active_category_id ensured")
            return True
        except Exception as e:
            logger.warning("migrate_product_category_active_index: %s", e)
            return True

    def migrate_product_category_text_lower_index(self) -> bool:
        """
        Index cho lọc/đếm sản phẩm theo category/subcategory/sub_subcategory (dạng chữ, không FK):
        listing `/danh-muc/...`, `by-path`, `seo-data` (product_count), `category-facets` đều dùng
        `lower(trim(category)) = ...` / `lower(trim(subcategory)) IN (...)` — thiếu index này Postgres
        phải Seq Scan toàn bảng products (~100k dòng) mỗi lần mở trang danh mục → rất chậm.
        Composite index phục vụ cả 3 mức lọc (chỉ cấp 1, cấp 1+2, cấp 1+2+3) qua prefix match.
        """
        try:
            inspector = inspect(engine)
            if "products" not in inspector.get_table_names():
                return True
            if IS_POSTGRESQL:
                # CONCURRENTLY tránh khóa ghi products khi VPS đang phục vụ shop (bảng lớn ~100k dòng).
                with engine.connect() as conn:
                    conn = conn.execution_options(isolation_level="AUTOCOMMIT")
                    conn.execute(
                        text(
                            "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
                            "ix_products_active_cat_path_lower ON products "
                            "(lower(trim(category)), lower(trim(subcategory)), lower(trim(sub_subcategory)), id) "
                            "WHERE is_active IS TRUE"
                        )
                    )
            else:
                with engine.connect() as conn:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_active_cat_path_lower ON products "
                            "(lower(trim(category)), lower(trim(subcategory)), lower(trim(sub_subcategory)), id)"
                        )
                    )
                    conn.commit()
            logger.info("✅ ix_products_active_cat_path_lower ensured")
            return True
        except Exception as e:
            logger.warning("migrate_product_category_text_lower_index: %s", e)
            return True

    def migrate_product_listing_default_index(self) -> bool:
        """Index cho sort mặc định của listing/PDP-related trên 100k SP: (is_active, id DESC)."""
        try:
            inspector = inspect(engine)
            if "products" not in inspector.get_table_names():
                return True
            with engine.connect() as conn:
                if IS_POSTGRESQL:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_active_id_desc "
                            "ON products (is_active, id DESC) "
                            "WHERE is_active IS TRUE"
                        )
                    )
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_active_created_at_desc "
                            "ON products (is_active, created_at DESC) "
                            "WHERE is_active IS TRUE"
                        )
                    )
                else:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_active_id_desc "
                            "ON products (is_active, id DESC)"
                        )
                    )
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_active_created_at_desc "
                            "ON products (is_active, created_at DESC)"
                        )
                    )
                conn.commit()
            logger.info("✅ ix_products_active_id_desc / ix_products_active_created_at_desc ensured")
            return True
        except Exception as e:
            logger.warning("migrate_product_listing_default_index: %s", e)
            return True

    def migrate_product_price_filter_index(self) -> bool:
        """
        Index cho lọc theo khoảng giá (`min_price`/`max_price`) trên listing danh mục — thiếu
        index này Postgres phải Seq Scan/Bitmap toàn bộ SP đã lọc theo category (có thể hàng
        nghìn dòng) mỗi lần đổi bộ lọc giá, làm chậm cảm giác "bấm là ra kết quả".
        """
        try:
            inspector = inspect(engine)
            if "products" not in inspector.get_table_names():
                return True
            if IS_POSTGRESQL:
                with engine.connect() as conn:
                    conn = conn.execution_options(isolation_level="AUTOCOMMIT")
                    conn.execute(
                        text(
                            "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
                            "ix_products_active_price ON products (is_active, price) "
                            "WHERE is_active IS TRUE"
                        )
                    )
            else:
                with engine.connect() as conn:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_active_price "
                            "ON products (is_active, price)"
                        )
                    )
                    conn.commit()
            logger.info("✅ ix_products_active_price ensured")
            return True
        except Exception as e:
            logger.warning("migrate_product_price_filter_index: %s", e)
            return True

    def migrate_product_warehouse_clearance_lookup_index(self) -> bool:
        """
        Index cho subquery EXISTS «còn hàng kho thanh lý thay SP hết hàng nguồn» (storefront
        visibility, PDP-related «bán chạy tương tự» / «tương tự»): mỗi dòng khớp category/subcategory
        đang phải Seq Scan lại TOÀN BẢNG products (is_warehouse_clearance=true) — rất chậm khi listing
        có nhiều SP hết hàng nguồn. Bảng kho thanh lý chỉ vài trăm dòng → partial index thu hẹp
        Seq Scan hàng chục nghìn dòng xuống còn phạm vi kho thanh lý, không đổi kết quả truy vấn.
        """
        try:
            inspector = inspect(engine)
            if "products" not in inspector.get_table_names():
                return True
            if IS_POSTGRESQL:
                # CONCURRENTLY tránh khóa ghi products khi VPS đang phục vụ shop.
                # Predicate dùng "= true" (không phải IS TRUE) — khớp đúng SQL SQLAlchemy sinh ra
                # (Product.is_warehouse_clearance == True) để Postgres nhận diện được partial index.
                with engine.connect() as conn:
                    conn = conn.execution_options(isolation_level="AUTOCOMMIT")
                    conn.execute(text("SET lock_timeout = '0'"))
                    conn.execute(text("SET statement_timeout = '0'"))
                    conn.execute(
                        text(
                            "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
                            "ix_products_wh_clearance_base_sku_lookup "
                            "ON products (base_sku, product_id) "
                            "WHERE is_warehouse_clearance = true AND is_active = true"
                        )
                    )
            else:
                with engine.connect() as conn:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_wh_clearance_base_sku_lookup "
                            "ON products (base_sku, product_id)"
                        )
                    )
                    conn.commit()
            logger.info("✅ ix_products_wh_clearance_base_sku_lookup ensured")
            return True
        except Exception as e:
            logger.warning("migrate_product_warehouse_clearance_lookup_index: %s", e)
            return True

    def migrate_product_storefront_count_indexes(self) -> bool:
        """
        Index COUNT listing / kho-sale / danh mục: planner đang Seq Scan cả bảng + EXISTS
        kho thanh lý (ix_products_wh_clearance_base_sku_lookup idx_scan=0 vì OR + LIKE
        product_id và thiếu predicate available > 0). Partial index nhỏ hơn, khớp SQL
        storefront_sellable_expr — không đổi số SP / giá / tồn.
        """
        try:
            inspector = inspect(engine)
            if "products" not in inspector.get_table_names():
                return True
            statements = (
                (
                    "ix_products_wh_clearance_sellable_base_sku",
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
                    "ix_products_wh_clearance_sellable_base_sku "
                    "ON products (base_sku) "
                    "WHERE is_warehouse_clearance = true AND is_active = true "
                    "AND COALESCE(available, 0) > 0",
                    "CREATE INDEX IF NOT EXISTS ix_products_wh_clearance_sellable_base_sku "
                    "ON products (base_sku)",
                ),
                (
                    "ix_products_wh_clearance_sellable_product_id",
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
                    "ix_products_wh_clearance_sellable_product_id "
                    "ON products (product_id varchar_pattern_ops) "
                    "WHERE is_warehouse_clearance = true AND is_active = true "
                    "AND COALESCE(available, 0) > 0",
                    "CREATE INDEX IF NOT EXISTS ix_products_wh_clearance_sellable_product_id "
                    "ON products (product_id)",
                ),
                (
                    "ix_products_storefront_cat_path_eq",
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
                    "ix_products_storefront_cat_path_eq "
                    "ON products ("
                    "lower(trim(category)), lower(trim(subcategory)), "
                    "lower(trim(sub_subcategory)), id) "
                    "WHERE is_active = true "
                    "AND (is_warehouse_clearance = false OR is_warehouse_clearance IS NULL)",
                    "CREATE INDEX IF NOT EXISTS ix_products_storefront_cat_path_eq "
                    "ON products (category, subcategory, sub_subcategory, id)",
                ),
            )
            if IS_POSTGRESQL:
                with engine.connect() as conn:
                    conn = conn.execution_options(isolation_level="AUTOCOMMIT")
                    conn.execute(text("SET lock_timeout = '0'"))
                    conn.execute(text("SET statement_timeout = '0'"))
                    for _name, pg_sql, _sqlite_sql in statements:
                        conn.execute(text(pg_sql))
            else:
                with engine.connect() as conn:
                    for _name, _pg_sql, sqlite_sql in statements:
                        conn.execute(text(sqlite_sql))
                    conn.commit()
            logger.info("✅ storefront COUNT indexes ensured")
            return True
        except Exception as e:
            logger.warning("migrate_product_storefront_count_indexes: %s", e)
            return True

    def migrate_product_incremental_sync_index(self) -> bool:
        """Index quét thay đổi catalog theo updated_at cho đồng bộ đối tác."""
        try:
            inspector = inspect(engine)
            if "products" not in inspector.get_table_names():
                return True
            if IS_POSTGRESQL:
                # CONCURRENTLY tránh chặn ghi products khi VPS đang phục vụ shop.
                with engine.connect() as conn:
                    conn = conn.execution_options(isolation_level="AUTOCOMMIT")
                    conn.execute(
                        text(
                            "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
                            "ix_products_updated_at_id ON products (updated_at ASC, id ASC)"
                        )
                    )
            else:
                with engine.connect() as conn:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_updated_at_id "
                            "ON products (updated_at ASC, id ASC)"
                        )
                    )
                    conn.commit()
            logger.info("✅ ix_products_updated_at_id ensured")
            return True
        except Exception as e:
            logger.warning("migrate_product_incremental_sync_index: %s", e)
            return True

    def migrate_order_items_product_id_index(self) -> bool:
        """
        Index `order_items.product_id`/`order_id` — thiếu index này khiến mỗi lần xóa 1 SP,
        Postgres phải quét toàn bảng order_items để thực hiện FK `ON DELETE SET NULL`, gây
        chậm nghiêm trọng (timeout 502/504) khi xóa hàng loạt SP hết hàng ở admin.
        Dùng CONCURRENTLY để không khóa ghi bảng order_items lúc build index trên site đang chạy.
        """
        try:
            inspector = inspect(engine)
            if "order_items" not in inspector.get_table_names():
                return True
            if not IS_POSTGRESQL:
                with engine.connect() as conn:
                    conn.execute(
                        text("CREATE INDEX IF NOT EXISTS ix_order_items_product_id ON order_items (product_id)")
                    )
                    conn.execute(
                        text("CREATE INDEX IF NOT EXISTS ix_order_items_order_id ON order_items (order_id)")
                    )
                    conn.commit()
                return True

            existing = {ix["name"] for ix in inspector.get_indexes("order_items")}
            with engine.connect() as conn:
                conn = conn.execution_options(isolation_level="AUTOCOMMIT")
                if "ix_order_items_product_id" not in existing:
                    conn.execute(
                        text(
                            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_order_items_product_id "
                            "ON order_items (product_id)"
                        )
                    )
                if "ix_order_items_order_id" not in existing:
                    conn.execute(
                        text(
                            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_order_items_order_id "
                            "ON order_items (order_id)"
                        )
                    )
            logger.info("✅ ix_order_items_product_id / ix_order_items_order_id ensured")
            return True
        except Exception as e:
            logger.warning("migrate_order_items_product_id_index: %s", e)
            return True

    def migrate_product_import_cost_numeric(self) -> bool:
        """cost_cny / cost_vnd là số. Sync cũ từng map Float thành TEXT."""
        try:
            inspector = inspect(engine)
            if "products" not in inspector.get_table_names():
                return True
            cols = {c["name"]: c for c in inspector.get_columns("products")}
            with engine.connect() as conn:
                for name in ("cost_cny", "cost_vnd"):
                    col = cols.get(name)
                    if col is None:
                        sql_type = "DOUBLE PRECISION" if IS_POSTGRESQL else "REAL"
                        conn.execute(text(f"ALTER TABLE products ADD COLUMN {name} {sql_type}"))
                        conn.commit()
                        continue
                    type_name = str(col["type"]).upper()
                    if any(tok in type_name for tok in ("DOUBLE", "FLOAT", "REAL", "NUMERIC", "INT")):
                        continue
                    if not IS_POSTGRESQL:
                        logger.warning("products.%s is %s; skip type change on this dialect", name, type_name)
                        continue
                    conn.execute(
                        text(
                            f"ALTER TABLE products ALTER COLUMN {name} TYPE DOUBLE PRECISION "
                            f"USING CASE WHEN {name} IS NULL OR btrim({name}::text) = '' THEN NULL "
                            f"ELSE {name}::double precision END"
                        )
                    )
                    conn.commit()
                    logger.info("products.%s converted to double precision", name)
            return True
        except Exception as e:
            logger.warning("migrate_product_import_cost_numeric: %s", e)
            return True

    def migrate_product_search_document_trgm(self) -> bool:
        """Cột search_document + backfill + index pg_trgm (Postgres)."""
        try:
            from app.services.product_search_document import assign_search_document_to_product

            inspector = inspect(engine)
            if "products" not in inspector.get_table_names():
                return True

            cols = {c["name"] for c in inspector.get_columns("products")}
            if "search_document" not in cols:
                with engine.connect() as conn:
                    if IS_POSTGRESQL:
                        conn.execute(text("ALTER TABLE products ADD COLUMN search_document TEXT"))
                    else:
                        conn.execute(text("ALTER TABLE products ADD COLUMN search_document TEXT"))
                    conn.commit()
                logger.info("✅ products.search_document column added")

            from app.db.session import SessionLocal

            batch_size = 500
            updated_total = 0
            db = SessionLocal()
            try:
                while True:
                    rows = (
                        db.query(Product)
                        .filter(
                            (Product.search_document.is_(None))
                            | (Product.search_document == "")
                        )
                        .limit(batch_size)
                        .all()
                    )
                    if not rows:
                        break
                    for row in rows:
                        assign_search_document_to_product(row)
                    db.commit()
                    updated_total += len(rows)
                    if updated_total % 2000 == 0 or len(rows) < batch_size:
                        logger.info(
                            "… search_document backfill: %s rows",
                            updated_total,
                        )
            finally:
                db.close()

            if updated_total:
                logger.info("✅ search_document backfill: %s product(s)", updated_total)

            if IS_POSTGRESQL:
                with engine.connect() as conn:
                    conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_products_search_document_trgm "
                            "ON products USING gin (search_document gin_trgm_ops)"
                        )
                    )
                    conn.commit()
                logger.info("✅ ix_products_search_document_trgm (pg_trgm) ensured")
            return True
        except Exception as e:
            logger.warning("migrate_product_search_document_trgm: %s", e)
            return True

    def migrate_order_items_search_text(self) -> bool:
        """Chuẩn hóa mô tả/màu/size của dòng đơn cũ để tìm theo chữ (chỉ chạy trên dòng chưa có)."""
        try:
            from app.services.order_item_search import backfill_search_text

            with engine.connect() as conn:
                updated = backfill_search_text(conn)
            if updated:
                logger.info("✅ order_items.search_text backfill: %s dòng", updated)
            return True
        except Exception as e:
            logger.warning("migrate_order_items_search_text: %s", e)
            return True

    def migrate_strip_oos_source_variants_with_warehouse(self) -> bool:
        """Một lần: SP gốc đang hết nguồn nhưng còn kho thanh lý thì cất và xóa colors/sizes."""
        backfill_name = "strip_oos_source_variants_warehouse_v1"
        try:
            inspector = inspect(engine)
            if "products" not in inspector.get_table_names():
                return True
            cols = {c["name"] for c in inspector.get_columns("products")}
            if "source_variant_snapshot" not in cols:
                logger.warning("products.source_variant_snapshot missing; skip variant backfill")
                return True
            with engine.connect() as conn:
                done = conn.execute(
                    text(
                        "SELECT 1 FROM migration_history "
                        "WHERE migration_name = :name AND status = 'SUCCESS' LIMIT 1"
                    ),
                    {"name": backfill_name},
                ).first()
            if done:
                return True
            from app.db.session import SessionLocal
            from app.services.source_variant_oos import backfill_oos_parents_with_warehouse_stock

            db = SessionLocal()
            try:
                changed = backfill_oos_parents_with_warehouse_stock(db)
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
            self.log_migration(backfill_name, "SUCCESS", f"stripped={changed}")
            logger.info("strip oos source variants with warehouse: %s", changed)
            return True
        except Exception as e:
            logger.warning("migrate_strip_oos_source_variants_with_warehouse: %s", e)
            return True

    def migrate_all_tables(self) -> Dict[str, bool]:
        """Chạy tất cả migrations cần thiết"""
        results = {}
        
        # 1. Migration cho sub_subcategory
        results['add_sub_subcategory'] = self.migrate_add_sub_subcategory()
        # 2. Bảng orders
        results['orders_add_order_code'] = self.migrate_orders_add_order_code()
        # 3. Bảng order_items (unit_price, ...)
        results['order_items_sync_columns'] = self.migrate_order_items_sync_columns()
        results['order_items_product_id_nullable'] = self.migrate_order_items_product_id_nullable()
        results['variant_label_column_widths'] = self.migrate_variant_label_column_widths()
        results['order_fulfillment_backfill'] = self.migrate_order_fulfillment_backfill()
        results['repair_polluted_order_item_sku_snapshots'] = self.migrate_repair_polluted_order_item_sku_snapshots()
        results['order_fulfillment_indexes'] = self.migrate_order_fulfillment_indexes()
        results['order_status_overrides_create'] = self._create_table_if_not_exists(
            "order_status_overrides", OrderStatusOverride
        )
        results['order_revisions_create'] = self._create_table_if_not_exists(
            "order_revisions", OrderRevision
        )
        # 4. Chuẩn hóa enum (tên -> value) để tránh LookupError khi đọc
        results['orders_enum_values'] = self.migrate_orders_enum_values()
        # 5. Bảng product_questions (is_imported, ...)
        results['product_questions_sync_columns'] = self._sync_table_columns("product_questions", ProductQuestion)
        # 6. Bảng product_question_useful_votes (bình chọn hữu ích)
        results['product_question_useful_votes_create'] = self._create_table_if_not_exists(
            "product_question_useful_votes", ProductQuestionUsefulVote
        )
        # 7. Bảng product_reviews (đánh giá sản phẩm)
        results['product_reviews_create'] = self._create_table_if_not_exists(
            "product_reviews", ProductReview
        )
        results['product_review_useful_votes_create'] = self._create_table_if_not_exists(
            "product_review_useful_votes", ProductReviewUsefulVote
        )
        results['product_reviews_sync_columns'] = self._sync_table_columns("product_reviews", ProductReview)
        results['notifications_sync_columns'] = self._sync_table_columns(
            "notifications", Notification
        )
        results['hardening_reconcile_readiness'] = self.migrate_hardening_unique_indexes()
        # 8. Bảng categories/products (taxonomy + product metadata)
        results['categories_sync_columns'] = self._sync_table_columns("categories", Category)
        results['categories_rating_group_unique'] = self.migrate_category_rating_group_unique()
        results['products_sync_columns'] = self._sync_table_columns("products", Product)
        results['strip_oos_source_variants_with_warehouse'] = (
            self.migrate_strip_oos_source_variants_with_warehouse()
        )
        results['product_import_cost_numeric'] = self.migrate_product_import_cost_numeric()
        results['product_deletions_create'] = self._create_table_if_not_exists(
            "product_deletions", ProductDeletion
        )
        results['product_deletions_sync_columns'] = self._sync_table_columns(
            "product_deletions", ProductDeletion
        )
        results['pending_bunny_deletes_create'] = self._create_table_if_not_exists(
            "pending_bunny_deletes", PendingBunnyDelete
        )
        results['pending_bunny_deletes_sync_columns'] = self._sync_table_columns(
            "pending_bunny_deletes", PendingBunnyDelete
        )
        results['products_incremental_sync_index'] = self.migrate_product_incremental_sync_index()
        results['product_import_drafts_create'] = self._create_table_if_not_exists(
            "product_import_drafts", ProductImportDraft
        )
        results['product_import_drafts_sync'] = self._sync_table_columns(
            "product_import_drafts", ProductImportDraft
        )
        results['listing_import_queue_snapshots_create'] = self._create_table_if_not_exists(
            "listing_import_queue_snapshots", ListingImportQueueSnapshot
        )
        results['listing_import_queue_snapshots_sync'] = self._sync_table_columns(
            "listing_import_queue_snapshots", ListingImportQueueSnapshot
        )
        results['listing_import_queue_revocations_create'] = self._create_table_if_not_exists(
            "listing_import_queue_revocations", ListingImportQueueRevocation
        )
        results['listing_import_queue_revocations_sync'] = self._sync_table_columns(
            "listing_import_queue_revocations", ListingImportQueueRevocation
        )
        # 9. category_seo_meta.seo_body (đoạn văn SEO 150-300 từ)
        results['category_seo_meta_seo_body'] = self.migrate_category_seo_meta_seo_body()
        results['category_seo_gemini_targets_create'] = self._create_table_if_not_exists(
            "category_seo_gemini_targets", CategorySeoGeminiTarget
        )
        results['category_seo_settings_create'] = self._create_table_if_not_exists(
            "category_seo_settings", CategorySeoSettings
        )
        results['category_seo_settings_seed'] = self._seed_category_seo_settings_singleton()
        # 10. search_mappings
        results['search_mappings_create'] = self._create_table_if_not_exists(
            "search_mappings", SearchMapping
        )
        # 11. search_logs
        results['search_logs_create'] = self._create_table_if_not_exists(
            "search_logs", SearchLog
        )
        # 12. users: bỏ NOT NULL các cột tùy chọn (Gmail, email-OTP) — gộp phone, date_of_birth, …
        results['users_optional_nullable'] = self.migrate_users_optional_columns_nullable()
        # 13. Web Push (PWA)
        results['user_push_subscriptions'] = self._create_table_if_not_exists(
            "user_push_subscriptions", UserPushSubscription
        )
        results['email_login_challenges'] = self._create_table_if_not_exists(
            "email_login_challenges", EmailLoginChallenge
        )
        results['email_login_challenges_sync_columns'] = self._sync_table_columns(
            "email_login_challenges", EmailLoginChallenge
        )
        results['email_trusted_devices'] = self._create_table_if_not_exists(
            "email_trusted_devices", EmailTrustedDevice
        )
        results['email_trusted_devices_sync_columns'] = self._sync_table_columns(
            "email_trusted_devices", EmailTrustedDevice
        )
        results['auth_action_challenges'] = self._create_table_if_not_exists(
            "auth_action_challenges", AuthActionChallenge
        )
        results['auth_action_challenges_sync_columns'] = self._sync_table_columns(
            "auth_action_challenges", AuthActionChallenge
        )
        results['auth_action_challenges_public_ids'] = self.migrate_auth_action_challenge_public_ids()
        results['admin_trusted_devices'] = self._create_table_if_not_exists(
            "admin_trusted_devices", AdminTrustedDevice
        )
        results['admin_trusted_devices_sync_columns'] = self._sync_table_columns(
            "admin_trusted_devices", AdminTrustedDevice
        )
        # 14. bank_accounts: mã NH + URL mẫu QR SePay/VietQR
        results['bank_accounts_sync_columns'] = self._sync_table_columns("bank_accounts", BankAccount)
        results['deposit_settings_sync_columns'] = self._sync_table_columns(
            "deposit_settings", DepositSettings
        )
        # 14b. admin_users: linked_user_id, granular_permissions (+ sync cột khác theo model); index unique linked_user_id
        results['admin_users_sync_columns'] = self._sync_table_columns("admin_users", AdminUser)
        results['admin_users_linked_unique_index'] = self.migrate_admin_users_linked_user_unique_index()
        # 15. Hành vi khách (phiên trình duyệt), gộp vào user khi đăng nhập
        results['guest_product_views'] = self._create_table_if_not_exists("guest_product_views", GuestProductView)
        results['guest_favorites'] = self._create_table_if_not_exists("guest_favorites", GuestFavorite)
        results['guest_search_history'] = self._create_table_if_not_exists("guest_search_history", GuestSearchHistory)
        # 16. Mã nhúng site (GA4, GTM, Pixel, Zalo…)
        results['site_embed_codes'] = self._create_table_if_not_exists("site_embed_codes", SiteEmbedCode)
        results['site_embed_codes_sync'] = self._sync_table_columns("site_embed_codes", SiteEmbedCode)
        # 17. category_final_mappings.apply_to_future_imports (mapping form admin = one-shot; import/cây chỉ dùng rule bật cờ)
        results['category_final_mappings_apply_future'] = self.migrate_category_final_mappings_apply_future_imports()
        # 18. Payments: transfer_content (SePay luồng B — pending khớp webhook)
        results['payments_sync_columns'] = self._sync_table_columns("payments", Payment)
        # 19. category_final_mappings.restrict_product_ids (tuỳ chọn: chỉ map một số product_id)
        results['category_final_mappings_sync'] = self._sync_table_columns("category_final_mappings", CategoryFinalMapping)
        results['source_stock_worker_state_create'] = self._create_table_if_not_exists(
            "source_stock_worker_state", SourceStockWorkerState
        )
        results['source_stock_worker_state_seed'] = self.migrate_source_stock_worker_state_seed_row()
        results['source_stock_worker_state_sync'] = self._sync_table_columns(
            "source_stock_worker_state", SourceStockWorkerState
        )
        results['admin_feature_test_settings_create'] = self._create_table_if_not_exists(
            "admin_feature_test_settings", AdminFeatureTestSetting
        )
        results['admin_feature_test_settings_sync'] = self._sync_table_columns(
            "admin_feature_test_settings", AdminFeatureTestSetting
        )
        results['admin_feature_test_site_sale_expires_tz'] = (
            self.migrate_admin_feature_test_site_sale_expires_timestamptz()
        )
        from app.models.home_hero_category_group import HomeHeroCategoryGroup

        results['home_hero_category_groups_create'] = self._create_table_if_not_exists(
            "home_hero_category_groups", HomeHeroCategoryGroup
        )
        results['home_hero_category_groups_sync'] = self._sync_table_columns(
            "home_hero_category_groups", HomeHeroCategoryGroup
        )
        results['affiliate_profiles_create'] = self._create_table_if_not_exists(
            "affiliate_profiles", AffiliateProfile
        )
        results['affiliate_applications_create'] = self._create_table_if_not_exists(
            "affiliate_applications", AffiliateApplication
        )
        results['affiliate_applications_sync'] = self._sync_table_columns(
            "affiliate_applications", AffiliateApplication
        )
        results['user_wallets_create'] = self._create_table_if_not_exists("user_wallets", UserWallet)
        results['wallet_transactions_create'] = self._create_table_if_not_exists(
            "wallet_transactions", WalletTransaction
        )
        results['affiliate_commissions_create'] = self._create_table_if_not_exists(
            "affiliate_commissions", AffiliateCommission
        )
        results['user_bank_accounts_create'] = self._create_table_if_not_exists(
            "user_bank_accounts", UserBankAccount
        )
        results['user_bank_accounts_sync'] = self._sync_table_columns(
            "user_bank_accounts", UserBankAccount
        )
        results['affiliate_bank_account_otps_create'] = self._create_table_if_not_exists(
            "affiliate_bank_account_otps", AffiliateBankAccountOtp
        )
        results['affiliate_bank_account_otps_sync'] = self._sync_table_columns(
            "affiliate_bank_account_otps", AffiliateBankAccountOtp
        )
        results['wallet_withdrawals_create'] = self._create_table_if_not_exists(
            "wallet_withdrawals", WalletWithdrawal
        )
        results['affiliate_settings_create'] = self._create_table_if_not_exists(
            "affiliate_settings", AffiliateSettings
        )
        results['affiliate_settings_seed'] = self._seed_affiliate_settings_singleton()
        results['affiliate_settings_sync'] = self._sync_table_columns(
            "affiliate_settings", AffiliateSettings
        )
        results['orders_affiliate_sync'] = self._sync_table_columns("orders", Order)
        results['orders_external_ref_unique'] = self.migrate_orders_external_ref_unique()
        results['external_order_sources_sync'] = self.migrate_external_order_sources_sync()
        results['affiliate_commission_repair'] = self._repair_premature_commission_confirmations()
        results['order_shipment_events_create'] = self._create_table_if_not_exists(
            "order_shipment_events", OrderShipmentEvent
        )
        results['ems_shipping_records_create'] = self._create_table_if_not_exists(
            "ems_shipping_records", EmsShippingRecord
        )
        results['ems_shipping_records_sync'] = self._sync_table_columns(
            "ems_shipping_records", EmsShippingRecord
        )
        results['ems_shop_return_received_backfill'] = self.migrate_ems_shop_return_received_backfill()
        results['ems_shipping_import_batches_create'] = self._create_table_if_not_exists(
            "ems_shipping_import_batches", EmsShippingImportBatch
        )
        results['ems_shipping_import_batches_sync'] = self._sync_table_columns(
            "ems_shipping_import_batches", EmsShippingImportBatch
        )
        results['ems_shipping_import_batch_rows_create'] = self._create_table_if_not_exists(
            "ems_shipping_import_batch_rows", EmsShippingImportBatchRow
        )
        results['ems_shipping_import_batch_rows_sync'] = self._sync_table_columns(
            "ems_shipping_import_batch_rows", EmsShippingImportBatchRow
        )
        results['ems_cod_settlement_batches_create'] = self._create_table_if_not_exists(
            "ems_cod_settlement_batches", EmsCodSettlementBatch
        )
        results['ems_cod_settlement_rows_create'] = self._create_table_if_not_exists(
            "ems_cod_settlement_rows", EmsCodSettlementRow
        )
        results['ems_freight_settlement_batches_create'] = self._create_table_if_not_exists(
            "ems_freight_settlement_batches", EmsFreightSettlementBatch
        )
        results['ems_freight_settlement_batches_sync'] = self._sync_table_columns(
            "ems_freight_settlement_batches", EmsFreightSettlementBatch
        )
        results['ems_freight_settlement_rows_create'] = self._create_table_if_not_exists(
            "ems_freight_settlement_rows", EmsFreightSettlementRow
        )
        results['order_shipment_backfill'] = self._backfill_order_shipment_timelines()
        results['ems_cod_paid_sanitize'] = self._sanitize_ems_cod_paid_without_settlement()
        results['ems_product_code_sanitize'] = self._sanitize_invalid_ems_product_codes()
        results['promotions_create'] = self._create_table_if_not_exists("promotions", Promotion)
        results['promotion_usages_create'] = self._create_table_if_not_exists(
            "promotion_usages", PromotionUsage
        )
        results['promotions_sync_columns'] = self._sync_table_columns("promotions", Promotion)
        results['user_promotion_grants_create'] = self._create_table_if_not_exists(
            "user_promotion_grants", UserPromotionGrant
        )
        from app.models.customer_reminder import CustomerReminderLog

        results['customer_reminder_logs_create'] = self._create_table_if_not_exists(
            "customer_reminder_logs", CustomerReminderLog
        )
        from app.models.email_outbox import EmailOutbox

        results['email_outbox_create'] = self._create_table_if_not_exists("email_outbox", EmailOutbox)
        results['promotion_usages_sync'] = self._sync_table_columns("promotion_usages", PromotionUsage)
        results['welcome_promo_seed'] = self._seed_welcome_promotion()
        results['welcome_grants_backfill'] = self._backfill_welcome_promotion_grants()
        from app.models.sale_calendar import SaleCalendarMonthRule, SaleCalendarSettings

        results['sale_calendar_settings_create'] = self._create_table_if_not_exists(
            "sale_calendar_settings", SaleCalendarSettings
        )
        results['sale_calendar_month_rules_create'] = self._create_table_if_not_exists(
            "sale_calendar_month_rules", SaleCalendarMonthRule
        )
        results['sale_calendar_flash_sale_enabled'] = self.migrate_sale_calendar_flash_sale_enabled()
        results['sale_calendar_settings_sync'] = self._sync_table_columns(
            "sale_calendar_settings", SaleCalendarSettings
        )
        results['sale_calendar_settings_date_columns'] = self.migrate_sale_calendar_settings_date_columns()
        results['sale_calendar_seed'] = self._seed_sale_calendar_defaults()

        results['newsletter_subscribers_create'] = self._create_table_if_not_exists(
            "newsletter_subscribers", NewsletterSubscriber
        )
        results['newsletter_subscribers_sync'] = self._sync_table_columns(
            "newsletter_subscribers", NewsletterSubscriber
        )

        results['marketing_email_suppressions_create'] = self._create_table_if_not_exists(
            "marketing_email_suppressions", MarketingEmailSuppression
        )
        results['marketing_email_suppressions_sync'] = self._sync_table_columns(
            "marketing_email_suppressions", MarketingEmailSuppression
        )
        results['marketing_banner_assets_create'] = self._create_table_if_not_exists(
            "marketing_banner_assets", MarketingBannerAsset
        )
        results['marketing_banner_assets_sync'] = self._sync_table_columns(
            "marketing_banner_assets", MarketingBannerAsset
        )
        results['marketing_icon_assets_create'] = self._create_table_if_not_exists(
            "marketing_icon_assets", MarketingIconAsset
        )
        results['marketing_icon_assets_sync'] = self._sync_table_columns(
            "marketing_icon_assets", MarketingIconAsset
        )

        from app.models.listing_facet_cache import ListingFacetCache
        from app.models.product_outfit_pick import ProductOutfitPick
        from app.models.product_outfit_visual import ProductOutfitVisual

        from app.models.order_image_vector import OrderImageVector

        results['order_image_vectors_create'] = self._create_table_if_not_exists(
            "order_image_vectors", OrderImageVector
        )
        results['order_image_vectors_sync'] = self._sync_table_columns(
            "order_image_vectors", OrderImageVector
        )
        results['product_outfit_visuals_create'] = self._create_table_if_not_exists(
            "product_outfit_visuals", ProductOutfitVisual
        )
        results['product_outfit_visuals_sync'] = self._sync_table_columns(
            "product_outfit_visuals", ProductOutfitVisual
        )
        results['product_outfit_picks_create'] = self._create_table_if_not_exists(
            "product_outfit_picks", ProductOutfitPick
        )
        results['product_outfit_picks_sync'] = self._sync_table_columns(
            "product_outfit_picks", ProductOutfitPick
        )

        results['listing_facet_cache_create'] = self._create_table_if_not_exists(
            "listing_facet_cache", ListingFacetCache
        )
        results['listing_facet_cache_sync'] = self._sync_table_columns(
            "listing_facet_cache", ListingFacetCache
        )

        results['same_shop_recommendation_indexes'] = self.migrate_same_shop_recommendation_indexes()
        results['product_view_traffic_indexes'] = self.migrate_product_view_traffic_indexes()
        results['product_category_active_index'] = self.migrate_product_category_active_index()
        results['product_category_text_lower_index'] = self.migrate_product_category_text_lower_index()
        results['product_listing_default_index'] = self.migrate_product_listing_default_index()
        results['product_price_filter_index'] = self.migrate_product_price_filter_index()
        results['product_warehouse_clearance_lookup_index'] = (
            self.migrate_product_warehouse_clearance_lookup_index()
        )
        results['product_storefront_count_indexes'] = (
            self.migrate_product_storefront_count_indexes()
        )
        results['order_items_product_id_index'] = self.migrate_order_items_product_id_index()
        results['product_search_document_trgm'] = self.migrate_product_search_document_trgm()
        results['order_items_search_text'] = self.migrate_order_items_search_text()

        from app.models.home_recommendation_snapshot import UserHomeRecommendationSnapshot

        results['user_home_recommendation_snapshots_create'] = self._create_table_if_not_exists(
            "user_home_recommendation_snapshots", UserHomeRecommendationSnapshot
        )
        results['user_home_recommendation_snapshots_sync'] = self._sync_table_columns(
            "user_home_recommendation_snapshots", UserHomeRecommendationSnapshot
        )

        from app.models.guest_home_recommendation_snapshot import GuestHomeRecommendationSnapshot

        results['guest_home_recommendation_snapshots_create'] = self._create_table_if_not_exists(
            "guest_home_recommendation_snapshots", GuestHomeRecommendationSnapshot
        )
        results['guest_home_recommendation_snapshots_sync'] = self._sync_table_columns(
            "guest_home_recommendation_snapshots", GuestHomeRecommendationSnapshot
        )

        from app.models.user_cohort_view_pool_cache import UserCohortViewPoolCache

        results['user_cohort_view_pool_cache_create'] = self._create_table_if_not_exists(
            "user_cohort_view_pool_cache", UserCohortViewPoolCache
        )
        results['user_cohort_view_pool_cache_sync'] = self._sync_table_columns(
            "user_cohort_view_pool_cache", UserCohortViewPoolCache
        )

        from app.models.product_search_cache import ProductSearchCache

        results['product_search_cache_create'] = self._create_table_if_not_exists(
            "product_search_cache", ProductSearchCache
        )
        results['product_search_cache_sync'] = self._sync_table_columns(
            "product_search_cache", ProductSearchCache
        )
        results['product_search_cache_permanent'] = self.migrate_product_search_cache_permanent()

        from app.models.category_menu_cache import CategoryMenuCache

        results['category_menu_cache_create'] = self._create_table_if_not_exists(
            "category_menu_cache", CategoryMenuCache
        )
        results['category_menu_cache_sync'] = self._sync_table_columns(
            "category_menu_cache", CategoryMenuCache
        )

        from app.models.vps_backup import VpsBackupSettings, VpsBackupRun

        results['vps_backup_settings_create'] = self._create_table_if_not_exists(
            "vps_backup_settings", VpsBackupSettings
        )
        results['vps_backup_settings_sync'] = self._sync_table_columns(
            "vps_backup_settings", VpsBackupSettings
        )
        results['vps_backup_runs_create'] = self._create_table_if_not_exists(
            "vps_backup_runs", VpsBackupRun
        )
        results['vps_backup_runs_sync'] = self._sync_table_columns(
            "vps_backup_runs", VpsBackupRun
        )

        from app.models.ad_spend import AdSpendSettings

        results['ad_spend_settings_create'] = self._create_table_if_not_exists(
            "ad_spend_settings", AdSpendSettings
        )
        results['ad_spend_settings_sync'] = self._sync_table_columns(
            "ad_spend_settings", AdSpendSettings
        )
        from app.models.ad_spend import AdSpendOrderCost

        results['ad_spend_order_costs_create'] = self._create_table_if_not_exists(
            "ad_spend_order_costs", AdSpendOrderCost
        )
        results['ad_spend_order_costs_sync'] = self._sync_table_columns(
            "ad_spend_order_costs", AdSpendOrderCost
        )

        from app.models.ladipage import Ladipage, LadipageSection

        results['ladipages_create'] = self._create_table_if_not_exists("ladipages", Ladipage)
        results['ladipages_sync'] = self._sync_table_columns("ladipages", Ladipage)
        results['ladipage_sections_create'] = self._create_table_if_not_exists(
            "ladipage_sections", LadipageSection
        )
        results['ladipage_sections_sync'] = self._sync_table_columns(
            "ladipage_sections", LadipageSection
        )

        from app.models.guest_behavior import GuestProfileHint

        results['guest_profile_hints_create'] = self._create_table_if_not_exists(
            "guest_profile_hints", GuestProfileHint
        )
        results['guest_profile_hints_sync'] = self._sync_table_columns(
            "guest_profile_hints", GuestProfileHint
        )

        from app.models.guest_cohort_view_pool_cache import GuestCohortPoolCache

        results['guest_cohort_view_pool_cache_create'] = self._create_table_if_not_exists(
            "guest_cohort_view_pool_cache", GuestCohortPoolCache
        )
        results['guest_cohort_view_pool_cache_sync'] = self._sync_table_columns(
            "guest_cohort_view_pool_cache", GuestCohortPoolCache
        )

        from app.models.taxonomy_settings import TaxonomySettings

        results['taxonomy_settings_create'] = self._create_table_if_not_exists(
            "taxonomy_settings", TaxonomySettings
        )
        results['taxonomy_settings_sync'] = self._sync_table_columns(
            "taxonomy_settings", TaxonomySettings
        )
        results['taxonomy_settings_seed'] = self._seed_taxonomy_settings_singleton()

        from app.models.shop_size_laundry_poster import ShopCat2SizeLaundryPoster

        results['shop_cat2_size_laundry_posters_create'] = self._create_table_if_not_exists(
            "shop_cat2_size_laundry_posters", ShopCat2SizeLaundryPoster
        )
        results['shop_cat2_size_laundry_posters_sync'] = self._sync_table_columns(
            "shop_cat2_size_laundry_posters", ShopCat2SizeLaundryPoster
        )

        from app.models.holiday_theme_setting import HolidayThemeSetting

        results['holiday_theme_settings_create'] = self._create_table_if_not_exists(
            "holiday_theme_settings", HolidayThemeSetting
        )
        results['holiday_theme_settings_sync'] = self._sync_table_columns(
            "holiday_theme_settings", HolidayThemeSetting
        )

        from app.models.holiday_occasion_setting import HolidayOccasionSetting

        results['holiday_occasion_settings_create'] = self._create_table_if_not_exists(
            "holiday_occasion_settings", HolidayOccasionSetting
        )
        results['holiday_occasion_settings_sync'] = self._sync_table_columns(
            "holiday_occasion_settings", HolidayOccasionSetting
        )
        results['hot_storefront_and_order_indexes'] = (
            self.migrate_hot_storefront_and_order_indexes()
        )

        return results

    def migrate_hot_storefront_and_order_indexes(self) -> bool:
        """
        Bổ sung các index nóng phát hiện từ pg_stat_user_tables / pg_stat_activity trên VPS:
        - ladipages: tra cứu ladipage 1 SP theo product_ids[0] (trước đây Seq Scan 46k dòng / query)
          và lọc danh sách status + published_at.
        - product_reviews / product_questions: lọc theo ("group", product_id, is_active) giúp BitmapOr
          thay vì Seq Scan 18k dòng trên mỗi PDP.
        - orders: lọc/sắp xếp theo (status, created_at DESC), deposit_paid_at DESC, (user_id, created_at DESC),
          payment_status phục vụ trang /admin/orders & /admin/orders/unshipped.
        - categories: lọc theo (level, lower(name)).
        """
        try:
            inspector = inspect(engine)
            existing_tables = set(inspector.get_table_names())
        except Exception as exc:
            logger.warning("migrate_hot_storefront_and_order_indexes inspect failed: %s", exc)
            return True

        # (table_name, index_name, pg_sql, sqlite_sql_or_none)
        index_specs = (
            (
                "ladipages",
                "ix_ladipages_single_product_id0",
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_ladipages_single_product_id0 "
                "ON ladipages ((jsonb_extract_path_text(product_ids::jsonb, '0'))) "
                "WHERE source_type = 'products'",
                None,
            ),
            (
                "ladipages",
                "ix_ladipages_status_published_at",
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_ladipages_status_published_at "
                "ON ladipages (status, published_at DESC)",
                "CREATE INDEX IF NOT EXISTS ix_ladipages_status_published_at "
                "ON ladipages (status, published_at DESC)",
            ),
            (
                "product_reviews",
                "ix_product_reviews_group_pid_active",
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_product_reviews_group_pid_active "
                "ON product_reviews (\"group\", product_id, is_active)",
                "CREATE INDEX IF NOT EXISTS ix_product_reviews_group_pid_active "
                "ON product_reviews (\"group\", product_id, is_active)",
            ),
            (
                "product_questions",
                "ix_product_questions_group_pid_active",
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_product_questions_group_pid_active "
                "ON product_questions (\"group\", product_id, is_active)",
                "CREATE INDEX IF NOT EXISTS ix_product_questions_group_pid_active "
                "ON product_questions (\"group\", product_id, is_active)",
            ),
            (
                "orders",
                "ix_orders_status_created_at",
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_status_created_at "
                "ON orders (status, created_at DESC)",
                "CREATE INDEX IF NOT EXISTS ix_orders_status_created_at "
                "ON orders (status, created_at DESC)",
            ),
            (
                "orders",
                "ix_orders_deposit_paid_at",
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_deposit_paid_at "
                "ON orders (deposit_paid_at DESC)",
                "CREATE INDEX IF NOT EXISTS ix_orders_deposit_paid_at "
                "ON orders (deposit_paid_at DESC)",
            ),
            (
                "orders",
                "ix_orders_user_id_created_at",
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_user_id_created_at "
                "ON orders (user_id, created_at DESC)",
                "CREATE INDEX IF NOT EXISTS ix_orders_user_id_created_at "
                "ON orders (user_id, created_at DESC)",
            ),
            (
                "orders",
                "ix_orders_payment_status",
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_payment_status "
                "ON orders (payment_status)",
                "CREATE INDEX IF NOT EXISTS ix_orders_payment_status "
                "ON orders (payment_status)",
            ),
            (
                "categories",
                "ix_categories_level_lower_name",
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_categories_level_lower_name "
                "ON categories (level, lower(name))",
                "CREATE INDEX IF NOT EXISTS ix_categories_level_lower_name "
                "ON categories (level, lower(name))",
            ),
        )

        if IS_POSTGRESQL:
            try:
                with engine.connect() as raw_conn:
                    conn = raw_conn.execution_options(isolation_level="AUTOCOMMIT")
                    conn.execute(text("SET lock_timeout = '0'"))
                    conn.execute(text("SET statement_timeout = '0'"))
                    for table_name, idx_name, pg_sql, _sqlite_sql in index_specs:
                        if table_name not in existing_tables:
                            continue
                        try:
                            conn.execute(text(pg_sql))
                        except Exception as exc:
                            logger.warning("skip index %s: %s", idx_name, exc)
            except Exception as exc:
                logger.warning("migrate_hot_storefront_and_order_indexes pg failed: %s", exc)
                return True
        else:
            try:
                with engine.connect() as conn:
                    for table_name, idx_name, _pg_sql, sqlite_sql in index_specs:
                        if not sqlite_sql or table_name not in existing_tables:
                            continue
                        try:
                            conn.execute(text(sqlite_sql))
                            conn.commit()
                        except Exception as exc:
                            conn.rollback()
                            logger.warning("skip sqlite index %s: %s", idx_name, exc)
            except Exception as exc:
                logger.warning("migrate_hot_storefront_and_order_indexes sqlite failed: %s", exc)
                return True

        logger.info("✅ hot storefront & order indexes ensured")
        return True

    def migrate_sale_calendar_flash_sale_enabled(self) -> bool:
        """Thêm flash_sale_enabled mặc định bật — tránh sync BOOLEAN DEFAULT FALSE tắt flash trên shop."""
        try:
            inspector = inspect(engine)
            if "sale_calendar_settings" not in inspector.get_table_names():
                return True
            columns = {col["name"] for col in inspector.get_columns("sale_calendar_settings")}
            if "flash_sale_enabled" in columns:
                return True
            with engine.begin() as conn:
                if IS_POSTGRESQL:
                    conn.execute(
                        text(
                            "ALTER TABLE sale_calendar_settings "
                            "ADD COLUMN flash_sale_enabled BOOLEAN NOT NULL DEFAULT TRUE"
                        )
                    )
                else:
                    conn.execute(
                        text(
                            "ALTER TABLE sale_calendar_settings "
                            "ADD COLUMN flash_sale_enabled BOOLEAN NOT NULL DEFAULT 1"
                        )
                    )
            logger.info("✅ sale_calendar_settings.flash_sale_enabled added (default TRUE)")
            return True
        except Exception as e:
            logger.warning("  migrate_sale_calendar_flash_sale_enabled: %s", e)
            return False

    def migrate_sale_calendar_settings_date_columns(self) -> bool:
        """Chuẩn hóa scheduled_sale_date / manual_sale_date sang DATE (cột sync cũ có thể là TEXT)."""
        if not IS_POSTGRESQL:
            return True
        try:
            with engine.connect() as conn:
                for col in ("scheduled_sale_date", "manual_sale_date"):
                    row = conn.execute(
                        text(
                            """
                            SELECT data_type
                            FROM information_schema.columns
                            WHERE table_schema = 'public'
                              AND table_name = 'sale_calendar_settings'
                              AND column_name = :col
                            """
                        ),
                        {"col": col},
                    ).fetchone()
                    if not row or str(row[0]).lower() == "date":
                        continue
                    conn.execute(
                        text(
                            f"""
                            ALTER TABLE sale_calendar_settings
                            ALTER COLUMN {col} TYPE DATE
                            USING NULLIF(TRIM({col}::text), '')::date
                            """
                        )
                    )
                    logger.info("✅ sale_calendar_settings.%s -> DATE", col)
                conn.commit()
            return True
        except Exception as e:
            logger.warning("  migrate_sale_calendar_settings_date_columns: %s", e)
            return False

    def _seed_welcome_promotion(self) -> bool:
        try:
            from app.db.session import SessionLocal
            from app.services import promotion_grants as grant_svc

            db = SessionLocal()
            try:
                grant_svc.ensure_promotion_templates(db)
                logger.info("✅ welcome_promo_seed: promotion templates ready")
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("  _seed_welcome_promotion: %s", e)
            return False

    def _seed_sale_calendar_defaults(self) -> bool:
        try:
            from app.db.session import SessionLocal
            from app.services import sale_calendar as sale_calendar_svc

            db = SessionLocal()
            try:
                sale_calendar_svc.ensure_sale_calendar_defaults(db)
                logger.info("✅ sale_calendar_seed: defaults ready")
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("  _seed_sale_calendar_defaults: %s", e)
            return False

    def _backfill_welcome_promotion_grants(self) -> bool:
        """Tặng WELCOME188 cho user cũ chưa có đơn — idempotent, chạy mỗi lần deploy."""
        try:
            from app.db.session import SessionLocal
            from app.services import promotion_grants as grant_svc

            db = SessionLocal()
            try:
                result = grant_svc.process_welcome_backfill(db)
                granted = int(result.get("granted") or 0)
                skipped = int(result.get("skipped") or 0)
                if granted:
                    logger.info(
                        "✅ welcome_grants_backfill: granted=%s skipped=%s",
                        granted,
                        skipped,
                    )
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("  _backfill_welcome_promotion_grants: %s", e)
            return False

    def _backfill_order_shipment_timelines(self) -> bool:
        try:
            from app.db.session import SessionLocal
            from app.services import order_shipment_timeline as shipment_svc

            db = SessionLocal()
            try:
                created = shipment_svc.backfill_timelines(db)
                if created:
                    logger.info("✅ order_shipment_backfill: created %s timelines", created)
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("  _backfill_order_shipment_timelines: %s", e)
            return False

    def _sanitize_ems_cod_paid_without_settlement(self) -> bool:
        """Xóa cod_paid_* ghi nhầm từ hành trình EMS — chỉ giữ khi đã import đối soát COD."""
        try:
            from app.db.session import SessionLocal
            from app.services import ems_shipment_import as ems_import_svc

            db = SessionLocal()
            try:
                fixed = ems_import_svc.sanitize_cod_paid_without_settlement(db)
                if fixed:
                    logger.info("✅ ems_cod_paid_sanitize: cleared %s records", fixed)
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("  _sanitize_ems_cod_paid_without_settlement: %s", e)
            return False

    def _sanitize_invalid_ems_product_codes(self) -> bool:
        """Xóa product_code ghi nhầm từ tên/địa chỉ — chỉ giữ MA_SP cột H."""
        try:
            from app.db.session import SessionLocal
            from app.services import ems_shipment_import as ems_import_svc

            db = SessionLocal()
            try:
                fixed = ems_import_svc.sanitize_invalid_ems_product_codes(db)
                if fixed:
                    logger.info("✅ ems_product_code_sanitize: fixed %s records", fixed)
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("  _sanitize_invalid_ems_product_codes: %s", e)
            return False

    def _repair_premature_commission_confirmations(self) -> bool:
        """Hoàn tác hoa hồng bị xác nhận sớm trước khi giao hàng (legacy bug)."""
        try:
            from app.db.session import SessionLocal
            from app.services import affiliate_wallet as affiliate_svc

            db = SessionLocal()
            try:
                fixed = affiliate_svc.repair_premature_commission_confirmations(db)
                if fixed:
                    logger.info("✅ affiliate_commission_repair: fixed %s rows", fixed)
                return True
            finally:
                db.close()
        except Exception as e:
            logger.warning("  _repair_premature_commission_confirmations: %s", e)
            return False

    def migrate_source_stock_worker_state_seed_row(self) -> bool:
        """Một hàng singleton id=1 để không cần NULL-as-default khi pause."""
        try:
            inspector = inspect(engine)
            if "source_stock_worker_state" not in inspector.get_table_names():
                return True
            with engine.connect() as conn:
                if IS_POSTGRESQL:
                    conn.execute(
                        text(
                            "INSERT INTO source_stock_worker_state (id, paused) VALUES (1, false) "
                            "ON CONFLICT (id) DO NOTHING"
                        )
                    )
                else:
                    conn.execute(
                        text("INSERT OR IGNORE INTO source_stock_worker_state (id, paused) VALUES (1, 0)")
                    )
                conn.commit()
            return True
        except Exception as e:
            logger.warning("migrate_source_stock_worker_state_seed_row: %s", e)
            return True

    def create_migration_history_table(self):
        """Tạo bảng lịch sử migration nếu chưa có"""
        try:
            with engine.connect() as conn:
                if IS_POSTGRESQL:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS migration_history (
                            id SERIAL PRIMARY KEY,
                            migration_name VARCHAR(255) NOT NULL,
                            applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            status VARCHAR(50) NOT NULL,
                            details TEXT
                        )
                    """))
                else:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS migration_history (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            migration_name VARCHAR(255) NOT NULL,
                            applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            status VARCHAR(50) NOT NULL,
                            details TEXT
                        )
                    """))
                conn.commit()
                logger.info("✅ Migration history table created/verified")
        except Exception as e:
            logger.error(f"Error creating migration table: {str(e)}")

    def log_migration(self, migration_name: str, status: str, details: str = ""):
        """Ghi log migration vào database"""
        try:
            with engine.connect() as conn:
                conn.execute(text("""
                    INSERT INTO migration_history (migration_name, status, details)
                    VALUES (:name, :status, :details)
                """), {
                    "name": migration_name,
                    "status": status,
                    "details": details
                })
                conn.commit()
        except Exception as e:
            logger.error(f"Error logging migration: {str(e)}")


# Singleton — deploy/tune-db-vps.sh: `from app.db.migrations import migration_manager`
migration_manager = MigrationManager()


def run_migrations():
    """Chạy tất cả migrations cần thiết"""
    logger.info("🚀 Starting database migrations...")
    
    mgr = migration_manager
    
    # Tạo bảng lịch sử migration
    mgr.create_migration_history_table()
    
    # Kiểm tra sự nhất quán
    consistency_check = mgr.check_database_consistency()
    logger.info(f"🔍 Database consistency check: {consistency_check}")
    
    # Chạy migrations
    results = mgr.migrate_all_tables()
    
    # Log kết quả
    for migration_name, success in results.items():
        if success:
            mgr.log_migration(
                migration_name, 
                "SUCCESS", 
                "Migration completed successfully"
            )
            logger.info(f"✅ {migration_name}: SUCCESS")
        else:
            mgr.log_migration(
                migration_name,
                "FAILED",
                "Migration failed"
            )
            logger.error(f"❌ {migration_name}: FAILED")
    
    # Kiểm tra lại sau migration
    final_check = mgr.check_database_consistency()
    if final_check.get("is_consistent"):
        logger.info("🎉 All migrations completed successfully!")
    else:
        logger.warning("⚠️  Some inconsistencies remain after migration")
        logger.warning(f"Missing in database: {final_check.get('missing_in_database', [])}")
        logger.warning(f"Missing in model: {final_check.get('missing_in_model', [])}")
    
    return {
        "results": results,
        "initial_check": consistency_check,
        "final_check": final_check
    }

if __name__ == "__main__":
    # Cho phép chạy trực tiếp file này
    import sys
    logging.basicConfig(level=logging.INFO)
    run_migrations()
