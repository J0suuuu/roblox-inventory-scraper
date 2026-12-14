import json
import logging
import math
import queue
import re
import sqlite3
import threading
import time
import tkinter as tk
import webbrowser
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from logging.handlers import RotatingFileHandler
from tkinter import ttk

from roblox import CATEGORIES, OFF_SALE, ON_SALE, UNKNOWN, InventoryRestricted, Item, Roblox, user_error
from price_archive import archived_price
from storage import Cache

BG, PANEL, FIELD = "#111723", "#1a2332", "#232f42"
TEXT, MUTED, ACCENT = "#edf3ff", "#a9b8ce", "#68e2c0"
ITEM_COLUMNS = ("name", "category", "limited", "state", "price", "creator", "id")
DATA = Path.home() / "AppData" / "Local" / "RobloxInv" / "usuarios.json"
PARTIAL_INVENTORY = next(Path(__file__).parent.glob("inventario-parcial-*.json"), None)
LOG = logging.getLogger("roblox_inv")
SORTS = ("Nombre A–Z", "Nombre Z–A", "Precio ↑", "Precio ↓", "Categoría", "ID")
DATE_SORTS = ("Obtención ↑", "Obtención ↓")
INVENTORY_SORTS = ("En inventario A–Z", "En inventario Z–A")
LIMITED_FILTERS = {"Limitados": True, "No limitados": False, "Sin datos": None}


def parse_user_input(text):
    value = text.strip()
    if re.fullmatch(r"[0-9]+", value):
        digits = value.lstrip("0")
        if 1 <= len(digits) <= 19 and int(digits) < 2 ** 63:
            return int(digits)
        return None
    username = value.removeprefix("@")
    if re.fullmatch(r"[A-Za-z0-9_]{1,20}", username):
        return username.casefold()
    return None


def roblox_items(items):
    return {(item.item_type, item.id): item for item in items
            if item.official_creator is True
            or item.official_creator is None and item.creator.strip().casefold() == "roblox"}


def select_items(items, search, category, availability, rarity, minimum, maximum, order):
    query = search.casefold().strip().split()
    result = []
    for item in items:
        haystack = f"{item.name} {item.id} {item.creator}".casefold()
        if not all(word in haystack for word in query):
            continue
        if category != "Todas" and item.category != category:
            continue
        if availability != "Todos" and item.state != availability:
            continue
        if rarity in LIMITED_FILTERS and item.limited is not LIMITED_FILTERS[rarity]:
            continue
        price = item.display_price
        if minimum is not None and (price is None or price < minimum):
            continue
        if maximum is not None and (price is None or price > maximum):
            continue
        result.append(item)

    result.sort(key=lambda item: (item.name.casefold(), item.id))
    if order == SORTS[1]:
        result.reverse()
    elif order in SORTS[2:4]:
        direction = 1 if order == SORTS[2] else -1
        result.sort(key=lambda item: (item.display_price is None, direction * (item.display_price or 0)))
    elif order == SORTS[4]:
        result.sort(key=lambda item: item.category.casefold())
    elif order == SORTS[5]:
        result.sort(key=lambda item: item.id)
    elif order in DATE_SORTS:
        direction = 1 if order == DATE_SORTS[0] else -1
        result.sort(key=lambda item: (item.acquired_at is None, direction * (item.acquired_at or 0)))
    return result


class InventoryApp:
    def __init__(self, root):
        self.root = root
        root.title("Roblox Inv")
        root.geometry("1220x760")
        root.minsize(1000, 620)
        root.configure(bg=BG)
        self.users = {}
        self.rap_values = {}
        self.rap_queue = {}
        self.imported_users = set()
        self.cache = {}
        self.restricted_users = set()
        self.jobs = queue.Queue()
        self.pending = set()
        self.statuses = {}
        self.current = None
        self.compare_user = None
        self.comparison_rows = {}
        self.comparison_size = 0
        self.visible = []
        self.rows = {}
        self.row_presentation = {}
        self.changing_filters = False
        self.archive_tasks = queue.Queue()
        self.archive_pending = set()
        self.archive_checked = {}
        self.archive_workers = []
        self.closing = threading.Event()
        self.images = {}
        self.image_rows = {}
        self.image_attempts = {}
        self.image_timer = None
        self.image_retry_timer = None
        self.placeholder = tk.PhotoImage(master=root, width=30, height=30)
        self.placeholder.put(FIELD, to=(3, 3, 27, 27))
        self.store = self.open_cache()
        self.partial = json.loads(PARTIAL_INVENTORY.read_text(encoding="utf-8")) if PARTIAL_INVENTORY else {}
        self.partial_id = self.partial.get("userId")
        self.restore_users()
        self.styles()
        self.layout()
        partial_id = self.partial_id
        if partial_id is not None and partial_id not in self.imported_users:
            name = self.partial["username"]
            self.users.setdefault(partial_id, {"id": partial_id, "name": name, "displayName": name})
            self.imported_users.add(partial_id)
            self.save_users()
        self.populate_users()
        if self.users:
            self.choose(next(iter(self.users)))
        self.poll_timer = root.after(100, self.poll)
        root.protocol("WM_DELETE_WINDOW", self.close)

    def close(self):
        self.closing.set()
        for _ in self.archive_workers:
            self.archive_tasks.put(None)
        self.root.after_cancel(self.poll_timer)
        if self.image_timer is not None:
            self.root.after_cancel(self.image_timer)
        if self.image_retry_timer is not None:
            self.root.after_cancel(self.image_retry_timer)
        self.root.destroy()

    def open_cache(self):
        try:
            DATA.parent.mkdir(parents=True, exist_ok=True)
            if not LOG.handlers:
                handler = RotatingFileHandler(DATA.with_name("actividad.log"), maxBytes=1_000_000,
                                              backupCount=2, encoding="utf-8")
                handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
                LOG.addHandler(handler)
                LOG.setLevel(logging.INFO)
            return Cache(DATA.with_name("cache.sqlite3"))
        except (OSError, sqlite3.Error):
            LOG.exception("No se pudo abrir la caché local")
            return None

    def restore_users(self):
        try:
            records = json.loads(DATA.read_text(encoding="utf-8"))
            if isinstance(records, dict):
                self.imported_users = set(records.get("importedUsers", []))
                records = records["users"]
            self.users = {row["id"]: row for row in records}
        except (OSError, ValueError, TypeError, KeyError):
            pass

    def save_users(self):
        try:
            DATA.parent.mkdir(parents=True, exist_ok=True)
            temp = DATA.with_suffix(".tmp")
            records = {"users": list(self.users.values()), "importedUsers": sorted(self.imported_users)}
            temp.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(DATA)
        except OSError:
            self.add_status.set("No se pudo guardar la lista de usuarios.")

    def styles(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10), background=BG, foreground=TEXT)
        style.configure("Side.TFrame", background=PANEL)
        style.configure("Side.TLabel", background=PANEL, foreground=TEXT)
        style.configure("Hint.TLabel", foreground=MUTED)
        style.configure("Title.TLabel", foreground=TEXT, font=("Segoe UI", 25, "bold"))
        style.configure("TButton", background=FIELD, foreground=TEXT, padding=(10, 7), borderwidth=0)
        style.map("TButton", background=[("active", "#34455d")], foreground=[("disabled", MUTED)])
        style.configure("Accent.TButton", background=ACCENT, foreground="#101b20")
        style.map("Accent.TButton", background=[("active", "#91f3d9")])
        style.configure("TEntry", fieldbackground=FIELD, foreground=TEXT, insertcolor=TEXT, padding=6)
        style.configure("TCombobox", fieldbackground=FIELD, foreground=TEXT, arrowcolor=TEXT, padding=5)
        style.map("TCombobox", fieldbackground=[("readonly", FIELD)], foreground=[("readonly", TEXT)], selectbackground=[("readonly", FIELD)])
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT, rowheight=36, borderwidth=0)
        style.configure("Users.Treeview", rowheight=27)
        style.configure("Treeview.Heading", background=FIELD, foreground=TEXT, padding=(7, 7))
        style.map("Treeview", background=[("selected", "#30516a")])
        self.root.option_add("*TCombobox*Listbox.background", FIELD)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)

    def layout(self):
        sidebar = ttk.Frame(self.root, style="Side.TFrame", padding=18, width=238)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        ttk.Label(sidebar, text="Usuarios", style="Side.TLabel", font=("Segoe UI", 16, "bold")).pack(anchor="w", pady=(1, 16))
        ttk.Label(sidebar, text="ID o nombre de usuario", style="Side.TLabel").pack(anchor="w")
        self.user_input = ttk.Entry(sidebar)
        self.user_input.pack(fill="x", pady=(5, 8))
        self.user_input.bind("<Return>", lambda event: self.add_user())
        ttk.Button(sidebar, text="Añadir usuario", style="Accent.TButton", command=self.add_user).pack(fill="x")
        self.add_status = tk.StringVar()
        if self.store is None:
            self.add_status.set("Caché local no disponible.")
        ttk.Label(sidebar, textvariable=self.add_status, style="Side.TLabel", wraplength=198).pack(fill="x", pady=(5, 8))
        people_panel = ttk.Frame(sidebar, style="Side.TFrame")
        people_panel.pack(fill="both", expand=True)
        self.people = ttk.Treeview(people_panel, show="tree", selectmode="browse", style="Users.Treeview")
        self.people.tag_configure("rap", foreground=ACCENT, font=("Segoe UI", 9, "bold"))
        self.people.column("#0", width=178, minwidth=80)
        self.people.pack(side="left", fill="both", expand=True)
        people_scroll = ttk.Scrollbar(people_panel, orient="vertical", command=self.people.yview)
        people_scroll.pack(side="right", fill="y")
        self.people.configure(yscrollcommand=lambda first, last: self.on_scroll(people_scroll, first, last))
        self.people.bind("<<TreeviewSelect>>", lambda event: self.switch_user())
        ttk.Button(sidebar, text="Quitar usuario", command=self.remove_user).pack(fill="x", pady=(10, 5))
        ttk.Button(sidebar, text="Recargar todos", command=self.reload_all).pack(fill="x")

        main = ttk.Frame(self.root, padding=(24, 18))
        main.pack(fill="both", expand=True)
        header = ttk.Frame(main)
        header.pack(fill="x")
        self.title = tk.StringVar(value="Inventario")
        self.subtitle = tk.StringVar(value="Añade un usuario por su ID.")
        self.archive_status = tk.StringVar()
        ttk.Button(header, text="Recargar inventario", command=self.reload_current).pack(side="right")
        self.compare_btn = ttk.Button(header, text="Comparar inventarios", command=self.toggle_comparison)
        self.compare_btn.pack(side="right", padx=(0, 8))
        ttk.Label(header, textvariable=self.title, style="Title.TLabel").pack(anchor="w")
        ttk.Label(main, textvariable=self.subtitle, style="Hint.TLabel").pack(anchor="w", pady=(2, 0))
        ttk.Label(main, textvariable=self.archive_status, style="Hint.TLabel").pack(anchor="w", pady=(1, 10))
        self.compare_text = tk.StringVar()
        ttk.Label(main, textvariable=self.compare_text, style="Hint.TLabel").pack(anchor="w")

        filters = ttk.Frame(main)
        filters.pack(fill="x", pady=(0, 12))
        self.filters = {}
        self.filter_widget(filters, "search", "Nombre, ID o creador", "", 0, 0)
        self.filter_widget(filters, "category", "Categoría", "Todas", 0, 1, ("Todas", *sorted(set(CATEGORIES.values())), "Otro"))
        self.filter_widget(filters, "state", "Disponibilidad", "Todos", 0, 2, ("Todos", ON_SALE, OFF_SALE, UNKNOWN))
        self.filter_widget(filters, "sort", "Orden", SORTS[0], 0, 3, SORTS)
        self.filter_widget(filters, "rarity", "Limited", "Todos", 1, 0, ("Todos", *LIMITED_FILTERS))
        self.filter_widget(filters, "min", "Mínimo (R$)", "", 1, 1)
        self.filter_widget(filters, "max", "Máximo (R$)", "", 1, 2)
        ttk.Button(filters, text="Limpiar filtros", command=self.clear_filters).grid(row=3, column=3, sticky="ew", padx=(0, 8))

        table = ttk.Frame(main)
        table.pack(fill="both", expand=True)
        columns = (*ITEM_COLUMNS, "obtained", "record", "present")
        self.tree = ttk.Treeview(table, columns=columns, displaycolumns=ITEM_COLUMNS,
                                 show=("tree", "headings"), selectmode="browse")
        self.tree.heading("#0", text="Imagen")
        self.tree.column("#0", width=64, minwidth=60, stretch=False)
        sizes = (215, 106, 66, 115, 77, 120, 115, 105, 130, 130)
        labels = ("Objeto", "Categoría", "Limited", "Disponibilidad", "Precio R$", "Creador", "ID",
                  "Obtención", "Registro", "En inventario")
        for key, label, size in zip(columns, labels, sizes):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=size, minwidth=60, anchor="e" if key in ("price", "id") else "w")
        self.tree.heading("price", command=self.toggle_price)
        self.tree.heading("name", command=self.toggle_name)
        self.tree.heading("category", command=lambda: self.filters["sort"].set(SORTS[4]))
        self.tree.heading("obtained", command=self.toggle_date_sort)
        self.tree.tag_configure("alternate", background="#202b3d")
        self.tree.tag_configure("shared", background="#c6ead5", foreground="#172d24")
        self.tree.tag_configure("exclusive_first", background="#f5c2c4", foreground="#421b24")
        self.tree.tag_configure("exclusive_second", background="#f6d4ca", foreground="#46241e")
        self.tree.heading("present", command=self.toggle_inventory_sort)
        self.tree.bind("<Double-1>", lambda event: self.open_item())
        self.tree.bind("<Return>", lambda event: self.open_item())
        self.tree.bind("<<TreeviewSelect>>", lambda event: self.update_history_button())
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        scrollbar.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=lambda first, last: self.on_scroll(scrollbar, first, last))
        self.tree.pack(fill="both", expand=True)

        footer = ttk.Frame(main)
        footer.pack(fill="x", pady=(10, 0))
        self.count = tk.StringVar()
        ttk.Label(footer, textvariable=self.count, style="Hint.TLabel").pack(side="left")
        ttk.Button(footer, text="Abrir ficha", command=self.open_item).pack(side="right", padx=(8, 0))
        self.history_btn = ttk.Button(footer, text="Historial en Rotility",
                                      command=self.open_history, state="disabled")
        self.history_btn.pack(side="right", padx=(8, 0))
        self.total_value = tk.StringVar()
        ttk.Label(main, textvariable=self.total_value, font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(3, 0))
        self.render()

    def filter_widget(self, parent, key, label, default, row, column, values=None):
        value = tk.StringVar(value=default)
        self.filters[key] = value
        parent.columnconfigure(column, weight=1)
        ttk.Label(parent, text=label, style="Hint.TLabel").grid(row=row * 2, column=column, sticky="w")
        if values:
            widget = ttk.Combobox(parent, textvariable=value, values=values, state="readonly", width=13)
        else:
            widget = ttk.Entry(parent, textvariable=value, width=14)
        widget.grid(row=row * 2 + 1, column=column, sticky="ew", padx=(0, 8), pady=(2, 6))
        if key == "sort":
            self.sort_picker = widget
        value.trace_add("write", self.render)

    def clear_filters(self):
        self.changing_filters = True
        try:
            for key, default in zip(("search", "category", "state", "sort", "rarity", "min", "max"),
                                    ("", "Todas", "Todos", SORTS[0], "Todos", "", "")):
                self.filters[key].set(default)
        finally:
            self.changing_filters = False
        self.render()

    def populate_users(self):
        self.people.delete(*self.people.get_children())
        for row in self.users.values():
            user_id = row["id"]
            self.people.insert("", "end", iid=str(user_id), text=f"@{row['name']}",
                               image=self.images.get(("Avatar", user_id), self.placeholder), open=True)
            self.people.insert(str(user_id), "end", iid=f"rap:{user_id}",
                               text=self.rap_label(user_id), tags=("rap",))
        self.refresh_rap(self.users)
        self.schedule_images()

    def rap_label(self, user_id):
        if user_id not in self.rap_values:
            return "RAP …"
        rap = self.rap_values[user_id]
        return "RAP —" if rap is None else f"RAP {rap:,} R$"

    def refresh_rap(self, user_ids, force=False):
        for user_id in user_ids:
            if (user_id in self.users and ("rap", user_id) not in self.pending
                    and (force or user_id not in self.rap_values)):
                self.rap_queue[user_id] = force or self.rap_queue.get(user_id, False)
        self.load_next_rap()

    def load_next_rap(self):
        if any(kind == "rap" for kind, _ in self.pending):
            return
        while self.rap_queue:
            user_id = next(iter(self.rap_queue))
            force = self.rap_queue.pop(user_id)
            if user_id in self.users:
                self.submit("rap", user_id, lambda: self.fetch_rap(user_id, force))
                return

    def fetch_rap(self, user_id, force):
        cached = None
        now = time.time()
        if self.store is not None:
            try:
                cached = self.store.rap(user_id)
            except sqlite3.Error:
                LOG.exception("No se pudo leer el RAP guardado de %s", user_id)
        if cached is not None and not force and now - cached[1] < (3600 if cached[0] is not None else 600):
            return cached[0]
        try:
            value = Roblox().player_rap(user_id)
        except (OSError, ValueError):
            LOG.warning("No se pudo consultar el RAP de %s", user_id)
            return cached[0] if cached is not None else None
        if self.store is not None:
            try:
                self.store.save_rap(user_id, value, now)
            except sqlite3.Error:
                LOG.exception("No se pudo guardar el RAP de %s", user_id)
        return value

    def choose(self, user_id):
        self.people.selection_set(str(user_id))
        self.people.focus(str(user_id))
        self.people.see(str(user_id))
        self.switch_user()

    def add_user(self):
        lookup = parse_user_input(self.user_input.get())
        if lookup is None:
            self.add_status.set("Introduce un ID o nombre de usuario válido.")
            return
        existing = (lookup if isinstance(lookup, int) else
                    next((key for key, row in self.users.items() if row["name"].casefold() == lookup), None))
        if existing in self.users:
            self.add_status.set("")
            self.user_input.delete(0, "end")
            self.choose(existing)
            return
        if ("profile", lookup) in self.pending:
            return
        self.add_status.set("Buscando usuario…")
        client = Roblox()
        resolve = client.profile if isinstance(lookup, int) else client.profile_by_username
        self.submit("profile", lookup, lambda: resolve(lookup))

    def remove_user(self):
        user_id = self.current
        if user_id is None:
            return
        self.users.pop(user_id)
        self.cache.pop(user_id, None)
        self.statuses.pop(user_id, None)
        self.compare_user = None
        self.current = None
        self.save_users()
        self.populate_users()
        if self.users:
            self.choose(next(iter(self.users)))
        else:
            self.title.set("Inventario")
            self.subtitle.set("Añade un usuario por su ID.")
            self.archive_status.set("")
            self.update_comparison_columns()
            self.render()

    def switch_user(self):
        selection = self.people.selection()
        if not selection:
            return
        selected = selection[0]
        user_id = int(self.people.parent(selected) or selected)
        if self.current == user_id:
            return
        self.current = user_id
        self.compare_user = None
        self.update_comparison_columns()
        row = self.users[self.current]
        self.title.set(row.get("displayName") or row["name"])
        self.update_status()
        self.render()
        self.update_archive_status()
        if self.current not in self.statuses:
            self.load(self.current)

    def update_comparison_columns(self):
        columns = ITEM_COLUMNS
        show_date = self.current is not None and self.current not in self.restricted_users and self.compare_user is None
        if show_date:
            columns += ("obtained",)
        if self.current in self.restricted_users or self.compare_user in self.restricted_users:
            columns += ("record",)
        if self.compare_user is not None:
            columns += ("present",)
        self.tree.configure(displaycolumns=columns)
        sorts = SORTS + (DATE_SORTS if show_date else INVENTORY_SORTS if self.compare_user is not None else ())
        self.sort_picker.configure(values=sorts)
        if self.filters["sort"].get() not in sorts:
            self.filters["sort"].set(SORTS[0])
        self.compare_btn.configure(text="Cerrar comparación" if self.compare_user is not None else "Comparar inventarios")

    def toggle_comparison(self):
        if self.compare_user is not None:
            self.compare_user = None
            self.update_comparison_columns()
            self.render()
            return
        options = [user_id for user_id in self.users if user_id != self.current]
        if self.current is None or not options:
            self.add_status.set("Añade dos usuarios para comparar sus inventarios.")
            return

        dialog = tk.Toplevel(self.root)
        dialog.title("Comparar inventarios")
        dialog.configure(bg=BG)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=18)
        body.pack(fill="both", expand=True)
        name = self.users[self.current]["name"]
        ttk.Label(body, text=f"Comparar @{name} con").pack(anchor="w", pady=(0, 7))
        choices = [f"@{self.users[user_id]['name']} · {user_id}" for user_id in options]
        picker = ttk.Combobox(body, state="readonly", values=choices, width=34)
        picker.pack(fill="x", pady=(0, 12))
        picker.current(0)

        def start():
            other = options[picker.current()]
            dialog.destroy()
            self.start_comparison(other)

        ttk.Button(body, text="Comparar", style="Accent.TButton", command=start).pack(side="right")
        ttk.Button(body, text="Cancelar", command=dialog.destroy).pack(side="right", padx=(0, 8))
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        dialog.bind("<Return>", lambda event: start())
        dialog.grab_set()
        picker.focus_set()

    def start_comparison(self, user_id):
        self.compare_user = user_id
        self.update_comparison_columns()
        self.load(self.current)
        self.load(user_id)
        self.render()

    def reload_current(self):
        self.load(self.current, True)
        if self.compare_user is not None:
            self.load(self.compare_user, True)
        self.refresh_rap((self.current, self.compare_user), force=True)

    def comparison_items(self):
        self.comparison_rows = {}
        self.comparison_size = 0
        self.comparison_inventories = ()
        if self.compare_user is None:
            self.compare_text.set("")
            return self.cache.get(self.current, [])

        names = [f"@{self.users[user_id]['name']}" for user_id in (self.current, self.compare_user)]
        for user_id, name in zip((self.current, self.compare_user), names):
            if user_id not in self.cache:
                status = self.statuses.get(user_id, "Cargando inventario…")
                self.compare_text.set(f"{name} · {status}")
                return []

        first = roblox_items(self.cache[self.current])
        second = roblox_items(self.cache[self.compare_user])
        self.comparison_inventories = first, second
        common = set(first) & set(second)
        exclusive = set(first) ^ set(second)
        self.comparison_rows = {key: ("Ambos", "shared") for key in common}
        self.comparison_rows.update({key: (names[0], "exclusive_first") if key in first
                                     else (names[1], "exclusive_second") for key in exclusive})
        self.comparison_size = len(self.comparison_rows)
        partial = " · Incluye datos parciales" if self.restricted_users.intersection((self.current, self.compare_user)) else ""
        self.compare_text.set(f"Roblox · {len(common):,} en común · {len(exclusive):,} distintos "
                              f"({len(first) - len(common):,} solo {names[0]}, "
                              f"{len(second) - len(common):,} solo {names[1]}){partial}")
        return list((second | first).values())

    def submit(self, kind, user_id, action):
        self.pending.add((kind, user_id))

        def work():
            try:
                self.jobs.put((kind, user_id, True, action()))
            except Exception as error:
                LOG.warning("Error en %s para %s: %s", kind, user_id, error)
                self.jobs.put((kind, user_id, False, user_error(error)))

        threading.Thread(target=work, daemon=True).start()

    def load(self, user_id, force=False):
        if user_id not in self.users or ("inventory", user_id) in self.pending:
            return
        if not force and user_id in self.cache:
            return
        self.statuses[user_id] = "Cargando desde Roblox…" if force else "Abriendo inventario…"
        self.update_status()

        def progress(message):
            self.jobs.put(("progress", user_id, True, message))

        previous = list(self.cache.get(user_id, []))
        was_restricted = user_id in self.restricted_users or user_id == self.partial_id
        self.submit("inventory", user_id,
                    lambda: self.fetch_inventory(user_id, force, previous, was_restricted, progress))

    def fetch_inventory(self, user_id, force, previous, restricted, progress):
        client = Roblox()
        saved = None
        if self.store is not None:
            try:
                saved = self.store.inventory(user_id)
                known = self.store.inventory_restricted(user_id)
                if known is not None:
                    restricted = known
            except (sqlite3.Error, ValueError, TypeError):
                LOG.exception("No se pudo leer el inventario guardado de %s", user_id)
        seed = self.partial_items() if user_id == self.partial_id else []
        if saved is not None and not force:
            updated, items = saved
            if restricted and seed:
                merged = self.merge_inventory(items, seed, client, progress)
                if merged != items:
                    items, _ = self.save_inventory(user_id, updated, merged, restricted)
            enriched = client.refresh_missing_prices(items)
            if enriched != items:
                items = enriched
                try:
                    self.store.save_rechecked_prices(user_id, updated, items)
                except sqlite3.Error:
                    LOG.exception("No se pudieron guardar los datos de precios de %s", user_id)
            LOG.info("Inventario de %s abierto desde caché (%s objetos)", user_id, len(items))
            return updated, items, "guardado", restricted

        progress("Comprobando si el inventario es público…")
        try:
            public = client.can_view_inventory(user_id)
        except (OSError, ValueError) as error:
            LOG.warning("No se pudo comprobar la visibilidad de %s: %s", user_id, error)
            public = not restricted
        if public:
            try:
                items = client.inventory(user_id, progress)
            except InventoryRestricted:
                pass
            else:
                updated = time.time()
                items, stored = self.save_inventory(user_id, updated, items, False)
                return updated, items, "actualizado" if stored else "sin guardar", False

        baseline = previous or (saved[1] if saved else [])
        if self.store is not None:
            try:
                seed.extend(self.store.equipped_history(user_id))
            except (sqlite3.Error, ValueError, TypeError):
                LOG.exception("No se pudo leer el historial de avatar de %s", user_id)
        progress("Inventario restringido · leyendo el avatar equipado…")
        try:
            outfit = client.equipped_items(user_id)
        except (OSError, ValueError, KeyError) as error:
            LOG.warning("No se pudo consultar el avatar equipado de %s: %s", user_id, error)
            outfit = None
        items = self.merge_inventory(baseline, seed + (outfit or []), client, progress, reprice=outfit)
        updated = time.time()
        items, stored = self.save_inventory(user_id, updated, items, True, outfit=outfit)
        source = "avatar no disponible" if outfit is None else "avatar guardado" if stored else "avatar sin guardar"
        return updated, items, source, True

    def merge_inventory(self, baseline, records, client, progress, reprice=None):
        items = {(item.item_type, item.id): item for item in baseline}
        missing = {}
        for item in records:
            key = item.item_type, item.id
            if key not in items:
                missing.setdefault(key, item)
            elif item.inventory_record and not items[key].inventory_record:
                items[key] = replace(items[key], inventory_record=item.inventory_record)
        targets = missing | {(item.item_type, item.id): items[(item.item_type, item.id)]
                             for item in reprice or [] if (item.item_type, item.id) in items}
        if targets:
            items.update(((item.item_type, item.id), item)
                         for item in client.price_inventory(list(targets.values()), progress))
        return list(items.values())

    def save_inventory(self, user_id, updated, items, restricted, outfit=None):
        if self.store is None:
            return items, False
        try:
            return self.store.save_inventory(user_id, updated, items, restricted=restricted, outfit=outfit), True
        except (sqlite3.Error, ValueError):
            LOG.exception("No se pudo guardar el inventario de %s", user_id)
            return items, False

    def partial_items(self):
        items = [Item(row["id"], row["name"], row.get("type") or "Bundle", "Bundle",
                      inventory_record="Paquete público")
                 for row in self.partial["publicBundles"]]
        assets = {row["id"]: Item(row["id"], row["name"], row.get("type") or "Asset",
                                 inventory_record="Avatar equipado")
                  for row in self.partial["equippedAssets"]}
        for row in self.partial.get("archivedHats", []):
            year = row["capture"][:4]
            assets.setdefault(row["id"], Item(row["id"], row["name"], "Hat",
                              archive_price=row.get("archivePrice"), archive_capture=row["capture"],
                              inventory_record=f"Wayback · {year}"))
        for row in self.partial.get("archivedCollectionHats", []):
            stamp = row["capture"]
            date = f"{stamp[6:8]}/{stamp[4:6]}/{stamp[2:4]}"
            assets.setdefault(row["id"], Item(row["id"], row["name"], "Hat",
                              inventory_record=f"Colección · {date}"))
        for row in self.partial.get("historicalLimitedHats", []):
            year, month, day = row["lastSeen"].split("-")
            assets.setdefault(row["id"], Item(row["id"], row["name"], "Hat", limited=True,
                              inventory_record=f"Rolimon’s · {day}/{month}/{year[2:]}"))
        return items + list(assets.values())

    def queue_archive_prices(self, items):
        now = time.time()
        for item in items:
            if item.state != OFF_SALE or item.display_price is not None:
                continue
            key = item.item_type, item.id
            if key not in self.archive_pending and self.archive_checked.get(key, 0) <= now:
                self.archive_pending.add(key)
                self.archive_tasks.put(item)
        if self.archive_pending and not self.archive_workers:
            for _ in range(6):
                worker = threading.Thread(target=self.archive_worker, daemon=True)
                self.archive_workers.append(worker)
                worker.start()

    def archive_worker(self):
        while not self.closing.is_set():
            item = self.archive_tasks.get()
            if item is None or self.closing.is_set():
                return
            key = item.item_type, item.id
            price, stamp, retry_after = self.lookup_archive_price(item, key)
            self.jobs.put(("archive", key, True, (price, stamp, retry_after)))

    def lookup_archive_price(self, item, key):
        now = time.time()
        if self.store is not None:
            try:
                cached = self.store.archive_lookup(key)
                if cached and (cached[0] is not None or cached[2] > now):
                    return cached
            except sqlite3.Error:
                LOG.exception("No se pudo leer el precio archivado de %s", key)
        try:
            result = archived_price(item)
            price, stamp = result if result else (None, "")
            retry_after = now + 7 * 86400
        except Exception as error:
            LOG.warning("No se pudo consultar el precio archivado de %s: %s", key, error)
            price, stamp, retry_after = None, "", now + 900
        if self.store is not None:
            try:
                self.store.save_archive_lookup(key, price, stamp, retry_after)
            except sqlite3.Error:
                LOG.exception("No se pudo guardar el resultado histórico de %s", key)
        return price, stamp, retry_after

    def update_archive_status(self):
        items = self.cache.get(self.current, [])
        remaining = sum((item.item_type, item.id) in self.archive_pending for item in items)
        found = sum(item.archive_price is not None for item in items)
        if remaining:
            self.archive_status.set(f"Precios históricos: {remaining:,} pendientes · {found:,} encontrados")
        elif found:
            self.archive_status.set(f"Precios históricos: {found:,} encontrados en Internet Archive")
        elif any(item.state == OFF_SALE and item.display_price is None for item in items):
            self.archive_status.set("Quedan objetos sin precio histórico disponible.")
        else:
            self.archive_status.set("")

    def reload_all(self):
        # Queue additional users to avoid issuing several large API scans at once.
        self.reload_queue = iter(self.users.copy())
        self.reload_next()
        self.refresh_rap(self.users, force=True)

    def reload_next(self):
        for user_id in getattr(self, "reload_queue", ()):
            if user_id in self.users and ("inventory", user_id) not in self.pending:
                self.load(user_id, True)
                return

    def update_status(self):
        if self.current is not None:
            row = self.users[self.current]
            status = self.statuses.get(self.current, "")
            if self.current in self.restricted_users:
                status = f"Inventario restringido · {status}"
            self.subtitle.set(f"@{row['name']}  ·  ID {row['id']}  ·  {status}")

    def poll(self):
        archived = {}
        archive_progress = False
        while not self.jobs.empty():
            kind, user_id, success, value = self.jobs.get_nowait()
            if kind == "image":
                self.show_image(user_id, value)
                continue
            if kind == "thumbnails":
                self.pending.discard((kind, user_id))
                self.schedule_images()
                continue
            if kind == "archive":
                price, stamp, retry_after = value
                self.archive_pending.discard(user_id)
                self.archive_checked[user_id] = retry_after
                if price is not None:
                    archived[user_id] = {"archive_price": price, "archive_capture": stamp}
                archive_progress = True
                continue
            if kind != "progress":
                self.pending.discard((kind, user_id))
            if kind == "rap":
                if user_id in self.users:
                    self.rap_values[user_id] = value if success else None
                    self.people.item(f"rap:{user_id}", text=self.rap_label(user_id))
                self.load_next_rap()
                continue
            if kind == "profile":
                self.add_status.set("" if success else value)
                if success:
                    profile_id = value["id"]
                    self.users[profile_id] = value
                    if parse_user_input(self.user_input.get()) == user_id:
                        self.user_input.delete(0, "end")
                    self.save_users()
                    self.populate_users()
                    self.choose(profile_id)
                continue
            if user_id in self.users:
                if kind == "progress":
                    self.statuses[user_id] = value
                elif success:
                    updated, items, source, restricted = value
                    self.cache[user_id] = items
                    if restricted:
                        self.restricted_users.add(user_id)
                    else:
                        self.restricted_users.discard(user_id)
                    self.queue_archive_prices(items)
                    archive_progress = True
                    date = time.strftime("%d/%m/%Y %H:%M", time.localtime(updated))
                    self.statuses[user_id] = f"{len(items):,} objetos · {source} {date}"
                else:
                    self.statuses[user_id] = value + (" · Mostrando los datos anteriores." if user_id in self.cache else "")
                if user_id == self.current:
                    self.update_status()
                if user_id in (self.current, self.compare_user) and kind == "inventory":
                    self.update_comparison_columns()
                    self.render()
            if kind == "inventory" and not any(key == "inventory" for key, _ in self.pending):
                self.reload_next()
        if archived:
            for user_id, items in self.cache.items():
                changed = False
                for index, item in enumerate(items):
                    fields = archived.get((item.item_type, item.id))
                    if fields and item.state == OFF_SALE:
                        items[index] = replace(item, **fields)
                        changed = True
                if changed and user_id in (self.current, self.compare_user):
                    self.render(reset_scroll=False)
        if archive_progress:
            self.update_archive_status()
        self.poll_timer = self.root.after(100, self.poll)

    def on_scroll(self, scrollbar, first, last):
        scrollbar.set(first, last)
        self.schedule_images()

    def schedule_images(self):
        if self.image_timer is None:
            self.image_timer = self.root.after(25, self.load_images)

    def retry_images(self):
        self.image_retry_timer = None
        self.schedule_images()

    def load_images(self):
        self.image_timer = None
        if ("thumbnails", 0) in self.pending:
            return
        keys = [("Avatar", int(row)) for row in self.people.get_children() if self.people.bbox(row)]
        first, last = self.tree.yview()
        count = len(self.rows)
        start = max(0, math.floor(first * count) - 2)
        end = math.ceil(last * count) + 2
        visible_items = (self.rows[row] for row in list(self.rows)[start:end])
        keys.extend((item.item_type, item.id) for item in visible_items)
        keys.extend(("Avatar", user_id) for user_id in self.users)
        user_ids = dict.fromkeys((self.current, self.compare_user, *self.cache))
        for user_id in user_ids:
            keys.extend((item.item_type, item.id) for item in self.cache.get(user_id, []))
        now = time.monotonic()
        unloaded = [key for key in dict.fromkeys(keys) if key not in self.images]
        missing = [key for key in unloaded if self.image_attempts.get(key, 0) <= now][:72]
        if not missing:
            if unloaded and self.image_retry_timer is None:
                delay = min(self.image_attempts[key] for key in unloaded) - now
                self.image_retry_timer = self.root.after(max(25, math.ceil(delay * 1000)), self.retry_images)
            return
        for key in missing:
            self.image_attempts[key] = now + 120

        def fetch():
            cached = {}
            if self.store is not None:
                try:
                    cached = self.store.thumbnails(missing)
                except sqlite3.Error:
                    LOG.exception("No se pudieron leer las miniaturas guardadas")
            for key, png in cached.items():
                self.jobs.put(("image", key, True, png))
            remaining = [key for key in missing if key not in cached]
            LOG.info("Miniaturas solicitadas: %s desde caché, %s pendientes de Roblox",
                     len(missing) - len(remaining), len(remaining))
            downloaded = {}

            def save_downloads():
                if self.store is not None and downloaded:
                    try:
                        self.store.save_thumbnails(downloaded)
                    except sqlite3.Error:
                        LOG.exception("No se pudieron guardar las miniaturas descargadas")
                    downloaded.clear()

            def publish(key, png):
                if self.store is not None:
                    downloaded[key] = png
                    if len(downloaded) >= 16:
                        save_downloads()
                self.jobs.put(("image", key, True, png))

            if remaining:
                try:
                    Roblox().thumbnails(remaining, publish, stop=self.closing)
                finally:
                    save_downloads()

        self.submit("thumbnails", 0, fetch)

    def show_image(self, key, png):
        try:
            photo = tk.PhotoImage(master=self.root, data=png, format="png")
        except tk.TclError:
            return
        if key[0] == "Avatar":
            photo = photo.subsample(2)
        elif key[0] == "Bundle":
            photo = photo.subsample(5)
        self.images[key] = photo
        self.image_attempts.pop(key, None)
        if key[0] == "Avatar":
            row = str(key[1])
            if self.people.exists(row):
                self.people.item(row, image=photo)
        else:
            for row in self.image_rows.get(key, ()):
                self.tree.item(row, image=photo)

    def toggle_price(self):
        self.filters["sort"].set(SORTS[3] if self.filters["sort"].get() == SORTS[2] else SORTS[2])

    def toggle_name(self):
        self.filters["sort"].set(SORTS[1] if self.filters["sort"].get() == SORTS[0] else SORTS[0])

    def toggle_inventory_sort(self):
        order = self.filters["sort"]
        order.set(INVENTORY_SORTS[1] if order.get() == INVENTORY_SORTS[0] else INVENTORY_SORTS[0])

    def toggle_date_sort(self):
        order = self.filters["sort"]
        order.set(DATE_SORTS[0] if order.get() == DATE_SORTS[1] else DATE_SORTS[1])

    def render(self, *_, reset_scroll=True):
        if self.changing_filters:
            return
        values = {key: value.get() for key, value in self.filters.items()}
        order = values["sort"]
        arrow = " ↑" if order == INVENTORY_SORTS[0] else " ↓" if order == INVENTORY_SORTS[1] else ""
        self.tree.heading("present", text=f"En inventario{arrow}")
        date_arrow = " ↑" if order == DATE_SORTS[0] else " ↓" if order == DATE_SORTS[1] else ""
        self.tree.heading("obtained", text=f"Obtención{date_arrow}")
        items = self.comparison_items()
        try:
            minimum, maximum = [int(values[key]) if values[key].strip() else None for key in ("min", "max")]
            if any(value is not None and value < 0 for value in (minimum, maximum)):
                raise ValueError
            if minimum is not None and maximum is not None and minimum > maximum:
                raise ValueError
        except ValueError:
            self.visible = []
            self.render_rows(reset_scroll)
            self.count.set("Usa precios enteros positivos o cero, con mínimo ≤ máximo.")
            self.total_value.set("")
            return
        self.visible = select_items(items, values["search"], values["category"], values["state"],
                                    values["rarity"], minimum, maximum, order)
        if self.compare_user is not None:
            if order in INVENTORY_SORTS:
                self.visible.sort(key=lambda item: self.comparison_rows[item.item_type, item.id][0].casefold(),
                                  reverse=order == INVENTORY_SORTS[1])
            self.visible.sort(key=lambda item: self.comparison_rows[item.item_type, item.id][1] != "shared")
        self.render_rows(reset_scroll)

    def render_rows(self, reset_scroll):
        scroll = self.tree.yview()[0]
        rows = {}
        presentation = {}
        image_rows = {}
        occurrences = {}
        for index, item in enumerate(self.visible):
            key = item.item_type, item.id
            row = f"{item.item_type}:{item.id}"
            occurrence = occurrences.get(key, 0)
            occurrences[key] = occurrence + 1
            if occurrence:
                row += f":{occurrence}"
            presence, color = self.comparison_rows.get(key, ("", "alternate" if index % 2 else ""))
            presentation[row] = (presence, color)
            rows[row] = item
            image_rows.setdefault(key, []).append(row)
            if self.rows.get(row) == item and self.row_presentation.get(row) == presentation[row]:
                continue
            price = "—" if item.display_price is None else f"{item.display_price:,}"
            if item.last_price is not None and item.price is None:
                price += " *"
            elif item.original_price is not None and item.price is None:
                price += " ‡"
            elif item.archive_price is not None and item.price is None:
                price += " †"
            limited = "Sí" if item.limited is True else "No" if item.limited is False else "—"
            obtained = (datetime.fromtimestamp(item.acquired_at, timezone.utc).strftime("%d/%m/%Y")
                        if item.acquired_at is not None else "—")
            options = {"image": self.images.get(key, self.placeholder),
                       "values": (item.name, item.category, limited, item.state, price, item.creator, item.id,
                                  obtained, item.inventory_record, presence),
                       "tags": (color,) if color else ()}
            if row in self.rows:
                self.tree.item(row, **options)
            else:
                self.tree.insert("", "end", iid=row, **options)
        removed = self.rows.keys() - rows.keys()
        if removed:
            self.tree.delete(*removed)
        if tuple(rows) != tuple(self.rows):
            self.tree.set_children("", *rows)
        self.rows = rows
        self.row_presentation = presentation
        self.image_rows = image_rows
        total = self.comparison_size if self.compare_user is not None else len(self.cache.get(self.current, []))
        note = " · * Último observado" if any(item.last_price is not None for item in self.visible) else ""
        if any(item.original_price is not None and item.price is None and item.last_price is None for item in self.visible):
            note += " · ‡ Original de Roblox"
        if any(item.archive_price is not None and item.last_price is None and item.original_price is None for item in self.visible):
            note += " · † Internet Archive"
        self.count.set(f"{len(self.visible):,} de {total:,} objetos{note}")
        self.update_total_value()
        self.tree.yview_moveto(0 if reset_scroll else scroll)
        self.update_history_button()
        self.schedule_images()

    def update_total_value(self):
        def summarize(items):
            prices = [item.display_price for item in items]
            missing = prices.count(None)
            total = sum(price for price in prices if price is not None)
            result = f"{total:,} R$" if missing < len(prices) or not prices else "—"
            return f"{result} ({missing:,} sin precio)" if missing else result

        if self.compare_user is None:
            self.total_value.set(f"Valor filtrado · {summarize(self.visible)}" if self.current in self.cache else "")
            return
        if self.current not in self.cache or self.compare_user not in self.cache:
            self.total_value.set("")
            return
        keys = [(item.item_type, item.id) for item in self.visible]
        groups = [[inventory[key] for key in keys if key in inventory]
                  for inventory in self.comparison_inventories]
        first, second = (self.users[user_id]["name"] for user_id in (self.current, self.compare_user))
        self.total_value.set(f"Valor filtrado · @{first}: {summarize(groups[0])} · @{second}: {summarize(groups[1])}")

    def open_item(self):
        selected = self.tree.selection()
        if selected:
            webbrowser.open(self.rows[selected[0]].url)

    def history_url(self):
        item = self.selected_item()
        if item is None or item.creator.casefold() != "roblox" or item.limited is not False:
            return None
        route = "catalog/bundle" if item.item_type == "Bundle" else "catalog"
        return f"https://rotility.com/{route}/{item.id}"

    def update_history_button(self):
        self.history_btn.configure(state="normal" if self.history_url() else "disabled")

    def selected_item(self):
        selection = self.tree.selection()
        return self.rows.get(selection[0]) if selection else None


    def open_history(self):
        url = self.history_url()
        if url:
            webbrowser.open(url)


if __name__ == "__main__":
    root = tk.Tk()
    InventoryApp(root)
    root.mainloop()
