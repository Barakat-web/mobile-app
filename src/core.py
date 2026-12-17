# -*- coding: utf-8 -*-
"""
المنطق البرمجي وقاعدة البيانات والخدمات - Shop Manager Mobile
"""
from __future__ import annotations

import logging
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import date as _DateType  # alias: models have a column named `date`
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Optional

import arabic_reshaper
try:
    from bidi import get_display
except ImportError:
    from bidi.algorithm import get_display

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (HRFlowable, Paragraph, SimpleDocTemplate, Spacer,
                                Table, TableStyle)
from sqlalchemy import (Boolean, CheckConstraint, Date, DateTime, Float,
                        ForeignKey, Integer, String, Text, create_engine,
                        event, func, select)
from sqlalchemy.orm import (DeclarativeBase, Mapped, mapped_column,
                            relationship, sessionmaker)

APP_NAME = "ShopManager"
APP_TITLE = "إدارة المبيعات والمخزون"
APP_VERSION = "2.1.0"
SCHEMA_VERSION = 2
PAYMENT_METHODS = ["نقدي", "تحويل بنكي", "محفظة إلكترونية"]
UNITS = ["قطعة", "كيلو", "كرتونة", "علبة", "متر", "دستة"]

log = logging.getLogger(APP_NAME)


@dataclass(frozen=True)
class Paths:
    root: Path
    db_file: Path
    reports: Path
    backups: Path
    logs: Path

    @classmethod
    def build(cls, root: Path) -> "Paths":
        paths = cls(root, root / "database" / "shop.db", root / "reports",
                    root / "backups", root / "logs")
        for folder in (paths.db_file.parent, paths.reports, paths.backups, paths.logs):
            folder.mkdir(parents=True, exist_ok=True)
        return paths


def default_data_dir() -> Path:
    for env_var in ("SHOP_DATA_DIR", "FLET_APP_STORAGE_DATA"):
        override = os.environ.get(env_var)
        if override:
            return Path(override) / APP_NAME
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / APP_NAME


def setup_logging(paths: Paths) -> None:
    handler = RotatingFileHandler(paths.logs / "app.log", maxBytes=1_000_000,
                                  backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not root.handlers:
        root.addHandler(handler)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


class AppError(Exception):
    """خطأ يتم عرضه للمستخدم بالعربية."""


def fmt_num(value: Any) -> str:
    return f"{int(round(float(value))):,}"


def fmt_due(value: int) -> str:
    v = int(round(value))
    if v < 0:
        return f"{abs(v):,} (له)"
    return f"{v:,}"


WEEKDAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]


def fmt_date(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d:%Y-%m-%d}"


def today() -> date:
    return date.today()


def month_start(d: Optional[date] = None) -> date:
    d = d or today()
    return d.replace(day=1)


def send_telegram_file(db: "DatabaseManager", data: bytes, name: str, mime: str) -> None:
    token, chat = db.get_setting("telegram_token").strip(), db.get_setting("telegram_chat").strip()
    if not token or not chat:
        raise AppError("اضبط توكن البوت ورقم الشات من الإعدادات أولاً")
    b = "----shop" + os.urandom(8).hex()
    body = (f'--{b}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat}\r\n'
            f'--{b}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
            f'Content-Type: {mime}\r\n\r\n').encode() + data + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendDocument", body,
                                 {"Content-Type": f"multipart/form-data; boundary={b}"})
    try:
        urllib.request.urlopen(req, timeout=30).close()
    except urllib.error.HTTPError as exc:
        raise AppError(f"تليجرام رفض الرفع (خطأ {exc.code}). تأكد من التوكن ورقم الشات.") from exc
    except Exception as exc:
        raise AppError(f"فشل الرفع على تليجرام: {exc}") from exc


# =============================================================================
# DATABASE MODELS
# =============================================================================
def _now() -> datetime:
    return datetime.now()


class Base(DeclarativeBase):
    pass


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (CheckConstraint("quantity >= 0", name="ck_product_qty"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    category: Mapped[str] = mapped_column(String(100), default="")
    unit: Mapped[str] = mapped_column(String(30), default="قطعة")
    cost_price: Mapped[int] = mapped_column(Integer, default=0)
    sale_price: Mapped[int] = mapped_column(Integer, default=0)
    quantity: Mapped[float] = mapped_column(Float, default=0.0)
    min_stock: Mapped[float] = mapped_column(Float, default=0.0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class StockMovement(Base):
    __tablename__ = "stock_movements"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    change: Mapped[float] = mapped_column(Float)
    balance_after: Mapped[float] = mapped_column(Float)
    kind: Mapped[str] = mapped_column(String(20))
    ref: Mapped[str] = mapped_column(String(40), default="")
    note: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Customer(Base):
    __tablename__ = "customers"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    phone: Mapped[str] = mapped_column(String(40), default="")
    address: Mapped[str] = mapped_column(String(300), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    opening_balance: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Sale(Base):
    __tablename__ = "sales"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), unique=True)
    customer_id: Mapped[Optional[int]] = mapped_column(ForeignKey("customers.id"), index=True, nullable=True)
    date: Mapped[_DateType] = mapped_column(Date, index=True)
    subtotal: Mapped[int] = mapped_column(Integer)
    discount: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    items: Mapped[list["SaleItem"]] = relationship(cascade="all, delete-orphan", order_by="SaleItem.id")


class SaleItem(Base):
    __tablename__ = "sale_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    product_name: Mapped[str] = mapped_column(String(200))
    qty: Mapped[float] = mapped_column(Float)
    unit_price: Mapped[int] = mapped_column(Integer)
    unit_cost: Mapped[int] = mapped_column(Integer, default=0)
    net_total: Mapped[int] = mapped_column(Integer)
    returned_qty: Mapped[float] = mapped_column(Float, default=0.0)
    returned_value: Mapped[int] = mapped_column(Integer, default=0)


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[Optional[int]] = mapped_column(ForeignKey("customers.id"), index=True, nullable=True)
    sale_id: Mapped[Optional[int]] = mapped_column(ForeignKey("sales.id"), index=True, nullable=True)
    kind: Mapped[str] = mapped_column(String(3))
    amount: Mapped[int] = mapped_column(Integer)
    method: Mapped[str] = mapped_column(String(40), default="نقدي")
    date: Mapped[_DateType] = mapped_column(Date, index=True)
    note: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class SaleReturn(Base):
    __tablename__ = "sale_returns"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), unique=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id"), index=True)
    customer_id: Mapped[Optional[int]] = mapped_column(ForeignKey("customers.id"), index=True, nullable=True)
    date: Mapped[_DateType] = mapped_column(Date, index=True)
    total: Mapped[int] = mapped_column(Integer)
    refund_method: Mapped[str] = mapped_column(String(10))
    note: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    items: Mapped[list["ReturnItem"]] = relationship(cascade="all, delete-orphan", order_by="ReturnItem.id")


class ReturnItem(Base):
    __tablename__ = "return_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    return_id: Mapped[int] = mapped_column(ForeignKey("sale_returns.id"), index=True)
    sale_item_id: Mapped[int] = mapped_column(ForeignKey("sale_items.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    product_name: Mapped[str] = mapped_column(String(200))
    qty: Mapped[float] = mapped_column(Float)
    unit_cost: Mapped[int] = mapped_column(Integer, default=0)
    value: Mapped[int] = mapped_column(Integer)


# =============================================================================
# DATABASE MANAGER
# =============================================================================
def _migrate_v2(conn) -> None:
    cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(customers)")}
    if "notes" not in cols:
        conn.exec_driver_sql("ALTER TABLE customers ADD COLUMN notes TEXT NOT NULL DEFAULT ''")


MIGRATIONS: dict[int, Callable] = {2: _migrate_v2}
DEFAULT_SETTINGS = {"shop_name": "المخزن", "shop_phone": "", "currency": "جنيه"}


class DatabaseManager:
    def __init__(self, paths: Paths):
        self.paths = paths
        self.engine = None
        self.Session = None
        self.initialize()

    def initialize(self) -> None:
        self.engine = create_engine(f"sqlite:///{self.paths.db_file}",
                                    connect_args={"check_same_thread": False, "timeout": 15})

        @event.listens_for(self.engine, "connect")
        def _on_connect(dbapi_conn, _rec):
            dbapi_conn.isolation_level = None
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

        @event.listens_for(self.engine, "begin")
        def _on_begin(conn):
            conn.exec_driver_sql("BEGIN IMMEDIATE")

        self.Session = sessionmaker(self.engine, expire_on_commit=False)
        self._migrate()
        for key, value in DEFAULT_SETTINGS.items():
            if self.get_setting(key, None) is None:
                self.set_setting(key, value)

    def dispose(self) -> None:
        if self.engine is not None:
            self.engine.dispose()

    def _migrate(self) -> None:
        with self.engine.begin() as conn:
            has_data = conn.exec_driver_sql(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='products'").scalar()
            version = conn.exec_driver_sql("PRAGMA user_version").scalar() or 0
        if not has_data:
            Base.metadata.create_all(self.engine)
            with self.engine.begin() as conn:
                conn.exec_driver_sql(f"PRAGMA user_version={SCHEMA_VERSION}")
            return
        version = max(version, 1)
        if version > SCHEMA_VERSION:
            raise AppError("قاعدة البيانات أحدث من إصدار البرنامج.")
        if version < SCHEMA_VERSION:
            self._safety_copy(f"pre-upgrade-v{version}")
            for target in range(version + 1, SCHEMA_VERSION + 1):
                with self.engine.begin() as conn:
                    MIGRATIONS[target](conn)
                    conn.exec_driver_sql(f"PRAGMA user_version={target}")
        Base.metadata.create_all(self.engine)

    def _safety_copy(self, prefix: str) -> None:
        dest = self.paths.backups / f"{prefix}-{datetime.now():%Y%m%d-%H%M%S}.db"
        src, dst = sqlite3.connect(self.paths.db_file), sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()

    @contextmanager
    def session(self):
        s = self.Session()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def get_setting(self, key: str, default: Any = "") -> Any:
        with self.session() as s:
            row = s.get(Setting, key)
            return row.value if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.session() as s:
            row = s.get(Setting, key)
            if row:
                row.value = value
            else:
                s.add(Setting(key=key, value=value))


# =============================================================================
# SERVICES
# =============================================================================
def _need(value: Any, message: str) -> str:
    text = (value or "").strip()
    if not text:
        raise AppError(message)
    return text


def _grouped(s, key_col, value_expr, *conds, only: Optional[int] = None) -> dict[int, int]:
    stmt = select(key_col, func.coalesce(func.sum(value_expr), 0)).where(key_col.is_not(None), *conds)
    if only is not None:
        stmt = stmt.where(key_col == only)
    return {k: int(round(v)) for k, v in s.execute(stmt.group_by(key_col))}


def _range(col, d_from: Optional[date], d_to: Optional[date]) -> list:
    conds = []
    if d_from:
        conds.append(col >= d_from)
    if d_to:
        conds.append(col <= d_to)
    return conds


class InventoryService:
    def __init__(self, db: DatabaseManager):
        self.db = db

    @staticmethod
    def apply_stock(s, product: Product, delta: int, kind: str, ref: str = "", note: str = "") -> None:
        new_qty = int(round(product.quantity + delta))
        if new_qty < 0:
            raise AppError(f"المخزون غير كافٍ للصنف «{product.name}» (المتاح: {fmt_num(product.quantity)})")
        product.quantity = new_qty
        s.add(StockMovement(product_id=product.id, change=int(delta), balance_after=new_qty,
                            kind=kind, ref=ref, note=note))

    @staticmethod
    def _dict(p: Product) -> dict:
        return dict(id=p.id, name=p.name, unit=p.unit, sale_price=int(round(p.sale_price)),
                    quantity=int(round(p.quantity)), active=p.active)

    def list_products(self) -> list[dict]:
        with self.db.session() as s:
            return [self._dict(p) for p in s.scalars(select(Product).order_by(Product.name))]

    def save_product(self, data: dict, product_id: Optional[int] = None) -> int:
        name = _need(data.get("name"), "اسم الصنف مطلوب")
        price = int(data.get("sale_price", 0))
        qty = int(data.get("quantity", 0))
        if price < 0 or qty < 0:
            raise AppError("الأسعار والكميات لا يمكن أن تكون سالبة")
        with self.db.session() as s:
            if product_id:
                p = s.get(Product, product_id)
                if not p:
                    raise AppError("الصنف غير موجود")
                p.active = bool(data.get("active", True))
            else:
                p = Product(sku=f"TMP-{datetime.now().timestamp()}", name=name, quantity=0)
                s.add(p)
            p.name = name
            p.unit = (data.get("unit") or "قطعة").strip()
            p.sale_price = price
            s.flush()
            if not product_id:
                p.sku = f"P{p.id:05d}"
                if qty > 0:
                    self.apply_stock(s, p, qty, "initial", note="رصيد افتتاحي")
            return p.id

    def delete_product(self, product_id: int) -> str:
        with self.db.session() as s:
            p = s.get(Product, product_id)
            if not p:
                raise AppError("الصنف غير موجود")
            used = s.scalar(select(func.count()).select_from(SaleItem).where(SaleItem.product_id == product_id))
            moved = s.scalar(select(func.count()).select_from(StockMovement).where(
                StockMovement.product_id == product_id, StockMovement.kind.notin_(["initial"])))
            if used or moved:
                p.active = False
                return "archived"
            for m in s.scalars(select(StockMovement).where(StockMovement.product_id == product_id)):
                s.delete(m)
            s.delete(p)
            return "deleted"

    def receive_stock(self, product_id: int, qty: int, note: str = "") -> None:
        if qty <= 0:
            raise AppError("الكمية يجب أن تكون أكبر من صفر")
        with self.db.session() as s:
            p = s.get(Product, product_id)
            if not p:
                raise AppError("الصنف غير موجود")
            self.apply_stock(s, p, qty, "purchase", note=note or "توريد للمخزن")

    def adjust_stock(self, product_id: int, delta: int, note: str = "") -> None:
        if delta == 0:
            raise AppError("لا يوجد تغيير في الكمية")
        with self.db.session() as s:
            p = s.get(Product, product_id)
            if not p:
                raise AppError("الصنف غير موجود")
            self.apply_stock(s, p, delta, "adjustment", note=note or "تسوية مخزون")

    def set_stock_count(self, product_id: int, counted: int, note: str = "") -> None:
        if counted < 0:
            raise AppError("الكمية لا يمكن أن تكون سالبة")
        with self.db.session() as s:
            p = s.get(Product, product_id)
            if not p:
                raise AppError("الصنف غير موجود")
            delta = counted - int(round(p.quantity))
            if delta == 0:
                raise AppError("الكمية مطابقة للموجود حالياً")
            self.apply_stock(s, p, delta, "adjustment", note=note or "جرد")

    def movements(self, product_id: int, limit: int = 500) -> list[dict]:
        with self.db.session() as s:
            rows = s.scalars(select(StockMovement).where(StockMovement.product_id == product_id)
                             .order_by(StockMovement.id.desc()).limit(limit))
            return [dict(id=m.id, created_at=m.created_at, kind=m.kind, change=int(round(m.change)),
                         balance_after=int(round(m.balance_after)), ref=m.ref, note=m.note) for m in rows]

    def delete_movement(self, movement_id: int) -> None:
        with self.db.session() as s:
            m = s.get(StockMovement, movement_id)
            if not m:
                raise AppError("الحركة غير موجودة")
            if m.kind in ("sale", "return"):
                raise AppError("لا يمكن حذف حركة ناتجة عن فاتورة بيع أو مرتجع من هنا.")
            p = s.get(Product, m.product_id)
            new_qty = int(round(p.quantity - m.change))
            if new_qty < 0:
                raise AppError(f"لا يمكن الحذف لأن الرصيد سيصبح سالباً (المتاح: {fmt_num(p.quantity)})")
            p.quantity = new_qty
            s.delete(m)


class CustomerService:
    def __init__(self, db: DatabaseManager):
        self.db = db

    @staticmethod
    def balances(s, only: Optional[int] = None) -> dict[int, int]:
        stmt = select(Customer.id, Customer.opening_balance)
        if only is not None:
            stmt = stmt.where(Customer.id == only)
        opening = {cid: int(round(v)) for cid, v in s.execute(stmt)}
        sales = _grouped(s, Sale.customer_id, Sale.total, only=only)
        pay_in = _grouped(s, Payment.customer_id, Payment.amount, Payment.kind == "in", only=only)
        pay_out = _grouped(s, Payment.customer_id, Payment.amount, Payment.kind == "out", only=only)
        credited = _grouped(s, SaleReturn.customer_id, SaleReturn.total,
                            SaleReturn.refund_method == "balance", only=only)
        return {cid: op + sales.get(cid, 0) - pay_in.get(cid, 0) + pay_out.get(cid, 0) - credited.get(cid, 0)
                for cid, op in opening.items()}

    def list_customers(self) -> list[dict]:
        with self.db.session() as s:
            bal = self.balances(s)
            return [dict(id=c.id, name=c.name, phone=c.phone, address=c.address, notes=c.notes,
                         opening_balance=int(round(c.opening_balance)), active=c.active, balance=bal.get(c.id, 0))
                    for c in s.scalars(select(Customer).order_by(Customer.name))]

    def save_customer(self, data: dict, customer_id: Optional[int] = None) -> int:
        name = _need(data.get("name"), "اسم العميل مطلوب")
        with self.db.session() as s:
            c = s.get(Customer, customer_id) if customer_id else Customer(name=name)
            if not c:
                raise AppError("العميل غير موجود")
            if not customer_id:
                s.add(c)
            c.name = name
            c.phone = (data.get("phone") or "").strip()
            c.address = (data.get("address") or "").strip()
            c.notes = (data.get("notes") or "").strip()
            c.opening_balance = int(data.get("opening_balance", 0))
            c.active = bool(data.get("active", True))
            s.flush()
            return c.id

    def delete_customer(self, customer_id: int) -> str:
        with self.db.session() as s:
            c = s.get(Customer, customer_id)
            if not c:
                raise AppError("العميل غير موجود")
            used = sum(s.scalar(select(func.count()).select_from(m).where(m.customer_id == customer_id)) or 0
                       for m in (Sale, Payment, SaleReturn))
            if used or c.opening_balance:
                c.active = False
                return "archived"
            s.delete(c)
            return "deleted"

    def statement(self, customer_id: int) -> dict:
        with self.db.session() as s:
            c = s.get(Customer, customer_id)
            if not c:
                raise AppError("العميل غير موجود")
            entries: list[tuple] = []
            for x in s.scalars(select(Sale).where(Sale.customer_id == customer_id)):
                items_desc = " + ".join(
                    f"{i.product_name} × {fmt_num(i.qty)} بسعر {fmt_num(i.unit_price)}"
                    for i in x.items
                )
                label = f"مبيعات: {items_desc}" if items_desc else "فاتورة مبيعات"
                entries.append((x.date, 1, x.id, label, x.number, int(round(x.total)), 0))
            for x in s.scalars(select(Payment).where(Payment.customer_id == customer_id)):
                if x.kind == "in":
                    note_txt = f" ({x.note})" if x.note and x.note != "دفعة عند البيع" else ""
                    entries.append((x.date, 2, x.id, f"دفعة مستلمة - {x.method}{note_txt}", "", 0, int(round(x.amount))))
                else:
                    entries.append((x.date, 2, x.id, f"مبلغ مردود للعميل - {x.method}", "", int(round(x.amount)), 0))
            for x in s.scalars(select(SaleReturn).where(SaleReturn.customer_id == customer_id,
                                                        SaleReturn.refund_method == "balance")):
                ret_desc = " + ".join(f"{i.product_name} × {fmt_num(i.qty)}" for i in x.items)
                label = f"مرتجع: {ret_desc}" if ret_desc else "مرتجع مبيعات"
                entries.append((x.date, 3, x.id, label, x.number, 0, int(round(x.total))))
            entries.sort(key=lambda e: (e[0], e[1], e[2]))
            running = int(round(c.opening_balance))
            rows = [dict(date=None, label="رصيد افتتاحي", ref="", debit=0, credit=0, balance=running)]
            for d, _o, _i, label, ref, debit, credit in entries:
                running += debit - credit
                rows.append(dict(date=d, label=label, ref=ref, debit=debit, credit=credit, balance=running))
            return dict(customer=dict(id=c.id, name=c.name, phone=c.phone), rows=rows, balance=running)


class SalesService:
    def __init__(self, db: DatabaseManager):
        self.db = db

    def create_sale(self, customer_id: int, items: list[dict], paid: int,
                    method: str, sale_date: date, note: str = "") -> int:
        if not customer_id:
            raise AppError("اختر العميل أولاً")
        if not items:
            raise AppError("أضف صنفاً واحداً على الأقل إلى الفاتورة")
        if paid < 0:
            raise AppError("المبلغ المدفوع لا يمكن أن يكون سالباً")
        with self.db.session() as s:
            cust = s.get(Customer, customer_id)
            if not cust or not cust.active:
                raise AppError("العميل غير موجود أو غير نشط")
            lines, wanted = [], defaultdict(int)
            for it in items:
                qty, price = int(it["qty"]), int(it["unit_price"])
                if qty <= 0:
                    raise AppError("الكمية يجب أن تكون أكبر من صفر")
                if price < 0:
                    raise AppError("السعر لا يمكن أن يكون سالباً")
                p = s.get(Product, it["product_id"])
                if not p or not p.active:
                    raise AppError("أحد الأصناف غير موجود أو مؤرشف")
                wanted[p.id] += qty
                lines.append((p, qty, price))
            for p, _q, _pr in lines:
                if wanted[p.id] > int(round(p.quantity)):
                    raise AppError(f"المخزون غير كافٍ للصنف «{p.name}» (المتاح: {fmt_num(p.quantity)})")
            total = sum(q * pr for _p, q, pr in lines)
            if paid > total:
                raise AppError("المبلغ المدفوع أكبر من إجمالي الفاتورة")
            sale = Sale(number="TMP", customer_id=customer_id, date=sale_date, subtotal=total,
                        discount=0, total=total, note=(note or "").strip())
            s.add(sale)
            s.flush()
            sale.number = f"INV-{sale.id:06d}"
            for p, qty, price in lines:
                line_total = qty * price
                s.add(SaleItem(sale_id=sale.id, product_id=p.id, product_name=p.name, qty=qty,
                               unit_price=price, unit_cost=0, net_total=line_total))
                InventoryService.apply_stock(s, p, -qty, "sale", ref=sale.number)
            if paid > 0:
                s.add(Payment(customer_id=customer_id, sale_id=sale.id, kind="in", amount=paid,
                              method=method or "نقدي", date=sale_date, note="دفعة عند البيع"))
            return sale.id

    def delete_sale(self, sale_id: int) -> None:
        with self.db.session() as s:
            sale = s.get(Sale, sale_id)
            if not sale:
                raise AppError("الفاتورة غير موجودة")
            has_returns = s.scalar(select(func.count()).select_from(SaleReturn).where(SaleReturn.sale_id == sale_id))
            if has_returns:
                raise AppError("لا يمكن حذف الفاتورة لوجود مرتجعات مسجلة عليها؛ احذف المرتجعات أولاً.")
            for item in sale.items:
                p = s.get(Product, item.product_id)
                if p:
                    InventoryService.apply_stock(s, p, int(round(item.qty)), "adjustment",
                                                 ref=sale.number, note="إلغاء فاتورة")
            for pay in s.scalars(select(Payment).where(Payment.sale_id == sale_id)):
                s.delete(pay)
            s.delete(sale)

    def list_sales(self, d_from: Optional[date] = None, d_to: Optional[date] = None) -> list[dict]:
        with self.db.session() as s:
            names = {cid: n for cid, n in s.execute(select(Customer.id, Customer.name))}
            paid = _grouped(s, Payment.sale_id, Payment.amount, Payment.kind == "in")
            returned = _grouped(s, SaleReturn.sale_id, SaleReturn.total)
            refunded = _grouped(s, SaleReturn.sale_id, SaleReturn.total, SaleReturn.refund_method == "cash")
            out = []
            for x in s.scalars(select(Sale).where(*_range(Sale.date, d_from, d_to)).order_by(Sale.id.desc())):
                tot = int(round(x.total))
                p, r, cr = paid.get(x.id, 0), returned.get(x.id, 0), refunded.get(x.id, 0)
                items_txt = " + ".join(f"{i.product_name} × {fmt_num(i.qty)}" for i in x.items)
                out.append(dict(id=x.id, number=x.number, date=x.date, customer_id=x.customer_id,
                                customer_name=names.get(x.customer_id, "عميل"), items_summary=items_txt,
                                total=tot, paid=p, returned=r, cash_refunded=cr,
                                remaining=tot - r - p + cr, note=x.note))
            return out

    def get_sale(self, sale_id: int) -> dict:
        rows = [r for r in self.list_sales() if r["id"] == sale_id]
        if not rows:
            raise AppError("الفاتورة غير موجودة")
        with self.db.session() as s:
            sale = s.get(Sale, sale_id)
            rows[0]["items"] = [dict(id=i.id, product_id=i.product_id, name=i.product_name,
                                     qty=int(round(i.qty)), unit_price=int(round(i.unit_price)),
                                     net_total=int(round(i.net_total)), returned_qty=int(round(i.returned_qty)),
                                     returned_value=int(round(i.returned_value)))
                                for i in sale.items]
        return rows[0]


class PaymentService:
    def __init__(self, db: DatabaseManager):
        self.db = db

    def add_payment(self, customer_id: int, kind: str, amount: int, method: str,
                    pay_date: date, note: str = "") -> int:
        if kind not in ("in", "out"):
            raise AppError("نوع الحركة غير صحيح")
        if amount <= 0:
            raise AppError("المبلغ يجب أن يكون أكبر من صفر")
        with self.db.session() as s:
            c = s.get(Customer, customer_id)
            if not c:
                raise AppError("اختر العميل")
            if kind == "out":
                credit = -CustomerService.balances(s, only=customer_id).get(customer_id, 0)
                if amount > credit:
                    raise AppError(f"المبلغ أكبر من المبلغ المستحق للعميل ({fmt_num(max(credit, 0))})")
            p = Payment(customer_id=customer_id, kind=kind, amount=amount, method=method or "نقدي",
                        date=pay_date, note=(note or "").strip())
            s.add(p)
            s.flush()
            return p.id

    def delete_payment(self, payment_id: int) -> None:
        with self.db.session() as s:
            p = s.get(Payment, payment_id)
            if not p:
                raise AppError("الدفعة غير موجودة")
            s.delete(p)

    def list_payments(self, d_from: Optional[date] = None, d_to: Optional[date] = None) -> list[dict]:
        with self.db.session() as s:
            names = {cid: n for cid, n in s.execute(select(Customer.id, Customer.name))}
            numbers = {sid: n for sid, n in s.execute(select(Sale.id, Sale.number))}
            q = select(Payment).where(*_range(Payment.date, d_from, d_to)).order_by(Payment.id.desc())
            return [dict(id=p.id, date=p.date, customer_name=names.get(p.customer_id, "عميل"),
                         kind=p.kind, amount=int(round(p.amount)), method=p.method,
                         sale_number=numbers.get(p.sale_id, ""), note=p.note) for p in s.scalars(q)]


class ReturnsService:
    @staticmethod
    def line_value(net_total: int, qty: int, returned_qty: int, returned_value: int, ret_qty: int) -> int:
        if ret_qty >= (qty - returned_qty):
            return net_total - returned_value
        return int(round(net_total * ret_qty / qty))

    def __init__(self, db: DatabaseManager):
        self.db = db

    def create_return(self, sale_id: int, lines: list[dict], refund_method: str,
                      ret_date: date, note: str = "") -> int:
        lines = [ln for ln in lines if int(ln["qty"]) > 0]
        if not lines:
            raise AppError("حدد كمية المرتجع لصنف واحد على الأقل")
        if refund_method not in ("balance", "cash"):
            raise AppError("اختر طريقة رد القيمة")
        with self.db.session() as s:
            sale = s.get(Sale, sale_id)
            if not sale:
                raise AppError("الفاتورة غير موجودة")
            ret = SaleReturn(number="TMP", sale_id=sale.id, customer_id=sale.customer_id, date=ret_date,
                             total=0, refund_method=refund_method, note=(note or "").strip())
            s.add(ret)
            s.flush()
            ret.number = f"RET-{ret.id:06d}"
            total, seen = 0, set()
            for ln in lines:
                if ln["sale_item_id"] in seen:
                    raise AppError("صنف مكرر في المرتجع")
                seen.add(ln["sale_item_id"])
                item = s.get(SaleItem, ln["sale_item_id"])
                if not item or item.sale_id != sale.id:
                    raise AppError("بند الفاتورة غير صحيح")
                qty = int(ln["qty"])
                avail = int(round(item.qty - item.returned_qty))
                if qty > avail:
                    raise AppError(f"كمية المرتجع أكبر من المتاح للصنف «{item.product_name}»")
                value = self.line_value(int(round(item.net_total)), int(round(item.qty)),
                                        int(round(item.returned_qty)), int(round(item.returned_value)), qty)
                item.returned_qty = int(round(item.returned_qty)) + qty
                item.returned_value = int(round(item.returned_value)) + value
                total += value
                ret.items.append(ReturnItem(sale_item_id=item.id, product_id=item.product_id,
                                            product_name=item.product_name, qty=qty, unit_cost=0, value=value))
                InventoryService.apply_stock(s, s.get(Product, item.product_id), qty, "return", ref=ret.number)
            ret.total = total
            if refund_method == "cash":
                paid = _grouped(s, Payment.sale_id, Payment.amount, Payment.kind == "in", only=sale.id).get(sale.id, 0)
                refunded = _grouped(s, SaleReturn.sale_id, SaleReturn.total, SaleReturn.refund_method == "cash",
                                    SaleReturn.id != ret.id, only=sale.id).get(sale.id, 0)
                if total > paid - refunded:
                    raise AppError(f"الرد النقدي أكبر من المبلغ المدفوع على هذه الفاتورة "
                                   f"({fmt_num(max(paid - refunded, 0))}). اختر الخصم من حساب العميل.")
            return ret.id

    def delete_return(self, return_id: int) -> None:
        with self.db.session() as s:
            ret = s.get(SaleReturn, return_id)
            if not ret:
                raise AppError("المرتجع غير موجود")
            for ri in ret.items:
                p = s.get(Product, ri.product_id)
                if p:
                    InventoryService.apply_stock(s, p, -int(round(ri.qty)), "adjustment",
                                                 ref=ret.number, note="إلغاء مرتجع")
                si = s.get(SaleItem, ri.sale_item_id)
                if si:
                    si.returned_qty = max(0, int(round(si.returned_qty)) - int(round(ri.qty)))
                    si.returned_value = max(0, int(round(si.returned_value)) - int(round(ri.value)))
            s.delete(ret)

    def list_returns(self, d_from: Optional[date] = None, d_to: Optional[date] = None) -> list[dict]:
        with self.db.session() as s:
            names = {cid: n for cid, n in s.execute(select(Customer.id, Customer.name))}
            numbers = {sid: n for sid, n in s.execute(select(Sale.id, Sale.number))}
            q = select(SaleReturn).where(*_range(SaleReturn.date, d_from, d_to)).order_by(SaleReturn.id.desc())
            return [dict(id=r.id, number=r.number, date=r.date, sale_number=numbers.get(r.sale_id, ""),
                         customer_name=names.get(r.customer_id, "عميل"), total=int(round(r.total)),
                         refund_method=r.refund_method, note=r.note,
                         items=", ".join(f"{i.product_name} × {fmt_num(i.qty)}" for i in r.items))
                    for r in s.scalars(q)]


# =============================================================================
# REPORTING AND PDF GENERATION
# =============================================================================
def ar(text: Any) -> str:
    shaped = arabic_reshaper.reshape(str(text))
    return get_display(shaped, base_dir="R")


class ReportService:
    FONT, FONT_BOLD = "AppArabic", "AppArabicBold"
    _fonts_ready = False

    def __init__(self, db: DatabaseManager, paths: Paths, sales: SalesService, customers: CustomerService,
                 inventory: InventoryService):
        self.db, self.paths = db, paths
        self.sales, self.customers, self.inventory = sales, customers, inventory

    def summary(self, d_from: date, d_to: date) -> dict:
        with self.db.session() as s:
            sale_rng, ret_rng = _range(Sale.date, d_from, d_to), _range(SaleReturn.date, d_from, d_to)
            gross = int(round(s.scalar(select(func.coalesce(func.sum(Sale.total), 0)).where(*sale_rng))))
            returns = int(round(s.scalar(select(func.coalesce(func.sum(SaleReturn.total), 0)).where(*ret_rng))))
            pay_rng = _range(Payment.date, d_from, d_to)
            cash_in = int(round(s.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.kind == "in", *pay_rng))))
            cash_out = int(round(s.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.kind == "out", *pay_rng))))
            cash_refunds = int(round(s.scalar(select(func.coalesce(func.sum(SaleReturn.total), 0))
                                              .where(SaleReturn.refund_method == "cash", *ret_rng))))
            invoices = int(s.scalar(select(func.count()).select_from(Sale).where(*sale_rng)))
        return dict(invoices=invoices, gross_sales=gross, returns=returns, net_sales=gross - returns,
                    cash_in=cash_in, cash_out=cash_out + cash_refunds, net_cash=cash_in - cash_out - cash_refunds)

    def snapshot(self) -> dict:
        products = [p for p in self.inventory.list_products() if p["active"]]
        with self.db.session() as s:
            bal = self.customers.balances(s)
        return dict(
            receivables=sum(v for v in bal.values() if v > 0),
            credits=-sum(v for v in bal.values() if v < 0),
            inventory_value=sum(p["quantity"] * p["sale_price"] for p in products),
            total_items=len(products))

    def summary_rows(self, d_from: date, d_to: date) -> list[tuple[str, str]]:
        m, cur = self.summary(d_from, d_to), self.db.get_setting("currency")
        f = lambda c: f"{fmt_num(c)} {cur}"
        return [("عدد الفواتير", fmt_num(m["invoices"])),
                ("إجمالي المبيعات", f(m["gross_sales"])),
                ("المرتجعات", f(m["returns"])),
                ("صافي المبيعات", f(m["net_sales"])),
                ("المبالغ المحصلة", f(m["cash_in"])),
                ("المبالغ المردودة للعملاء", f(m["cash_out"])),
                ("صافي التحصيل النقدي", f(m["net_cash"]))]

    def _ensure_fonts(self) -> None:
        if ReportService._fonts_ready:
            return
        assets_dir = Path(__file__).resolve().parent / "assets"
        win = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        regular = [
            os.environ.get("SHOP_PDF_FONT", ""),
            assets_dir / "Cairo-Regular.ttf",
            assets_dir / "tahoma.ttf",
            assets_dir / "arabic.ttf",
            "/system/fonts/DroidSansArabic.ttf",
            "/system/fonts/NotoNaskhArabic-Regular.ttf",
            "/system/fonts/NotoSansArabic-Regular.ttf",
            "/system/fonts/NotoNaskhArabicUI-Regular.ttf",
            "/system/fonts/NotoSansArabicUI-Regular.ttf",
            "/system/fonts/NotoNaskhArabic-VF.ttf",
            win / "tahoma.ttf",
            win / "arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
        bold = [
            assets_dir / "Cairo-Bold.ttf",
            "/system/fonts/NotoNaskhArabic-Bold.ttf",
            "/system/fonts/NotoSansArabic-Bold.ttf",
            assets_dir / "tahomabd.ttf",
            win / "tahomabd.ttf",
            win / "arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        reg = next((Path(p) for p in regular if p and Path(p).is_file()), None)
        if not reg:
            raise AppError("لم يتم العثور على خط يدعم العربية للـ PDF. ضع ملف Cairo-Regular.ttf داخل src/assets")
        bld = next((Path(p) for p in bold if Path(p).is_file()), reg)
        pdfmetrics.registerFont(TTFont(self.FONT, str(reg)))
        pdfmetrics.registerFont(TTFont(self.FONT_BOLD, str(bld)))
        ReportService._fonts_ready = True

    def _new_path(self, kind: str) -> Path:
        return self.paths.reports / f"{kind}-{datetime.now():%Y%m%d-%H%M%S-%f}.pdf"

    def build_pdf(self, kind: str, title: str, info: list[str], columns: list[tuple[str, float, str]],
                  rows: list, totals: Optional[list[tuple[str, str]]] = None,
                  wide: bool = False, numbered: bool = False, alerts: frozenset = frozenset(),
                  extra: tuple = ()) -> Path:
        self._ensure_fonts()
        path = self._new_path(kind)
        size = landscape(A4) if wide else A4
        doc = SimpleDocTemplate(str(path), pagesize=size, leftMargin=1.4 * cm, rightMargin=1.4 * cm,
                                topMargin=1.4 * cm, bottomMargin=1.8 * cm, title=title)
        shop = self.db.get_setting("shop_name")
        t_style = ParagraphStyle("t", fontName=self.FONT_BOLD, fontSize=16, alignment=TA_CENTER, leading=22)
        s_style = ParagraphStyle("s", fontName=self.FONT, fontSize=10, alignment=TA_RIGHT, leading=15)
        phone = self.db.get_setting("shop_phone")
        flow = [Paragraph(ar(shop), ParagraphStyle("h", parent=t_style, fontSize=13, textColor=colors.HexColor("#555555")))]
        if phone:
            flow.append(Paragraph(ar(f"هاتف: {phone}"), ParagraphStyle("p", parent=s_style, alignment=TA_CENTER, fontSize=9)))
        flow += [Paragraph(ar(title), t_style), Spacer(1, 4),
                 HRFlowable(width="100%", thickness=1.5, color=colors.HexColor("#1e3a5f")), Spacer(1, 6)]
        lines = [Paragraph(ar(line), s_style) for line in info if line]
        if lines:
            box = Table([[lines]], colWidths=[size[0] - 2.8 * cm])
            box.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f2f5fa")),
                                     ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor("#c9d1de")),
                                     ("RIGHTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 5),
                                     ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
            flow.append(box)
        flow.append(Spacer(1, 10))
        usable = size[0] - 2.8 * cm
        fsize = 9

        def fit(text: Any, width: float) -> str:
            text = str(text)
            while text and pdfmetrics.stringWidth(ar(text), self.FONT, fsize) > width - 8:
                text = text[:-2] + "…" if len(text) > 2 else text[:-1]
            return ar(text)

        def make_table(columns, rows, numbered=False, alerts=frozenset()):
            if numbered:
                columns = [("م", 0.6, "C")] + list(columns)
            weights = [c[1] for c in columns]
            widths = [usable * w / sum(weights) for w in weights][::-1]
            cols = columns[::-1]
            data = [[ar(h) for h, _w, _a in cols]]
            bands, red, n = [], [], 0
            for idx, row in enumerate(rows):
                if isinstance(row, str):
                    bands.append(len(data))
                    data.append([fit(row, usable)] + [""] * (len(cols) - 1))
                    continue
                n += 1
                if idx in alerts:
                    red.append(len(data))
                row = ([n] if numbered else []) + list(row)
                data.append([fit(v, w) for v, w in zip(row[::-1], widths)])
            style = [("FONTNAME", (0, 0), (-1, -1), self.FONT), ("FONTSIZE", (0, 0), (-1, -1), fsize),
                     ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a5f")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                     ("FONTNAME", (0, 0), (-1, 0), self.FONT_BOLD),
                     ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f5fa")]),
                     ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c9d1de")),
                     ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 4),
                     ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]
            for i, (_h, _w, align) in enumerate(cols):
                style.append(("ALIGN", (i, 0), (i, -1), "RIGHT" if align == "R" else "CENTER"))
            for r in bands:
                style += [("SPAN", (0, r), (-1, r)), ("BACKGROUND", (0, r), (-1, r), colors.HexColor("#dbe6f5")),
                          ("FONTNAME", (0, r), (-1, r), self.FONT_BOLD), ("ALIGN", (0, r), (-1, r), "RIGHT")]
            for r in red:
                style += [("TEXTCOLOR", (0, r), (-1, r), colors.HexColor("#b3261e")), ("FONTNAME", (0, r), (-1, r), self.FONT_BOLD)]
            table = Table(data, colWidths=widths, repeatRows=1)
            table.setStyle(TableStyle(style))
            return table

        flow.append(make_table(columns, rows, numbered, alerts))
        sec_style = ParagraphStyle("sec", parent=s_style, fontName=self.FONT_BOLD, fontSize=12)
        for sec_title, sec_cols, sec_rows, *sec_opts in extra:
            flow += [Spacer(1, 14), Paragraph(ar(sec_title), sec_style), Spacer(1, 4),
                     make_table(sec_cols, sec_rows, *sec_opts)]
        if totals:
            flow.append(Spacer(1, 10))
            tt = Table([[ar(v), ar(k)] for k, v in totals], colWidths=[4.5 * cm, 7 * cm], hAlign="RIGHT")
            tt.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, -1), self.FONT_BOLD), ("FONTSIZE", (0, 0), (-1, -1), 10),
                                    ("ALIGN", (0, 0), (0, -1), "CENTER"), ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                                    ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#e6edf7")),
                                    ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c9d1de")),
                                    ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
            flow.append(tt)

        def footer(canvas, d):
            canvas.saveState()
            canvas.setFont(self.FONT, 8)
            canvas.setFillColor(colors.HexColor("#777777"))
            canvas.drawCentredString(size[0] / 2, 1 * cm, ar(f"صفحة {d.page}"))
            now = datetime.now()
            canvas.drawRightString(size[0] - 1.4 * cm, 1 * cm, ar(f"{fmt_date(now)}  {now:%H:%M}"))
            canvas.restoreState()

        doc.build(flow, onFirstPage=footer, onLaterPages=footer)
        return path

    def _period(self, d_from: date, d_to: date) -> str:
        return f"الفترة: من {fmt_date(d_from)} إلى {fmt_date(d_to)}"

    def report_summary(self, d_from: date, d_to: date) -> Path:
        r = [list(x) for x in self.summary_rows(d_from, d_to)]
        return self.build_pdf("summary", "ملخص المبيعات والتحصيل", [self._period(d_from, d_to)],
                              [("البند", 3, "R"), ("القيمة", 2, "C")],
                              ["المبيعات"] + r[:4] + ["التحصيل"] + r[4:])

    def report_sales(self, d_from: date, d_to: date) -> Path:
        sales = sorted(self.sales.list_sales(d_from, d_to), key=lambda x: (x["date"], x["number"]))
        with self.db.session() as s:
            balances = self.customers.balances(s)
        rows: list = []
        for day in sorted({x["date"] for x in sales}):
            day_sales = [x for x in sales if x["date"] == day]
            rows.append(f"{fmt_date(day)}   |   {len(day_sales)} فاتورة   |   الإجمالي: {fmt_num(sum(x['total'] for x in day_sales))}")
            rows += [[x["number"], x["customer_name"], x["items_summary"], fmt_num(x["total"]), fmt_num(x["paid"]),
                      fmt_num(x["remaining"]), fmt_due(balances.get(x["customer_id"], 0))] for x in day_sales]
        m = self.summary(d_from, d_to)
        return self.build_pdf("sales", "تقرير المبيعات", [self._period(d_from, d_to)],
                              [("رقم الفاتورة", 1.7, "C"), ("العميل", 2.4, "R"), ("الأصناف", 3.8, "R"),
                               ("الإجمالي", 1.6, "C"), ("المدفوع", 1.6, "C"), ("المتبقي", 1.6, "C"),
                               ("مطلوب منه", 1.8, "C")], rows,
                              [("عدد الفواتير", fmt_num(m["invoices"])), ("إجمالي المبيعات", fmt_num(m["gross_sales"])),
                               ("المرتجعات", fmt_num(m["returns"])), ("صافي المبيعات", fmt_num(m["net_sales"]))], wide=True)

    def stock_value_at(self, day: date) -> int:
        cutoff = datetime.combine(day + timedelta(days=1), datetime.min.time())
        with self.db.session() as s:
            last = (select(func.max(StockMovement.id)).where(StockMovement.created_at < cutoff)
                    .group_by(StockMovement.product_id))
            total = s.scalar(select(func.coalesce(func.sum(StockMovement.balance_after * Product.sale_price), 0))
                             .select_from(StockMovement)
                             .join(Product, Product.id == StockMovement.product_id)
                             .where(StockMovement.id.in_(last), Product.active))
        return int(round(total))

    def weekly_customers(self, d_from: date, d_to: date) -> list[list]:
        agg: dict = {}
        for x in self.sales.list_sales(d_from, d_to):
            r = agg.setdefault(x["customer_id"], [x["customer_name"], 0, 0, 0, 0])
            r[1] += 1
            r[2] += x["total"]
            r[3] += x["paid"]
            r[4] += x["remaining"]
        with self.db.session() as s:
            bal = self.customers.balances(s)
        rows = [[r[0], fmt_num(r[1]), fmt_num(r[2]), fmt_num(r[3]), fmt_num(r[4]), fmt_due(bal.get(cid, 0))]
                for cid, r in sorted(agg.items(), key=lambda kv: -kv[1][2])]
        if agg:
            t = [sum(r[i] for r in agg.values()) for i in range(1, 5)]
            rows.append(["الإجمالي", fmt_num(t[0]), fmt_num(t[1]), fmt_num(t[2]), fmt_num(t[3]), ""])
        return rows

    def report_weekly(self) -> Path:
        end = today()
        weeks = [(end - timedelta(days=7 * i + 6), end - timedelta(days=7 * i)) for i in range(4)]
        sums = [self.summary(*w) for w in weeks]
        start, prev_start, prev_end = weeks[0][0], weeks[1][0], weeks[1][1]
        cur = self.db.get_setting("currency")

        def diff(x: int, y: int) -> str:
            return f"زيادة {x - y:,}" if x > y else f"نقص {y - x:,}" if x < y else "بدون تغيير"
        items = [("عدد الفواتير", "invoices"), ("إجمالي المبيعات", "gross_sales"), ("المرتجعات", "returns"),
                 ("صافي المبيعات", "net_sales"), ("المبالغ المحصلة", "cash_in"),
                 ("المبالغ المردودة للعملاء", "cash_out"), ("صافي التحصيل النقدي", "net_cash")]
        rows = [[label] + [fmt_num(m[k]) for m in sums] + [diff(sums[0][k], sums[1][k])] for label, k in items]
        snap = self.snapshot()
        stock = [snap["inventory_value"]] + [self.stock_value_at(w[1]) for w in weeks[1:]]
        rows = (["المبيعات"] + rows[:4] + ["التحصيل"] + rows[4:] + ["المخزن"] +
                [["قيمة البضاعة آخر الأسبوع"] + [fmt_num(v) for v in stock] + [diff(stock[0], stock[1])]])
        products, stock_rows, out = self._stock_rows()
        info = [f"هذا الأسبوع: من {fmt_date(start)} إلى {fmt_date(end)}",
                f"الأسبوع السابق: من {fmt_date(prev_start)} إلى {fmt_date(prev_end)}",
                "المقارنة مع 3 أسابيع سابقة، كل أسبوع 7 أيام"]
        if out:
            names = [products[i]["name"] for i in sorted(out)]
            info.append("أصناف نفدت: " + "، ".join(names[:15]) + (f" و{len(names) - 15} أخرى" if len(names) > 15 else ""))
        cust_cols = [("العميل", 3, "R"), ("الفواتير", 1.2, "C"), ("الإجمالي", 1.6, "C"), ("المدفوع", 1.6, "C"),
                     ("المتبقي", 1.6, "C"), ("مطلوب منه حالياً", 1.9, "C")]
        extra = [("عملاء هذا الأسبوع", cust_cols, self.weekly_customers(start, end)),
                 (f"جرد المخزن حتى {fmt_date(end)}", self.STOCK_COLUMNS, stock_rows, True, out)]
        return self.build_pdf("weekly", "تقرير الأسبوع", info,
                              [("البند", 3, "R"), ("هذا الأسبوع", 2, "C"), ("قبل أسبوع", 2, "C"),
                               ("قبل أسبوعين", 2, "C"), ("قبل 3 أسابيع", 2, "C"), ("الفرق عن الأسبوع السابق", 2.4, "C")],
                              rows, [("إجمالي المطلوب من العملاء حالياً", f"{fmt_num(snap['receivables'])} {cur}"),
                                     ("قيمة البضاعة بالمخزن", f"{fmt_num(snap['inventory_value'])} {cur}"),
                                     ("عدد الأصناف التي نفدت", fmt_num(len(out)))], wide=True, extra=tuple(extra))

    def send_telegram(self, path: Path) -> None:
        send_telegram_file(self.db, Path(path).read_bytes(), Path(path).name, "application/pdf")

    STOCK_COLUMNS = [("الصنف", 4, "R"), ("الوحدة", 2, "C"), ("سعر البيع", 2, "C"),
                     ("الكمية", 2, "C"), ("إجمالي القيمة", 2.5, "C")]

    def _stock_rows(self) -> tuple[list, list, frozenset]:
        products = sorted((p for p in self.inventory.list_products() if p["active"]), key=lambda p: p["name"])
        rows = [[p["name"], p["unit"], fmt_num(p["sale_price"]), fmt_num(p["quantity"]),
                 fmt_num(p["quantity"] * p["sale_price"])] for p in products]
        return products, rows, frozenset(i for i, p in enumerate(products) if p["quantity"] == 0)

    def report_inventory(self) -> Path:
        products, rows, out = self._stock_rows()
        snap = self.snapshot()
        return self.build_pdf("inventory", "جرد المخزون",
                              [f"عدد الأصناف: {len(products)}", f"الأصناف التي نفدت وتظهر بالأحمر: {len(out)}"],
                              self.STOCK_COLUMNS,
                              rows, [("إجمالي قيمة البضاعة بالمخزن", fmt_num(snap["inventory_value"]))],
                              numbered=True, alerts=out)

    def report_customers(self) -> Path:
        custs = sorted((c for c in self.customers.list_customers() if c["active"] or c["balance"]),
                       key=lambda c: -c["balance"])
        rows = [[c["name"], c["phone"], c["address"], fmt_due(c["balance"])] for c in custs]
        snap = self.snapshot()
        debtors = sum(1 for c in custs if c["balance"] > 0)
        return self.build_pdf("customers", "حسابات العملاء",
                              [f"عدد العملاء: {len(custs)}", f"عدد العملاء المطلوب منهم: {debtors} - مرتبين من الأكبر"],
                              [("العميل", 4, "R"), ("الهاتف", 2.5, "C"), ("العنوان", 4, "R"), ("مطلوب منه", 2.5, "C")], rows,
                              [("إجمالي المطلوب من العملاء", fmt_num(snap["receivables"])),
                               ("إجمالي المبالغ لصالح العملاء", fmt_num(snap["credits"]))], numbered=True)

    def report_invoice(self, sale_id: int) -> Path:
        sale = self.sales.get_sale(sale_id)
        rows = [[i["name"], fmt_num(i["qty"]), fmt_num(i["unit_price"]), fmt_num(i["qty"] * i["unit_price"])]
                for i in sale["items"]]
        info = [f"رقم الفاتورة: {sale['number']}", f"التاريخ: {fmt_date(sale['date'])}", f"العميل: {sale['customer_name']}"]
        if sale["note"]:
            info.append(f"ملاحظات: {sale['note']}")
        totals = [("الإجمالي", fmt_num(sale["total"])), ("المدفوع", fmt_num(sale["paid"]))]
        if sale["returned"]:
            totals.append(("المرتجع", fmt_num(sale["returned"])))
        totals.append(("المتبقي", fmt_num(sale["remaining"])))
        return self.build_pdf(f"invoice-{sale['number']}", "فاتورة مبيعات", info,
                              [("الصنف", 5, "R"), ("الكمية", 1.5, "C"), ("السعر", 2, "C"), ("الإجمالي", 2, "C")],
                              rows, totals, numbered=True)

    def report_statement(self, customer_id: int) -> Path:
        st = self.customers.statement(customer_id)
        rows = [[fmt_date(r["date"]) if r["date"] else "", r["label"],
                 fmt_num(r["debit"]) if r["debit"] else "", fmt_num(r["credit"]) if r["credit"] else "",
                 fmt_due(r["balance"])] for r in st["rows"]]
        c = st["customer"]
        return self.build_pdf(f"statement-{customer_id}", "كشف حساب عميل",
                              [f"العميل: {c['name']}", f"الهاتف: {c['phone']}" if c["phone"] else "",
                               f"تاريخ الكشف: {fmt_date(today())}"],
                              [("التاريخ", 2.6, "C"), ("البيان والتفاصيل", 6, "R"), ("عليه", 2, "C"),
                               ("دفع", 2, "C"), ("مطلوب منه", 2.5, "C")], rows,
                              [("الصافي المطلوب منه", fmt_due(st["balance"]))], wide=True)


# =============================================================================
# BACKUP AND RESTORE
# =============================================================================
class BackupService:
    REQUIRED_TABLES = {"products", "customers", "sales", "payments", "sale_returns"}

    def __init__(self, db: DatabaseManager, paths: Paths):
        self.db, self.paths = db, paths

    @staticmethod
    def _copy(src_file: Path, dst_file: Path) -> None:
        src, dst = sqlite3.connect(src_file), sqlite3.connect(dst_file)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()

    def create_backup(self, dest: Optional[Path] = None, prefix: str = "backup") -> Path:
        dest = Path(dest) if dest else self.paths.backups / f"{prefix}-{datetime.now():%Y%m%d-%H%M%S}.db"
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._copy(self.paths.db_file, dest)
        return dest

    def upload_to_telegram(self) -> bool:
        if not self.db.get_setting("telegram_token").strip() or not self.db.get_setting("telegram_chat").strip():
            return False
        snap = self.paths.root / "telegram-upload.tmp"
        try:
            self.create_backup(snap)
            data = snap.read_bytes()
        finally:
            snap.unlink(missing_ok=True)
        send_telegram_file(self.db, data, f"shop-{datetime.now():%Y%m%d-%H%M}.db", "application/octet-stream")
        return True

    def list_backups(self) -> list[dict]:
        files = sorted(self.paths.backups.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        return [dict(path=f, name=f.name, size=f.stat().st_size, mtime=datetime.fromtimestamp(f.stat().st_mtime))
                for f in files]

    def auto_backup(self, keep: int = 14) -> Optional[Path]:
        target = self.paths.backups / f"auto-{today():%Y%m%d}.db"
        created = None if target.exists() else self.create_backup(target)
        for old in sorted(self.paths.backups.glob("auto-*.db"))[:-keep]:
            old.unlink(missing_ok=True)
        return created
