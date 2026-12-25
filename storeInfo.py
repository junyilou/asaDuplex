import json
import re
import unicodedata
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Required, TypedDict
from zoneinfo import ZoneInfo

from modules.regions import Regions
lazy from graphql import APOLLO_HEADERS, ENDPOINT, cleanup, generate_params
lazy from modules.util import SessionType, browser_agent, request

DEFAULTFILE = Path(__file__).with_suffix(".json")
MISSING = sentinel("MISSING")
type StoreMapping = Callable[[Store], Any]

class StoreDict(TypedDict, total = False):
	city: Required[str]
	dieter: dict[str, str]
	events: list[dict[str, str]]
	flag: Required[str]
	keyword: list[str]
	kiosk: int
	name: Required[str]
	name_alt: list[str]
	name_eng: str
	nso: str
	slug: str
	state: Required[str]
	status: str
	timezone: str

class FileDict(TypedDict):
	_: str
	stores: dict[str, StoreDict]

class SortKey(Enum):
	default = ""
	id = "id"
	index = "index"
	latest = "latest"

class MatchMode(Enum):
	exact = "exact"
	contains = "contains"
	loose = "loose"
	regex = "regex"

STORES: dict[str, Store] = {}

def fold(text: str) -> str:
	return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if c.isalnum())

def match_span(needle: str, haystack: str) -> int | None:
	if not needle:
		return None
	i = first = -1
	for char in needle:
		i = haystack.find(char, i + 1)
		if i < 0:
			return None
		if first < 0:
			first = i
	return i - first + 1

def subseq_min(needle: str) -> int:
	return 3 if needle.isascii() else 2

class Store:
	REQUIRED_KEYS = "city", "flag", "name", "state"

	def __init__(self, rid: str, dct: StoreDict) -> None:
		for k in self.REQUIRED_KEYS:
			assert k in dct, f"Key {k!r} is required"

		self.rid = rid
		self.sid = self.rid.removeprefix("R")
		assert len(self.sid) == 3, "Invalid Store ID"

		self.city = dct["city"]
		if "dieter" in dct:
			self.md5 = dct["dieter"]["md5"]
			self.modify = dct["dieter"]["modify"]
		else:
			self.md5 = self.modify = None
		events = dct.get("events", [])
		self.events = [(dt, typ) for event in events for dt, typ in event.items()]
		self.flag = dct["flag"]
		self.keyword = dct.get("keyword", [])
		self.kiosk = dct.get("kiosk")
		self.name = dct["name"]
		self.name_alt = dct.get("name_alt", [])
		self.name_eng = dct.get("name_eng", self.name)
		self.nso = dct.get("nso")
		self.slug = dct.get("slug")
		self.state = dct["state"]
		self.status = (dct.get("status", "")).capitalize()
		self.timezone = ZoneInfo(dct["timezone"]) if "timezone" in dct else None
		self.raw: dict[str, Any] = dict(dct)

		self.is_closed = self.status == "Closed"
		self.is_future = self.status == "Future"
		self.is_internal = self.status == "Internal"
		self.is_open = not any((self.is_closed, self.is_future, self.is_internal))
		if self.nso and self.timezone:
			index = datetime.strptime(self.nso, "%Y-%m-%d %H:%M").replace(tzinfo = self.timezone)
			self.index = index, self.is_internal, self.sid
		else:
			self.index = datetime.max.replace(tzinfo = UTC), self.is_internal, self.sid
		self.region = Regions[self.flag]
		url = "https://www.apple.com{}/retail/{}"
		self.url = url.format(self.region.url_retail, self.slug) if self.slug else None
		self.sort_key = (self.flag, self.state, self.city, self.sid)

		statuses = {"Closed": "关闭", "Future": "招聘", "Internal": "内部", "": ""}
		raws = [self.name, self.name_eng, self.state, self.city, self.flag,
			*self.name_alt, *self.keyword, self.slug or "", self.status, statuses[self.status],
			self.region.name, self.region.name_eng, self.region.abbr, *self.region.name_alt]
		self.keys = [value for value in raws if value]
		self.keys.extend(value.replace(" ", "") for value in raws if value and " " in value)
		self.keys_lower = frozenset(key.casefold() for key in self.keys)
		self.search_keys = frozenset(folded for key in self.keys if (folded := fold(key)))
		self.search_chars = frozenset("".join(self.search_keys))

	def matches(self, needle: str, mode: MatchMode, subseq: bool = True) -> bool:
		needle_case = needle.casefold()
		for key in self.keys_lower:
			if key == needle_case or (mode is not MatchMode.exact and needle_case and needle_case in key):
				return True
		if not subseq or mode is not MatchMode.loose:
			return False
		if (needle_fold := fold(needle)) and len(needle_fold) >= subseq_min(needle_fold):
			return any(match_span(needle_fold, key) is not None for key in self.search_keys)
		return False

	@property
	def dieter(self) -> str:
		args = "crop=1" # https://developer.goacoustic.com/acoustic-content/docs/how-to-optimize-and-transform-your-images-automatically-with-akamai-1
		return f"https://rtlimages.apple.com/cmc/dieter/store/16_9/{self.rid}.png?{args}"

	def label(self, *, flag: bool = False, rid: bool = False, bold: bool = False) -> str:
		text = f"Apple {self.name}"
		if bold:
			text = f"*{text}*"
		if flag:
			text = f"{self.flag} {text}"
		return f"{text} ({self.rid})" if rid else text

	def __repr__(self) -> str:
		status = f" ({self.status})" if self.status else ""
		return f"<Store {self.label(flag = True, rid = True)}{status}>"

	def __str__(self) -> str:
		return self.label()

	def __lt__(self, other) -> bool:
		if not type(other) is type(self):
			return NotImplemented
		return self.sort_key < other.sort_key

	def __eq__(self, other) -> bool:
		if not type(other) is type(self):
			return NotImplemented
		return self.sort_key == other.sort_key

	def __hash__(self) -> int:
		return hash(self.sort_key)

	def dumps(self) -> dict[str, Any]:
		kept_attrs = "city", "flag", "keyword", "kiosk", "name", "name_alt", "nso", "slug", "state"
		d = {k: v for k in kept_attrs if (v := getattr(self, k)) or k in self.REQUIRED_KEYS}
		if self.md5 and self.modify:
			d["dieter"] = {"md5": self.md5, "modify": self.modify}
		if self.events:
			d["events"], last_key = [{}], None
			for date, type in self.events:
				if date == last_key:
					d["events"].append({})
				d["events"][-1][date] = type
				last_key = date
		if self.name_eng != self.name:
			d["name_eng"] = self.name_eng
		if self.status:
			d["status"] = self.status.lower()
		if self.timezone:
			d["timezone"] = self.timezone.key
		return d

	async def detail(self, session: SessionType | None = None) -> dict[str, Any]:
		assert self.slug, "slug must be provided"

		params = generate_params("StoreDetails", {"localeId": self.region.locale, "slug": self.slug})
		r = await request(ENDPOINT + params, session, mode = "json",
			headers = APOLLO_HEADERS | browser_agent | {"referer": self.url})
		return cleanup(r["data"]["localeFields"]["storeBySlug"])

def StoreSearch(keyword: str, mode: MatchMode = MatchMode.exact) -> dict[str, Store]:
	if keyword == "ALL":
		return {store.sid: store for store in STORES.values()}
	if not keyword:
		return {}
	hits: dict[str, Store] = {}
	try:
		if keyword == "XXX":
			hits["XXX"] = STORES["XXX"]
		elif mode is MatchMode.regex:
			pattern = re.compile(str(keyword))
			hits.update((store.sid, store) for store in STORES.values()
				if re.search(pattern, store.rid))
		else:
			fragment = sidify(keyword, fill = False)
			assert fragment.isdigit()
			if mode is MatchMode.exact:
				sid = sidify(keyword)
				if sid in STORES:
					hits[sid] = STORES[sid]
			else:
				hits.update((store.sid, store) for store in STORES.values()
					if fragment in store.sid)
	except AssertionError:
		pass
	if mode is MatchMode.regex:
		pattern = re.compile(keyword, re.IGNORECASE)
		hits.update((store.sid, store) for store in STORES.values()
			if any(re.search(pattern, key) for key in store.keys))
	else:
		needle = fold(keyword)
		required = frozenset(needle) if mode is MatchMode.loose else frozenset()
		for store in STORES.values():
			subseq = not required or required <= store.search_chars
			if store.matches(keyword, mode, subseq = subseq):
				hits[store.sid] = store
	return hits

def getStore(sid: int | str) -> Store | None:
	try:
		return STORES[sidify(sid)]
	except KeyError:
		try:
			return storeReturn(sid)[0]
		except IndexError:
			pass

def nameReplace(rstores: list[Store], bold: bool = False, number: bool = True,
	levels: Sequence[str] = ("flag", "state", "city"),
	final: Callable[[Store], str] = str,
	userLang: bool | None | Sequence[bool | None] = [None]) -> list[str]:
	stores, results = set(rstores), []
	boldmark = "*" if bold else ""
	userLang = [userLang] if not isinstance(userLang, Sequence) else userLang

	for store in stores:
		for level in levels:
			ast = {s for s in STORES.values() if getattr(s, level) == getattr(store, level) and s.is_open}
			if ast and ast.issubset(stores):
				stores = stores.symmetric_difference(ast)
				if level == "flag":
					attrs = {None: store.flag, True: store.region.name, False: store.region.name_eng}
					attr = " ".join(attrs[i] for i in userLang)
				else:
					attr = getattr(store, level)
				num = f" ({len(ast)})" if number else ""
				results.append((f"{boldmark}{attr}{boldmark}{num}", level))
	results = [s[0] for s in sorted(results, key = lambda k: (levels.index(k[1]), k[0]))]
	results.extend(final(s) for s in sorted(stores))
	return results

def reloadJSON(filename: str | Path = DEFAULTFILE) -> str:
	with open(filename, encoding = "utf-8") as r:
		infoJSON: FileDict = json.load(r)
	stores = {(inst := Store(rid = k, dct = v)).sid: inst
		for k, v in infoJSON["stores"].items()}
	STORES.clear()
	STORES.update(stores)
	return infoJSON["_"]

def sidify(sid: int | str, *, R: bool = False, fill: bool = True) -> str:
	return f"{"R" if R and fill else ""}{str(sid).upper().removeprefix("R"):{"0>3" if fill else ""}}"

def storeReturn(args: Any = MISSING, *,
	opening: Any = False,
	remove_closed: Any = False,
	remove_future: Any = False,
	remove_internal: Any = True,
	match: MatchMode = MatchMode.exact,
	split: Any = False,
	sort: SortKey = SortKey.default,
	filter: StoreMapping | None = None) -> list[Store]:
	if args is MISSING:
		args = "ALL"
	if not isinstance(args, list | tuple):
		args = re.split(r"\s*[,，]\s*", str(args)) if split else [args]
	args = [str(a) for a in args]
	hits: dict[str, Store] = {}
	for arg in args:
		hits.update(StoreSearch(arg, match))
	filters: list[StoreMapping | None] = [
		lambda i: not opening or i.is_open,
		lambda i: not remove_closed or not i.is_closed,
		lambda i: not remove_future or not i.is_future,
		lambda i: not remove_internal or not i.is_internal, filter]
	answer = [store for store in hits.values() if all(f(store) for f in filters if f)]
	match sort:
		case SortKey.default:
			key: StoreMapping = lambda i: i
		case SortKey.id:
			key = lambda i: i.sid
		case SortKey.index:
			key = lambda i: i.index
		case SortKey.latest:
			def get_latest(i: Store) -> str:
				accepted = ("nso", "rebuild", "move")
				evnt = [d for d, e in i.events if e in accepted]
				return max(i.nso or "_", max(evnt) if evnt else "0")
			key = lambda i: (get_latest(i), i)
	return sorted(answer, key = key)

reloadJSON()
