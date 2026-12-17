# -*- coding: utf-8 -*-
"""
واجهة موبايل Flet لنظام إدارة المبيعات والمخزون
"""
from __future__ import annotations

import threading
from datetime import date, datetime
from pathlib import Path
from typing import Callable

import flet as ft

from core import (
    APP_TITLE,
    PAYMENT_METHODS,
    UNITS,
    AppError,
    BackupService,
    CustomerService,
    DatabaseManager,
    InventoryService,
    Paths,
    PaymentService,
    ReportService,
    ReturnsService,
    SalesService,
    default_data_dir,
    fmt_due,
    fmt_num,
    month_start,
    setup_logging,
    today,
)

PRIMARY = "#2563EB"
NAVY = "#0F1B2D"
SUCCESS = "#16A34A"
DANGER = "#DC2626"
PURPLE = "#7C3AED"
BG = "#F1F5F9"
CARD_BG = "#FFFFFF"
MUTED = "#64748B"

KIND_LABELS = {
    "initial": "رصيد افتتاحي",
    "purchase": "وارد للمخزن",
    "sale": "بيع",
    "return": "مرتجع",
    "adjustment": "تسوية",
}


class ShopApp:
    def __init__(self, page: ft.Page):
        self.page = page
        self.paths = Paths.build(default_data_dir())
        setup_logging(self.paths)
        self.db = DatabaseManager(self.paths)
        self.inventory = InventoryService(self.db)
        self.customers = CustomerService(self.db)
        self.sales = SalesService(self.db)
        self.payments = PaymentService(self.db)
        self.returns = ReturnsService(self.db)
        self.reports = ReportService(self.db, self.paths, self.sales, self.customers, self.inventory)
        self.backups = BackupService(self.db, self.paths)

        try:
            self.backups.auto_backup()
        except Exception:
            pass

        self.page.title = APP_TITLE
        self.page.rtl = True
        self.page.bgcolor = BG
        self.page.theme_mode = ft.ThemeMode.LIGHT
        self.page.padding = 0
        self.page.spacing = 0

        self.current_tab = 0
        self.body_container = ft.Container(expand=True, padding=ft.padding.symmetric(horizontal=12, vertical=8))

        self.page.appbar = ft.AppBar(
            title=ft.Text(APP_TITLE, weight=ft.FontWeight.BOLD, size=18, color=ft.Colors.WHITE),
            bgcolor=NAVY,
            center_title=True,
            actions=[
                ft.IconButton(
                    icon=ft.Icons.SETTINGS,
                    icon_color=ft.Colors.WHITE,
                    tooltip="الإعدادات والنسخ",
                    on_click=lambda _: self.open_settings_view(),
                ),
            ],
        )

        self.page.navigation_bar = ft.NavigationBar(
            bgcolor=ft.Colors.WHITE,
            selected_index=0,
            on_change=self.on_nav_change,
            destinations=[
                ft.NavigationBarDestination(icon=ft.Icons.DASHBOARD_OUTLINED, selected_icon=ft.Icons.DASHBOARD, label="ملخص"),
                ft.NavigationBarDestination(icon=ft.Icons.INVENTORY_2_OUTLINED, selected_icon=ft.Icons.INVENTORY_2, label="المخزون"),
                ft.NavigationBarDestination(icon=ft.Icons.PEOPLE_OUTLINE, selected_icon=ft.Icons.PEOPLE, label="العملاء"),
                ft.NavigationBarDestination(icon=ft.Icons.RECEIPT_LONG_OUTLINED, selected_icon=ft.Icons.RECEIPT_LONG, label="المبيعات"),
                ft.NavigationBarDestination(icon=ft.Icons.ASSESSMENT_OUTLINED, selected_icon=ft.Icons.ASSESSMENT, label="المزيد"),
            ],
        )

        self.page.add(self.body_container)
        self.render_tab(0)

    def cur(self) -> str:
        return self.db.get_setting("currency") or "جنيه"

    def toast(self, msg: str, color: str = SUCCESS):
        sb = ft.SnackBar(ft.Text(msg, color=ft.Colors.WHITE, weight=ft.FontWeight.W_500), bgcolor=color)
        self.page.open(sb)

    def run_bg(self, fn: Callable, ok_msg: str | None = None, on_done: Callable | None = None):
        def worker():
            try:
                res = fn()
                if ok_msg:
                    self.toast(ok_msg, SUCCESS)
                if on_done:
                    on_done(res)
            except AppError as exc:
                self.toast(str(exc), DANGER)
            except Exception as exc:
                self.toast(f"خطأ غير متوقع: {exc}", DANGER)
        threading.Thread(target=worker, daemon=True).start()

    def on_nav_change(self, e):
        idx = e.control.selected_index
        self.current_tab = idx
        self.render_tab(idx)

    def render_tab(self, idx: int):
        self.page.floating_action_button = None
        if idx == 0:
            self.body_container.content = self.build_dashboard()
        elif idx == 1:
            self.body_container.content = self.build_products()
            self.page.floating_action_button = ft.FloatingActionButton(
                icon=ft.Icons.ADD, bgcolor=PRIMARY, on_click=lambda _: self.open_product_dialog()
            )
        elif idx == 2:
            self.body_container.content = self.build_customers()
            self.page.floating_action_button = ft.FloatingActionButton(
                icon=ft.Icons.PERSON_ADD, bgcolor=PRIMARY, on_click=lambda _: self.open_customer_dialog()
            )
        elif idx == 3:
            self.body_container.content = self.build_sales()
            self.page.floating_action_button = ft.FloatingActionButton(
                icon=ft.Icons.ADD_SHOPPING_CART, bgcolor=PRIMARY, on_click=lambda _: self.open_sale_dialog()
            )
        elif idx == 4:
            self.body_container.content = self.build_more_menu()
        self.page.update()

    # ------------------------------------------------------------------ helper
    def _stat_card(self, title: str, value: str, accent: str) -> ft.Container:
        return ft.Container(
            expand=True,
            bgcolor=CARD_BG,
            border_radius=12,
            padding=14,
            border=ft.border.only(right=ft.BorderSide(4, accent)),
            content=ft.Column(
                spacing=4,
                controls=[
                    ft.Text(title, size=12, color=MUTED),
                    ft.Text(value, size=17, weight=ft.FontWeight.BOLD, color=NAVY),
                ],
            ),
        )

    def _safe_int(self, text: str, default: int = 0) -> int:
        try:
            return int(float((text or "").replace(",", "").strip()))
        except (ValueError, OverflowError):
            return default

    # --------------------------------------------------------------- dashboard
    def build_dashboard(self) -> ft.Control:
        cur = self.cur()
        t = self.reports.summary(today(), today())
        m = self.reports.summary(month_start(), today())
        snap = self.reports.snapshot()
        out_items = [p for p in self.inventory.list_products() if p["active"] and p["quantity"] == 0]

        out_list = [
            ft.Container(
                bgcolor=CARD_BG,
                border_radius=10,
                padding=12,
                content=ft.Row(
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    controls=[
                        ft.Text(p["name"], weight=ft.FontWeight.BOLD, color=DANGER),
                        ft.Text(f"{fmt_num(p['sale_price'])} {cur} / {p['unit']}", color=MUTED, size=13),
                    ],
                ),
            )
            for p in out_items
        ]
        if not out_list:
            out_list = [ft.Text("ممتاز! لا توجد أصناف نافدة حالياً.", color=SUCCESS, size=14)]

        return ft.ListView(
            spacing=10,
            controls=[
                ft.Text("ملخص سريع", size=20, weight=ft.FontWeight.BOLD, color=NAVY),
                ft.Row(spacing=10, controls=[
                    self._stat_card("مبيعات اليوم", f"{fmt_num(t['net_sales'])} {cur}", PRIMARY),
                    self._stat_card("تحصيل اليوم", f"{fmt_num(t['net_cash'])} {cur}", SUCCESS),
                ]),
                ft.Row(spacing=10, controls=[
                    self._stat_card("مبيعات الشهر", f"{fmt_num(m['net_sales'])} {cur}", PRIMARY),
                    self._stat_card("تحصيل الشهر", f"{fmt_num(m['net_cash'])} {cur}", SUCCESS),
                ]),
                ft.Row(spacing=10, controls=[
                    self._stat_card("مطلوب من العملاء", f"{fmt_num(snap['receivables'])} {cur}", DANGER),
                    self._stat_card("قيمة المخزن", f"{fmt_num(snap['inventory_value'])} {cur}", PURPLE),
                ]),
                ft.Row(spacing=8, controls=[
                    ft.ElevatedButton("فاتورة جديدة", icon=ft.Icons.ADD, bgcolor=PRIMARY, color=ft.Colors.WHITE,
                                      expand=True, on_click=lambda _: self.open_sale_dialog()),
                    ft.ElevatedButton("تسجيل دفعة", icon=ft.Icons.PAYMENTS, bgcolor=SUCCESS, color=ft.Colors.WHITE,
                                      expand=True, on_click=lambda _: self.open_payment_dialog()),
                ]),
                ft.Divider(height=10),
                ft.Text(f"أصناف نفدت من المخزن ({len(out_items)})", size=16, weight=ft.FontWeight.BOLD, color=NAVY),
                *out_list,
            ],
        )

    # ---------------------------------------------------------------- products
    def build_products(self) -> ft.Control:
        search_field = ft.TextField(hint_text="ابحث عن صنف...", prefix_icon=ft.Icons.SEARCH, dense=True, bgcolor=CARD_BG)
        status_dd = ft.Dropdown(
            value="المتاحة",
            dense=True,
            width=120,
            options=[ft.dropdown.Option("المتاحة"), ft.dropdown.Option("نافدة"), ft.dropdown.Option("مؤرشفة")],
        )
        items_col = ft.ListView(spacing=8, expand=True)
        summary_txt = ft.Text("", size=13, weight=ft.FontWeight.BOLD, color=NAVY)
        all_products = self.inventory.list_products()

        def refresh_list(_=None):
            needle = (search_field.value or "").strip().lower()
            want = status_dd.value
            shown = []
            for p in all_products:
                if want == "مؤرشفة":
                    if p["active"]:
                        continue
                else:
                    if not p["active"]:
                        continue
                    if want == "نافدة" and p["quantity"] != 0:
                        continue
                if needle and needle not in p["name"].lower():
                    continue
                shown.append(p)
            val = sum(p["quantity"] * p["sale_price"] for p in shown)
            summary_txt.value = f"عدد الأصناف: {len(shown)}  |  القيمة: {fmt_num(val)} {self.cur()}"
            items_col.controls = [
                ft.Container(
                    bgcolor=CARD_BG,
                    border_radius=10,
                    padding=12,
                    content=ft.Column(
                        spacing=6,
                        controls=[
                            ft.Row(
                                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                controls=[
                                    ft.Text(p["name"], size=15, weight=ft.FontWeight.BOLD,
                                            color=DANGER if p["quantity"] == 0 else NAVY),
                                    ft.Text(f"{fmt_num(p['sale_price'])} {self.cur()}", weight=ft.FontWeight.BOLD, color=PRIMARY),
                                ],
                            ),
                            ft.Row(
                                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                controls=[
                                    ft.Text(f"المتاح: {fmt_num(p['quantity'])} {p['unit']}",
                                            color=DANGER if p["quantity"] == 0 else MUTED, size=13),
                                    ft.Row(spacing=4, controls=[
                                        ft.IconButton(icon=ft.Icons.ADD_BOX, icon_color=SUCCESS, tooltip="تعديل الكمية",
                                                      on_click=lambda _, prod=p: self.open_stock_dialog(prod)),
                                        ft.IconButton(icon=ft.Icons.EDIT, icon_color=PRIMARY, tooltip="تعديل",
                                                      on_click=lambda _, prod=p: self.open_product_dialog(prod)),
                                        ft.IconButton(icon=ft.Icons.DELETE_OUTLINE, icon_color=DANGER, tooltip="حذف",
                                                      on_click=lambda _, prod=p: self.confirm_delete_product(prod)),
                                    ]),
                                ],
                            ),
                        ],
                    ),
                )
                for p in shown
            ]
            self.page.update()

        search_field.on_change = refresh_list
        status_dd.on_change = refresh_list
        refresh_list()
        return ft.Column(
            expand=True,
            spacing=8,
            controls=[
                ft.Row(controls=[ft.Container(content=search_field, expand=True), status_dd]),
                summary_txt,
                items_col,
            ],
        )

    def open_product_dialog(self, product: dict | None = None):
        name = ft.TextField(label="اسم الصنف *", value=product["name"] if product else "")
        unit = ft.Dropdown(label="الوحدة", value=product["unit"] if product else "قطعة",
                           options=[ft.dropdown.Option(u) for u in UNITS])
        price = ft.TextField(label=f"سعر البيع ({self.cur()})", keyboard_type=ft.KeyboardType.NUMBER,
                             value=str(product["sale_price"]) if product else "0")
        qty = ft.TextField(label="الكمية الافتتاحية", keyboard_type=ft.KeyboardType.NUMBER, value="0")
        active = ft.Checkbox(label="الصنف نشط", value=product["active"] if product else True)

        controls = [name, unit, price, active if product else qty]

        def save(_):
            try:
                self.inventory.save_product(
                    dict(name=name.value, unit=unit.value, sale_price=self._safe_int(price.value),
                         quantity=self._safe_int(qty.value), active=active.value),
                    product["id"] if product else None,
                )
                self.page.close(dlg)
                self.toast("تم حفظ الصنف")
                self.render_tab(self.current_tab)
            except AppError as exc:
                self.toast(str(exc), DANGER)

        dlg = ft.AlertDialog(
            title=ft.Text("تعديل صنف" if product else "صنف جديد"),
            content=ft.Column(tight=True, spacing=8, controls=controls),
            actions=[ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dlg)),
                     ft.ElevatedButton("حفظ", bgcolor=PRIMARY, color=ft.Colors.WHITE, on_click=save)],
        )
        self.page.open(dlg)

    def open_stock_dialog(self, product: dict):
        mode = ft.Dropdown(
            label="العملية",
            value="add",
            options=[
                ft.dropdown.Option("add", "إضافة للمخزن (وارد)"),
                ft.dropdown.Option("sub", "خصم (تالف / فاقد)"),
                ft.dropdown.Option("set", "تعديل الكمية (جرد)"),
            ],
        )
        qty = ft.TextField(label="الكمية", keyboard_type=ft.KeyboardType.NUMBER, value="0")
        note = ft.TextField(label="ملاحظة")

        def save(_):
            try:
                q = self._safe_int(qty.value)
                if mode.value == "add":
                    self.inventory.receive_stock(product["id"], q, note.value or "")
                elif mode.value == "sub":
                    self.inventory.adjust_stock(product["id"], -q, note.value or "تالف/فاقد")
                else:
                    self.inventory.set_stock_count(product["id"], q, note.value or "جرد")
                self.page.close(dlg)
                self.toast("تم تحديث الكمية")
                self.render_tab(self.current_tab)
            except AppError as exc:
                self.toast(str(exc), DANGER)

        dlg = ft.AlertDialog(
            title=ft.Text(f"تعديل كمية: {product['name']}"),
            content=ft.Column(tight=True, spacing=8, controls=[
                ft.Text(f"المتاح حالياً: {fmt_num(product['quantity'])} {product['unit']}", color=MUTED),
                mode, qty, note
            ]),
            actions=[ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dlg)),
                     ft.ElevatedButton("حفظ", bgcolor=SUCCESS, color=ft.Colors.WHITE, on_click=save)],
        )
        self.page.open(dlg)

    def confirm_delete_product(self, product: dict):
        def do_del(_):
            try:
                res = self.inventory.delete_product(product["id"])
                self.page.close(dlg)
                self.toast("تم حذف الصنف" if res == "deleted" else "تمت أرشفة الصنف لوجود فواتير")
                self.render_tab(self.current_tab)
            except AppError as exc:
                self.toast(str(exc), DANGER)

        dlg = ft.AlertDialog(
            title=ft.Text("تأكيد الحذف"),
            content=ft.Text(f"هل تريد حذف الصنف «{product['name']}»؟"),
            actions=[ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dlg)),
                     ft.ElevatedButton("حذف", bgcolor=DANGER, color=ft.Colors.WHITE, on_click=do_del)],
        )
        self.page.open(dlg)

    # --------------------------------------------------------------- customers
    def build_customers(self) -> ft.Control:
        search_field = ft.TextField(hint_text="ابحث عن عميل...", prefix_icon=ft.Icons.SEARCH, dense=True, bgcolor=CARD_BG)
        status_dd = ft.Dropdown(
            value="النشطون",
            dense=True,
            width=125,
            options=[ft.dropdown.Option(x) for x in ("النشطون", "مطلوب منهم", "لهم", "خالصون", "مؤرشفون")],
        )
        items_col = ft.ListView(spacing=8, expand=True)
        summary_txt = ft.Text("", size=13, weight=ft.FontWeight.BOLD, color=NAVY)
        all_custs = self.customers.list_customers()

        def refresh_list(_=None):
            needle = (search_field.value or "").strip().lower()
            want = status_dd.value
            shown = []
            for c in all_custs:
                if want == "مؤرشفون":
                    if c["active"]:
                        continue
                else:
                    if not c["active"]:
                        continue
                    if want == "مطلوب منهم" and c["balance"] <= 0:
                        continue
                    if want == "لهم" and c["balance"] >= 0:
                        continue
                    if want == "خالصون" and c["balance"] != 0:
                        continue
                if needle and needle not in f"{c['name']} {c['phone']}".lower():
                    continue
                shown.append(c)
            debt = sum(c["balance"] for c in shown if c["balance"] > 0)
            summary_txt.value = f"العدد: {len(shown)}  |  المطلوب منهم: {fmt_num(debt)} {self.cur()}"
            items_col.controls = [
                ft.Container(
                    bgcolor=CARD_BG,
                    border_radius=10,
                    padding=12,
                    content=ft.Column(
                        spacing=4,
                        controls=[
                            ft.Row(
                                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                controls=[
                                    ft.Text(c["name"], size=15, weight=ft.FontWeight.BOLD, color=NAVY),
                                    ft.Text(fmt_due(c["balance"]), size=15, weight=ft.FontWeight.BOLD,
                                            color=DANGER if c["balance"] > 0 else (SUCCESS if c["balance"] < 0 else MUTED)),
                                ],
                            ),
                            ft.Row(
                                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                controls=[
                                    ft.Text(c["phone"] or "بدون هاتف", size=12, color=MUTED),
                                    ft.Row(spacing=4, controls=[
                                        ft.IconButton(icon=ft.Icons.PAYMENTS, icon_color=SUCCESS, tooltip="دفعة",
                                                      on_click=lambda _, cu=c: self.open_payment_dialog(cu["id"])),
                                        ft.IconButton(icon=ft.Icons.RECEIPT, icon_color=PURPLE, tooltip="كشف حساب",
                                                      on_click=lambda _, cu=c: self.open_statement_dialog(cu["id"])),
                                        ft.IconButton(icon=ft.Icons.EDIT, icon_color=PRIMARY, tooltip="تعديل",
                                                      on_click=lambda _, cu=c: self.open_customer_dialog(cu)),
                                    ]),
                                ],
                            ),
                        ],
                    ),
                )
                for c in shown
            ]
            self.page.update()

        search_field.on_change = refresh_list
        status_dd.on_change = refresh_list
        refresh_list()
        return ft.Column(
            expand=True,
            spacing=8,
            controls=[
                ft.Row(controls=[ft.Container(content=search_field, expand=True), status_dd]),
                summary_txt,
                items_col,
            ],
        )

    def open_customer_dialog(self, customer: dict | None = None):
        name = ft.TextField(label="اسم العميل *", value=customer["name"] if customer else "")
        phone = ft.TextField(label="الهاتف", value=customer["phone"] if customer else "")
        address = ft.TextField(label="العنوان", value=customer["address"] if customer else "")
        opening = ft.TextField(label=f"مبلغ سابق مطلوب منه ({self.cur()})", keyboard_type=ft.KeyboardType.NUMBER,
                               value=str(customer["opening_balance"]) if customer else "0")
        notes = ft.TextField(label="ملاحظات", multiline=True, value=customer["notes"] if customer else "")
        active = ft.Checkbox(label="العميل نشط", value=customer["active"] if customer else True)

        def save(_):
            try:
                self.customers.save_customer(
                    dict(name=name.value, phone=phone.value, address=address.value,
                         notes=notes.value, opening_balance=self._safe_int(opening.value), active=active.value),
                    customer["id"] if customer else None,
                )
                self.page.close(dlg)
                self.toast("تم حفظ العميل")
                self.render_tab(self.current_tab)
            except AppError as exc:
                self.toast(str(exc), DANGER)

        dlg = ft.AlertDialog(
            title=ft.Text("تعديل عميل" if customer else "عميل جديد"),
            content=ft.Column(tight=True, spacing=8, scroll=ft.ScrollMode.AUTO,
                              controls=[name, phone, address, opening, notes, active]),
            actions=[ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dlg)),
                     ft.ElevatedButton("حفظ", bgcolor=PRIMARY, color=ft.Colors.WHITE, on_click=save)],
        )
        self.page.open(dlg)

    def open_statement_dialog(self, customer_id: int):
        st = self.customers.statement(customer_id)
        rows = [
            ft.Container(
                padding=8,
                border=ft.border.only(bottom=ft.BorderSide(1, "#E2E8F0")),
                content=ft.Column(spacing=2, controls=[
                    ft.Text(f"{r['date']:%Y-%m-%d}" if r["date"] else "رصيد افتتاحي", size=11, color=MUTED),
                    ft.Text(r["label"], size=13, weight=ft.FontWeight.W_500),
                    ft.Row(alignment=ft.MainAxisAlignment.SPACE_BETWEEN, controls=[
                        ft.Text(f"عليه: {fmt_num(r['debit'])}" if r["debit"]
                                else (f"دفع: {fmt_num(r['credit'])}" if r["credit"] else ""),
                                size=12, color=DANGER if r["debit"] else SUCCESS),
                        ft.Text(f"الرصيد: {fmt_due(r['balance'])}", size=12, weight=ft.FontWeight.BOLD),
                    ]),
                ]),
            )
            for r in st["rows"]
        ]
        dlg = ft.AlertDialog(
            title=ft.Text(f"كشف حساب: {st['customer']['name']}"),
            content=ft.Container(
                width=360, height=400,
                content=ft.Column(controls=[
                    ft.ListView(expand=True, controls=rows),
                    ft.Text(f"الصافي المطلوب منه: {fmt_due(st['balance'])} {self.cur()}",
                            weight=ft.FontWeight.BOLD, size=14, color=NAVY),
                ]),
            ),
            actions=[ft.TextButton("إغلاق", on_click=lambda _: self.page.close(dlg))],
        )
        self.page.open(dlg)

    # ------------------------------------------------------------------- sales
    def build_sales(self) -> ft.Control:
        sales_list = self.sales.list_sales()
        total = sum(s["total"] for s in sales_list)
        rem = sum(max(s["remaining"], 0) for s in sales_list)
        items = [
            ft.Container(
                bgcolor=CARD_BG,
                border_radius=10,
                padding=12,
                content=ft.Column(
                    spacing=4,
                    controls=[
                        ft.Row(alignment=ft.MainAxisAlignment.SPACE_BETWEEN, controls=[
                            ft.Text(f"{s['number']} — {s['customer_name']}", weight=ft.FontWeight.BOLD, color=NAVY),
                            ft.Text(f"{s['date']:%Y-%m-%d}", size=12, color=MUTED),
                        ]),
                        ft.Text(s["items_summary"], size=12, color=MUTED),
                        ft.Row(alignment=ft.MainAxisAlignment.SPACE_BETWEEN, controls=[
                            ft.Text(f"الإجمالي: {fmt_num(s['total'])} | المدفوع: {fmt_num(s['paid'])}", size=13),
                            ft.Text(f"متبقي: {fmt_num(s['remaining'])}", size=13, weight=ft.FontWeight.BOLD,
                                    color=DANGER if s["remaining"] > 0 else SUCCESS),
                        ]),
                        ft.Row(alignment=ft.MainAxisAlignment.END, spacing=4, controls=[
                            ft.TextButton("حذف الفاتورة", on_click=lambda _, sa=s: self.confirm_delete_sale(sa),
                                          style=ft.ButtonStyle(color=DANGER)),
                        ]),
                    ],
                ),
            )
            for s in sales_list
        ]
        return ft.Column(
            expand=True,
            spacing=8,
            controls=[
                ft.Text(f"الفواتير: {len(sales_list)}  |  الإجمالي: {fmt_num(total)}  |  المتبقي: {fmt_num(rem)} {self.cur()}",
                        size=13, weight=ft.FontWeight.BOLD, color=NAVY),
                ft.ListView(expand=True, spacing=8, controls=items),
            ],
        )

    def open_sale_dialog(self):
        custs = [c for c in self.customers.list_customers() if c["active"]]
        prods = [p for p in self.inventory.list_products() if p["active"]]
        if not custs:
            return self.toast("أضف عميلاً واحداً على الأقل أولاً", DANGER)
        if not prods:
            return self.toast("أضف صنفاً واحداً على الأقل أولاً", DANGER)

        cust_dd = ft.Dropdown(label="العميل *", options=[ft.dropdown.Option(str(c["id"]), c["name"]) for c in custs])
        prod_dd = ft.Dropdown(label="الصنف", options=[ft.dropdown.Option(str(p["id"]), p["name"]) for p in prods])
        qty_tf = ft.TextField(label="الكمية", keyboard_type=ft.KeyboardType.NUMBER, value="1", width=90)
        price_tf = ft.TextField(label="السعر", keyboard_type=ft.KeyboardType.NUMBER, value="0", width=110)
        lines: list[dict] = []
        lines_col = ft.Column(spacing=4)
        total_lbl = ft.Text("الإجمالي: 0", weight=ft.FontWeight.BOLD, size=15, color=PRIMARY)
        paid_tf = ft.TextField(label="المدفوع الآن", keyboard_type=ft.KeyboardType.NUMBER, value="0")
        method_dd = ft.Dropdown(label="طريقة الدفع", value="نقدي",
                                options=[ft.dropdown.Option(m) for m in PAYMENT_METHODS])
        note_tf = ft.TextField(label="ملاحظة")

        def on_prod_change(_):
            p = next((x for x in prods if str(x["id"]) == prod_dd.value), None)
            if p:
                price_tf.value = str(p["sale_price"])
                self.page.update()

        prod_dd.on_change = on_prod_change

        def recalc():
            tot = sum(l["qty"] * l["unit_price"] for l in lines)
            total_lbl.value = f"الإجمالي: {fmt_num(tot)} {self.cur()}"
            paid_tf.value = str(tot)
            lines_col.controls = [
                ft.Row(alignment=ft.MainAxisAlignment.SPACE_BETWEEN, controls=[
                    ft.Text(f"{l['name']} × {l['qty']} ({fmt_num(l['qty'] * l['unit_price'])})", size=13),
                    ft.IconButton(icon=ft.Icons.CLOSE, icon_size=18, icon_color=DANGER,
                                  on_click=lambda _, i=idx: (lines.pop(i), recalc())),
                ])
                for idx, l in enumerate(lines)
            ]
            self.page.update()

        def add_line(_):
            p = next((x for x in prods if str(x["id"]) == prod_dd.value), None)
            if not p:
                return self.toast("اختر الصنف أولاً", DANGER)
            q = self._safe_int(qty_tf.value)
            pr = self._safe_int(price_tf.value)
            if q <= 0:
                return self.toast("الكمية يجب أن تكون أكبر من صفر", DANGER)
            lines.append(dict(product_id=p["id"], name=p["name"], qty=q, unit_price=pr))
            recalc()

        def save(_):
            try:
                if not cust_dd.value:
                    raise AppError("اختر العميل أولاً")
                self.sales.create_sale(
                    int(cust_dd.value), lines, self._safe_int(paid_tf.value),
                    method_dd.value or "نقدي", today(), note_tf.value or ""
                )
                self.page.close(dlg)
                self.toast("تم حفظ الفاتورة")
                self.render_tab(self.current_tab)
            except AppError as exc:
                self.toast(str(exc), DANGER)

        dlg = ft.AlertDialog(
            title=ft.Text("فاتورة بيع جديدة"),
            content=ft.Container(
                width=360,
                content=ft.Column(
                    tight=True, spacing=8, scroll=ft.ScrollMode.AUTO,
                    controls=[
                        cust_dd, prod_dd,
                        ft.Row(controls=[qty_tf, price_tf, ft.ElevatedButton("إضافة", bgcolor=SUCCESS, color=ft.Colors.WHITE, on_click=add_line)]),
                        lines_col, total_lbl, paid_tf, method_dd, note_tf,
                    ],
                ),
            ),
            actions=[ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dlg)),
                     ft.ElevatedButton("حفظ الفاتورة", bgcolor=PRIMARY, color=ft.Colors.WHITE, on_click=save)],
        )
        self.page.open(dlg)

    def confirm_delete_sale(self, sale: dict):
        def do_del(_):
            try:
                self.sales.delete_sale(sale["id"])
                self.page.close(dlg)
                self.toast("تم حذف الفاتورة وإرجاع الكميات للمخزن")
                self.render_tab(self.current_tab)
            except AppError as exc:
                self.toast(str(exc), DANGER)

        dlg = ft.AlertDialog(
            title=ft.Text("حذف الفاتورة"),
            content=ft.Text(f"هل تريد حذف الفاتورة {sale['number']} نهائياً؟"),
            actions=[ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dlg)),
                     ft.ElevatedButton("حذف", bgcolor=DANGER, color=ft.Colors.WHITE, on_click=do_del)],
        )
        self.page.open(dlg)

    # ---------------------------------------------------------------- payments
    def open_payment_dialog(self, customer_id: int | None = None):
        custs = [c for c in self.customers.list_customers() if c["active"]]
        if not custs:
            return self.toast("لا يوجد عملاء نشطون", DANGER)
        cust_dd = ft.Dropdown(
            label="العميل *",
            value=str(customer_id) if customer_id else None,
            options=[ft.dropdown.Option(str(c["id"]), f"{c['name']} ({fmt_due(c['balance'])})") for c in custs],
        )
        kind_dd = ft.Dropdown(label="العملية", value="in", options=[
            ft.dropdown.Option("in", "استلام مبلغ من العميل"),
            ft.dropdown.Option("out", "رد مبلغ للعميل"),
        ])
        amount_tf = ft.TextField(label=f"المبلغ ({self.cur()})", keyboard_type=ft.KeyboardType.NUMBER, value="0")
        method_dd = ft.Dropdown(label="الطريقة", value="نقدي",
                                options=[ft.dropdown.Option(m) for m in PAYMENT_METHODS])
        note_tf = ft.TextField(label="ملاحظة")

        def save(_):
            try:
                if not cust_dd.value:
                    raise AppError("اختر العميل")
                self.payments.add_payment(int(cust_dd.value), kind_dd.value, self._safe_int(amount_tf.value),
                                          method_dd.value or "نقدي", today(), note_tf.value or "")
                self.page.close(dlg)
                self.toast("تم تسجيل الدفعة")
                self.render_tab(self.current_tab)
            except AppError as exc:
                self.toast(str(exc), DANGER)

        dlg = ft.AlertDialog(
            title=ft.Text("تسجيل دفعة"),
            content=ft.Column(tight=True, spacing=8, controls=[cust_dd, kind_dd, amount_tf, method_dd, note_tf]),
            actions=[ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dlg)),
                     ft.ElevatedButton("حفظ", bgcolor=SUCCESS, color=ft.Colors.WHITE, on_click=save)],
        )
        self.page.open(dlg)

    # --------------------------------------------------------------- more menu
    def build_more_menu(self) -> ft.Control:
        def send_weekly(_):
            self.toast("جاري إنشاء وإرسال تقرير الأسبوع...", PRIMARY)
            self.run_bg(lambda: self.reports.send_telegram(self.reports.report_weekly()),
                        "تم إرسال تقرير الأسبوع على تليجرام")

        def make_bk(_):
            self.run_bg(self.backups.create_backup, "تم إنشاء نسخة احتياطية محلية")

        def upload_tg(_):
            def task():
                if not self.backups.upload_to_telegram():
                    raise AppError("اضبط توكن البوت ورقم الشات من الإعدادات أولاً")
            self.run_bg(task, "تم رفع قاعدة البيانات على تليجرام")

        def tile(icon, title, subtitle, color, on_click):
            return ft.Container(
                bgcolor=CARD_BG, border_radius=12, padding=14, ink=True, on_click=on_click,
                content=ft.Row(controls=[
                    ft.Icon(icon, color=color, size=28),
                    ft.Column(spacing=2, controls=[
                        ft.Text(title, size=15, weight=ft.FontWeight.BOLD, color=NAVY),
                        ft.Text(subtitle, size=12, color=MUTED),
                    ]),
                ]),
            )

        return ft.ListView(
            spacing=10,
            controls=[
                ft.Text("العمليات والتقارير والنسخ", size=19, weight=ft.FontWeight.BOLD, color=NAVY),
                tile(ft.Icons.PAYMENTS, "تسجيل دفعة عميل", "استلام أو رد مبلغ", SUCCESS, lambda _: self.open_payment_dialog()),
                tile(ft.Icons.SEND, "إرسال تقرير الأسبوع على تليجرام", "ملخص آخر 7 أيام + جرد المخزن PDF", PRIMARY, send_weekly),
                tile(ft.Icons.BACKUP, "نسخة احتياطية الآن", "حفظ قاعدة البيانات على الموبايل", PURPLE, make_bk),
                tile(ft.Icons.CLOUD_UPLOAD, "رفع نسخة على تليجرام", "إرسال ملف shop.db لشات البوت", PRIMARY, upload_tg),
                tile(ft.Icons.SETTINGS, "الإعدادات", "اسم المكان، العملة، وتوكن تليجرام", NAVY, lambda _: self.open_settings_view()),
            ],
        )

    def open_settings_view(self):
        shop = ft.TextField(label="اسم المكان", value=self.db.get_setting("shop_name"))
        phone = ft.TextField(label="الهاتف", value=self.db.get_setting("shop_phone"))
        cur = ft.TextField(label="العملة", value=self.db.get_setting("currency"))
        tg_token = ft.TextField(label="توكن بوت تليجرام", password=True, can_reveal_password=True,
                                value=self.db.get_setting("telegram_token"))
        tg_chat = ft.TextField(label="رقم الشات (Chat ID)", value=self.db.get_setting("telegram_chat"))

        def save(_):
            self.db.set_setting("shop_name", (shop.value or "المخزن").strip())
            self.db.set_setting("shop_phone", (phone.value or "").strip())
            self.db.set_setting("currency", (cur.value or "جنيه").strip())
            self.db.set_setting("telegram_token", (tg_token.value or "").strip())
            self.db.set_setting("telegram_chat", (tg_chat.value or "").strip())
            self.page.close(dlg)
            self.toast("تم حفظ الإعدادات")
            self.render_tab(self.current_tab)

        dlg = ft.AlertDialog(
            title=ft.Text("الإعدادات"),
            content=ft.Column(tight=True, spacing=8, scroll=ft.ScrollMode.AUTO,
                              controls=[shop, phone, cur, ft.Divider(), tg_token, tg_chat]),
            actions=[ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dlg)),
                     ft.ElevatedButton("حفظ", bgcolor=PRIMARY, color=ft.Colors.WHITE, on_click=save)],
        )
        self.page.open(dlg)


def main(page: ft.Page):
    ShopApp(page)


if __name__ == "__main__":
    ft.app(target=main)

