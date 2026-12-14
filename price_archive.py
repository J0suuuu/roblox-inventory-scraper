"""Read prices printed on archived Roblox purchase controls."""
import json
import re
from html.parser import HTMLParser
from urllib.error import URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import urlopen


ARCHIVE = "https://web.archive.org"


class PurchasePrice(HTMLParser):
    def __init__(self, item_id, item_type):
        super().__init__()
        self.item_id = str(item_id)
        self.item_type = item_type
        self.prices = set()

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        price = attrs.get("data-expected-price") or ""
        if self.item_type == "Bundle":
            matches = attrs.get("data-bundle-id") == self.item_id
        else:
            matches = attrs.get("data-item-id") == self.item_id
        if (matches and attrs.get("data-se") in ("item-buyforrobux", "bundle-buyforrobux")
                and attrs.get("data-expected-currency") == "1"
                and re.fullmatch(r"[0-9]{1,10}", price)):
            self.prices.add(int(price))


def matches_item(url, item):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.hostname not in ("roblox.com", "www.roblox.com"):
        return False
    route = "bundles" if item.item_type == "Bundle" else "catalog"
    return (re.match(rf"^/{route}/{item.id}(?:/|$)", parts.path, re.IGNORECASE) is not None
            or item.item_type == "Asset" and parse_qs(parts.query).get("id") == [str(item.id)])


def archived_price(item):
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", item.name).strip("-")
    route = "bundles" if item.item_type == "Bundle" else "catalog"
    patterns = [f"www.roblox.com/{route}/{item.id}/*"]
    # Older captures often expose the purchase control directly in the HTML.
    if slug and item.item_type == "Asset" and item.id < 1_000_000_000:
        patterns.insert(0, f"www.roblox.com/{slug}-item?id={item.id}")
    error = None
    for pattern in patterns:
        query = urlencode([
            ("url", pattern), ("output", "json"), ("fl", "timestamp,original"),
            ("filter", "statuscode:200"), ("filter", "mimetype:text/html"),
            ("collapse", "timestamp:6"), ("limit", "-4"),
        ])
        try:
            with urlopen(f"{ARCHIVE}/cdx/search/cdx?{query}", timeout=5) as response:
                records = json.load(response)
        except (URLError, TimeoutError, ValueError) as failure:
            error = failure
            continue
        captures = [(stamp, url) for stamp, url in records[1:]
                    if re.fullmatch(r"[0-9]{14}", stamp) and matches_item(url, item)]
        for stamp, original in sorted(captures, reverse=True):
            url = f"{ARCHIVE}/web/{stamp}id_/{quote(original, safe=':/?=&%+;,@')}"
            try:
                with urlopen(url, timeout=5) as response:
                    final = urlsplit(response.geturl())
                    if final.hostname != "web.archive.org" or not final.path.startswith(f"/web/{stamp}id_/"):
                        continue
                    page = response.read(1_000_000)
            except (URLError, TimeoutError) as failure:
                if getattr(failure, "code", None) not in (404, 410):
                    error = failure
                continue
            if b"data-expected-price" not in page:
                continue
            parser = PurchasePrice(item.id, item.item_type)
            parser.feed(page.decode("utf-8", errors="replace"))
            if len(parser.prices) == 1:
                return parser.prices.pop(), stamp
    if error is not None:
        raise error
    return None
