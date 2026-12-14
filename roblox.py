"""Read-only client for public Roblox profiles, inventory and Marketplace data."""
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

INVENTORY = "https://inventory.roblox.com"
CATALOG = "https://catalog.roblox.com"
THUMBNAILS = "https://thumbnails.roblox.com"
THUMBNAIL_ENDPOINTS = {
    "Avatar": ("users/avatar-headshot", "userIds", "48x48"),
    "Asset": ("assets", "assetIds", "30x30"),
    "Bundle": ("bundles/thumbnails", "bundleIds", "150x150"),
}
ON_SALE, OFF_SALE, UNKNOWN = "A la venta", "No disponible", "Sin datos"


class InventoryRestricted(PermissionError):
    pass


def inventory_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        return date.timestamp() if date.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None

GROUPS = {
    "Pelo": "HairAccessory",
    "Cara": "Face FaceAccessory",
    "Sombreros": "Hat",
    "Cabezas": "Head DynamicHead",
    "Maquillaje": "EyesMakeup LipsMakeup FaceMakeup EyelashesMakeup EyebrowsMakeup",
    "Cuello": "NeckAccessory",
    "Hombros": "ShoulderAccessory",
    "Frente": "FrontAccessory",
    "Espalda": "BackAccessory",
    "Cintura": "WaistAccessory",
    "Ropa clásica": "TShirt Shirt Pants",
    "Ropa 3D": "TShirtAccessory ShirtAccessory SweaterAccessory JacketAccessory PantsAccessory ShortsAccessory SkirtsAccessory DressSkirtAccessory",
    "Zapatos": "LeftShoeAccessory RightShoeAccessory Shoes",
    "Cuerpo": "BodyParts Torso LeftArm RightArm LeftLeg RightLeg",
    "Animaciones": "Animation AvatarAnimations ClimbAnimation FallAnimation IdleAnimation JumpAnimation RunAnimation SwimAnimation WalkAnimation MoodAnimation",
    "Gestos": "EmoteAnimation",
    "Equipamiento": "Gear",
    "Paquetes": "Package Bundle AvatarAnimationsBundle",
    "Fondos": "AvatarBackground",
}
CATEGORIES = {kind: group for group, kinds in GROUPS.items() for kind in kinds.split()}


@dataclass(frozen=True)
class Item:
    id: int
    name: str
    kind: str
    item_type: str = "Asset"
    state: str = UNKNOWN
    price: int | None = None
    limited: bool | None = None
    creator: str = ""
    last_price: int | None = None
    archive_price: int | None = None
    archive_capture: str = ""
    original_price: int | None = None
    original_checked: bool = False
    market_checked_at: float = 0.0
    acquired_at: float | None = None
    inventory_record: str = ""
    official_creator: bool | None = None

    @property
    def display_price(self):
        if self.price is not None:
            return self.price
        if self.last_price is not None:
            return self.last_price
        return self.original_price if self.original_price is not None else self.archive_price

    @property
    def category(self):
        return CATEGORIES.get(self.kind, "Otro")

    @property
    def url(self):
        route = "bundles" if self.item_type == "Bundle" else "catalog"
        return f"https://www.roblox.com/{route}/{self.id}"


class Roblox:
    def __init__(self):
        self.csrf = ""

    def request(self, url, params=None, payload=None, *, attempts=4):
        if params:
            url += "?" + urlencode(params)
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {"Accept": "application/json", "User-Agent": "RobloxInventoryViewer/1.0"}
        for attempt in range(attempts):
            if body is not None:
                headers.update({"Content-Type": "application/json", "X-CSRF-Token": self.csrf})
            try:
                with urlopen(Request(url, data=body, headers=headers), timeout=15) as result:
                    return json.load(result)
            except HTTPError as error:
                token = error.headers.get("x-csrf-token")
                if error.code == 403 and body is not None and token and token != self.csrf and attempt + 1 < attempts:
                    self.csrf = token
                    continue
                if error.code in (429, 502, 503, 504) and attempt + 1 < attempts:
                    retry = error.headers.get("Retry-After", "")
                    time.sleep(min(20, int(retry)) if retry.isdecimal() else 2 ** attempt)
                    continue
                if url.startswith(f"{INVENTORY}/") and "/users/" in url:
                    if error.code in (401, 403):
                        raise InventoryRestricted from error
                    if error.code == 400:
                        try:
                            errors = json.load(error).get("errors", ())
                        except ValueError:
                            errors = ()
                        if any(row.get("code") == 1 for row in errors):
                            raise InventoryRestricted from error
                raise

    def profile(self, user_id):
        return self.request(f"https://users.roblox.com/v1/users/{user_id}")

    def can_view_inventory(self, user_id):
        try:
            data = self.request(f"{INVENTORY}/v1/users/{user_id}/can-view-inventory", attempts=1)
        except InventoryRestricted:
            return False
        if type(data.get("canView")) is not bool:
            raise ValueError("Roblox no indicó si el inventario es público.")
        return data["canView"]

    def equipped_items(self, user_id):
        data = self.request(f"https://avatar.roblox.com/v1/users/{user_id}/avatar")
        return [Item(row["id"], row.get("name") or f"Objeto {row['id']}",
                     row["assetType"]["name"], inventory_record="Avatar equipado")
                for row in data["assets"]]

    def profile_by_username(self, username):
        response = self.request("https://users.roblox.com/v1/usernames/users", payload={
            "usernames": [username], "excludeBannedUsers": False,
        })
        for profile in response["data"]:
            requested = profile.get("requestedUsername") or profile["name"]
            if requested.casefold() == username.casefold():
                return profile
        raise LookupError(f"Roblox no encontró @{username}. Revisa el nombre de usuario.")

    def player_rap(self, user_id):
        try:
            player = self.request(f"https://api.rolimons.com/players/v1/playerinfo/{user_id}")
        except (URLError, TimeoutError, ValueError):
            player = {}
        if player.get("success"):
            if player.get("terminated") or player.get("privacy_enabled"):
                return None
            rap = player.get("rap")
            if player.get("stats_updated") and type(rap) is int and rap >= 0:
                return rap

        # Roblox's public collectible inventory provides one RAP value per instance.
        total = 0
        url = f"{INVENTORY}/v1/users/{user_id}/assets/collectibles"
        for collectible in self.pages(url):
            price = collectible.get("recentAveragePrice")
            if type(price) is not int or price < 0:
                return None
            total += price
        return total

    def catalog_details(self, items, *, attempts=4):
        response = self.request(f"{CATALOG}/v1/catalog/items/details", payload={
            "items": [{"itemType": item.item_type, "id": item.id} for item in items]
        }, attempts=attempts)
        return {(row.get("itemType"), row.get("id")): row for row in response["data"]}

    def refresh_missing_prices(self, items):
        now = time.time()
        targets = [item for item in items if item.price is None and item.original_price is None
                   and now - item.market_checked_at >= 3600]
        targets.sort(key=lambda item: (item.last_price is None, item.id))
        updates = {}
        for start in range(0, len(targets), 80):
            batch = targets[start:start + 80]
            try:
                details = self.catalog_details(batch, attempts=2 if not self.csrf else 1)
            except HTTPError as error:
                if error.code == 429:
                    break
                continue
            except (URLError, TimeoutError, ValueError):
                continue
            for item in batch:
                key = item.item_type, item.id
                detail = details.get(key)
                updates[key] = (with_market_data(item, detail) if detail is not None
                                else replace(item, market_checked_at=now))
        return [updates.get((item.item_type, item.id), item) for item in items]

    def thumbnails(self, keys, publish, *, stop=None):
        batches = {}
        for kind, identifier in keys:
            batches.setdefault(kind, []).append(identifier)
        with ThreadPoolExecutor(max_workers=12) as downloads:
            for kind, ids in batches.items():
                endpoint, param, size = THUMBNAIL_ENDPOINTS[kind]
                for start in range(0, len(ids), 40):
                    if stop is not None and stop.is_set():
                        return
                    batch = ids[start:start + 40]
                    try:
                        result = self.request(f"{THUMBNAILS}/v1/{endpoint}", {
                            param: ",".join(map(str, batch)),
                            "size": size, "format": "Png", "isCircular": "false",
                        }, attempts=2)
                    except (URLError, TimeoutError, ValueError):
                        continue
                    requested = set(batch)
                    futures = {
                        downloads.submit(self.download_thumbnail, image.get("imageUrl")): (kind, image["targetId"])
                        for image in result.get("data", [])
                        if image.get("state") == "Completed" and image.get("targetId") in requested
                    }
                    for future in as_completed(futures):
                        if stop is not None and stop.is_set():
                            downloads.shutdown(cancel_futures=True)
                            return
                        png = future.result()
                        if png is not None:
                            publish(futures[future], png)

    @staticmethod
    def download_thumbnail(url):
        parts = urlsplit(url or "")
        if parts.scheme != "https" or not (parts.hostname or "").endswith(".rbxcdn.com"):
            return None
        try:
            with urlopen(url, timeout=5) as response:
                png = response.read(512_001)
            if len(png) <= 512_000 and png.startswith(b"\x89PNG\r\n\x1a\n"):
                return png
        except (URLError, TimeoutError, ValueError):
            pass
        return None

    def pages(self, url, **params):
        cursor = ""
        seen = set()
        while True:
            result = self.request(url, dict(params, limit=100, cursor=cursor))
            yield from result["data"]
            cursor = result.get("nextPageCursor")
            if not cursor:
                return
            if cursor in seen:
                raise ValueError("Roblox devolvió un cursor de inventario repetido.")
            seen.add(cursor)

    def asset_rows(self, user_id, types):
        try:
            return list(self.pages(f"{INVENTORY}/v2/users/{user_id}/inventory", assetTypes=",".join(types)))
        except HTTPError as error:
            if error.code != 400:
                raise
            if len(types) == 1:
                return []
            middle = len(types) // 2
            return self.asset_rows(user_id, types[:middle]) + self.asset_rows(user_id, types[middle:])

    def inventory(self, user_id, progress):
        response = self.request(f"{INVENTORY}/v1/users/{user_id}/categories")
        types = {entry["categoryType"] for group in response["categories"] for entry in group["items"]
                 if entry["type"] == "AssetType"}
        types.difference_update({"Badge", "GamePass", "AvatarAnimations"})
        types.update({"Face", "Head", "Package", "ClimbAnimation", "FallAnimation", "IdleAnimation",
                      "JumpAnimation", "RunAnimation", "SwimAnimation", "WalkAnimation"})
        types = sorted(types)
        found = {}
        for start in range(0, len(types), 12):
            progress(f"Leyendo inventario · {start}/{len(types)} tipos consultados")
            for row in self.asset_rows(user_id, types[start:start + 12]):
                acquired = inventory_timestamp(row.get("created"))
                item = Item(row["assetId"], row.get("name") or f"Objeto {row['assetId']}", row["assetType"],
                            acquired_at=acquired)
                key = item.item_type, item.id
                previous = found.get(key)
                if previous is None or acquired is not None and (
                        previous.acquired_at is None or acquired < previous.acquired_at):
                    found[key] = item
        progress("Leyendo paquetes de avatar…")
        for row in self.pages(f"{CATALOG}/v1/users/{user_id}/bundles"):
            item = Item(row["id"], row.get("name") or f"Paquete {row['id']}", row.get("bundleType", "Bundle"), "Bundle")
            found[item.item_type, item.id] = item

        return self.price_inventory(list(found.values()), progress)

    def price_inventory(self, items, progress):
        # Catalog failures leave the original rows visible with an unknown sale status.
        found = {(item.item_type, item.id): item for item in items}
        for start in range(0, len(items), 80):
            progress(f"Consultando precios · {start:,}/{len(items):,} objetos")
            chunk = items[start:start + 80]
            try:
                details = self.catalog_details(chunk)
            except (HTTPError, URLError, TimeoutError, ValueError):
                continue
            for key, detail in details.items():
                if key in found:
                    found[key] = with_market_data(found[key], detail)
        return list(found.values())


def catalog_original(data):
    discount = data.get("discountInformation") or {}
    price = discount.get("originalPrice")
    if price is None:
        price = data.get("price")
    return price if type(price) is int and price > 0 else None


def with_market_data(item, data):
    price = data.get("price")
    resale = data.get("lowestResalePrice")
    lowest = data.get("lowestPrice")
    price_status = str(data.get("priceStatus") or "").replace(" ", "").lower()
    is_off = data.get("isOffSale") is True or price_status in ("offsale", "noresellers")
    if not (type(resale) is int and resale > 0) and data.get("hasResellers"):
        resale = lowest
    prices = []
    if not is_off and type(price) is int and price >= 0:
        prices.append(price)
    elif not is_off and price_status == "free":
        prices.append(0)
    if type(resale) is int and resale > 0:
        prices.append(resale)
    if prices:
        state = ON_SALE
    elif is_off or data.get("isPurchasable") is False:
        state = OFF_SALE
    else:
        state = UNKNOWN
    limited = (data.get("isLimited") is True or data.get("isLimitedUnique") is True
               or any("limited" in flag.lower() or "collectible" in flag.lower()
                      for flag in data.get("itemRestrictions") or [] if isinstance(flag, str)))
    creator_id, creator_type = data.get("creatorTargetId"), data.get("creatorType")
    official = creator_id == 1 and creator_type == "User" if creator_id is not None and creator_type else None
    return replace(item, state=state, price=min(prices) if prices else None,
                   limited=limited, creator=data.get("creatorName") or "",
                   official_creator=official,
                   original_price=catalog_original(data) if is_off or state == OFF_SALE else None,
                   original_checked=True, market_checked_at=time.time())


def user_error(error):
    if type(error) is LookupError:
        return str(error)
    if isinstance(error, PermissionError) or isinstance(error, HTTPError) and error.code == 403:
        return "Inventario privado o acceso restringido por Roblox."
    if isinstance(error, HTTPError) and error.code == 404:
        return "Roblox no encontró el usuario o el inventario."
    if isinstance(error, HTTPError) and error.code == 429:
        return "Roblox limitó las consultas. Vuelve a recargar en unos minutos."
    if isinstance(error, (URLError, TimeoutError)):
        return "No se pudo conectar con Roblox. Comprueba tu conexión y recarga."
    return f"No se pudo cargar: {error}"
