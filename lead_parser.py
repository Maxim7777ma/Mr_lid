#!/usr/bin/env python3
"""
Free lead parser for small Ukrainian businesses.

Sources:
- OpenStreetMap via Overpass API for public POIs with contacts/websites.
- data.gov.ua CKAN API for the official EDR FOP archive metadata/download.
"""

from __future__ import annotations

import argparse
import codecs
import csv
from copy import deepcopy
import html
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from functools import lru_cache
from urllib.error import HTTPError, URLError
import zipfile
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Iterable
from xml.etree import ElementTree as ET


DATA_GOV_PACKAGE_ID = "03cc1239-3988-4451-aa0d-aadb77448714"
DEFAULT_OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_ENDPOINTS = [
    DEFAULT_OVERPASS_URL,
    "https://overpass.kumi.systems/api/interpreter",
]
DEFAULT_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "UA-Small-Business-Lead-Parser/1.0 (local research tool)"


INVALID_XML_REF_RE = re.compile(r"&#(?:x([0-9a-fA-F]+)|([0-9]+));")


def is_xml_char(codepoint: int) -> bool:
    return (
        codepoint == 0x9
        or codepoint == 0xA
        or codepoint == 0xD
        or 0x20 <= codepoint <= 0xD7FF
        or 0xE000 <= codepoint <= 0xFFFD
        or 0x10000 <= codepoint <= 0x10FFFF
    )


def clean_xml_chunk(text: str) -> str:
    def replace_ref(match: re.Match[str]) -> str:
        raw = match.group(1) or match.group(2) or "0"
        base = 16 if match.group(1) else 10
        try:
            return match.group(0) if is_xml_char(int(raw, base)) else ""
        except ValueError:
            return ""

    text = INVALID_XML_REF_RE.sub(replace_ref, text)
    return "".join(char for char in text if is_xml_char(ord(char)))


class CleanXmlReader:
    def __init__(self, binary_file):
        prefix = binary_file.read(512)
        match = re.search(br'encoding=["\']([^"\']+)["\']', prefix[:200])
        encoding = match.group(1).decode("ascii", errors="ignore") if match else "utf-8"
        self.binary_file = binary_file
        self.pending = prefix
        self.decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        self.tail = ""

    def read(self, size: int = -1) -> str:
        if size == -1:
            raw = self.pending + self.binary_file.read()
            self.pending = b""
            chunk = self.decoder.decode(raw, final=True)
        else:
            raw = self.pending + self.binary_file.read(max(size, 4096))
            self.pending = b""
            if raw:
                chunk = self.decoder.decode(raw, final=False)
            else:
                chunk = self.decoder.decode(b"", final=True)
        if not chunk:
            data = self.tail
            self.tail = ""
            return clean_xml_chunk(data)
        data = self.tail + chunk
        if size == -1 or len(data) <= 32:
            self.tail = ""
            return clean_xml_chunk(data)
        self.tail = data[-32:]
        return clean_xml_chunk(data[:-32])

TARGET_TAGS = {
    "shop": [
        "beauty",
        "hairdresser",
        "bakery",
        "confectionery",
        "florist",
        "clothes",
        "shoes",
        "jewelry",
        "cosmetics",
        "mobile_phone",
        "computer",
        "car_repair",
        "car_parts",
        "tyres",
        "doityourself",
        "hardware",
        "electronics",
        "gift",
        "kiosk",
        "stationery",
        "optician",
        "bicycle",
        "pet",
        "furniture",
        "variety_store",
        "greengrocer",
        "seafood",
        "butcher",
        "deli",
        "coffee",
        "tea",
        "massage",
        "tattoo",
        "laundry",
        "dry_cleaning",
        "copyshop",
        "travel_agency",
        "wine",
        "alcohol",
        "books",
        "toys",
        "garden_centre",
        "interior_decoration",
        "outdoor",
        "sports",
        "medical_supply",
        "nutrition_supplements",
    ],
    "amenity": [
        "cafe",
        "restaurant",
        "fast_food",
        "bar",
        "pub",
        "dentist",
        "clinic",
        "doctors",
        "pharmacy",
        "veterinary",
        "kindergarten",
        "language_school",
        "driving_school",
        "music_school",
        "prep_school",
        "coworking_space",
        "marketplace",
        "ice_cream",
        "internet_cafe",
        "studio",
        "food_court",
        "car_wash",
        "childcare",
        "school",
        "college",
        "training",
        "events_venue",
        "conference_centre",
    ],
    "craft": [
        "photographer",
        "tailor",
        "shoemaker",
        "jeweller",
        "plumber",
        "electrician",
        "carpenter",
        "builder",
        "beauty",
        "painter",
        "tiler",
        "gardener",
        "locksmith",
        "printer",
        "signmaker",
        "upholsterer",
        "window_construction",
    ],
    "tourism": ["hotel", "guest_house", "hostel", "apartment"],
    "office": ["company", "estate_agent", "insurance", "lawyer", "accountant", "consulting", "advertising_agency", "it", "therapist"],
    "leisure": ["fitness_centre", "sports_centre", "dance", "sauna", "escape_game", "sports_hall", "swimming_pool"],
    "healthcare": ["clinic", "doctor", "dentist", "physiotherapist", "psychotherapist", "laboratory", "optometrist", "rehabilitation"],
}

SEARCH_PROFILES = {
    "all": {
        "label": "Усі ніші",
        "hint": "Максимальний збір по всіх малих бізнес-точках.",
        "tags": TARGET_TAGS,
    },
    "food": {
        "label": "Їжа / заклади",
        "hint": "Кафе, ресторани, бари, пекарні, фастфуд.",
        "tags": {
            "amenity": ["cafe", "restaurant", "fast_food", "bar", "pub", "ice_cream", "food_court"],
            "shop": ["bakery", "confectionery", "coffee", "tea", "deli", "butcher", "seafood", "greengrocer"],
        },
    },
    "beauty": {
        "label": "Краса",
        "hint": "Салони, перукарні, косметика, масаж, tattoo.",
        "tags": {
            "shop": ["beauty", "hairdresser", "cosmetics", "massage", "tattoo"],
            "craft": ["beauty"],
        },
    },
    "health": {
        "label": "Медицина",
        "hint": "Стоматології, клініки, лікарі, аптеки, ветеринарія.",
        "tags": {
            "amenity": ["dentist", "clinic", "doctors", "pharmacy", "veterinary"],
            "healthcare": ["clinic", "doctor", "dentist", "physiotherapist", "psychotherapist", "laboratory", "optometrist", "rehabilitation"],
            "shop": ["optician", "medical_supply", "nutrition_supplements"],
        },
    },
    "retail": {
        "label": "Магазини",
        "hint": "Квіти, одяг, техніка, меблі, подарунки, pet.",
        "tags": {
            "shop": ["florist", "clothes", "shoes", "jewelry", "electronics", "mobile_phone", "computer", "gift", "stationery", "pet", "furniture", "variety_store", "books", "toys", "garden_centre", "interior_decoration", "outdoor", "sports"],
        },
    },
    "service": {
        "label": "Сервіс / ремонт",
        "hint": "Авто, майстри, ремонт, друк, пральні, locksmith.",
        "tags": {
            "shop": ["car_repair", "car_parts", "tyres", "bicycle", "hardware", "doityourself", "laundry", "dry_cleaning", "copyshop"],
            "amenity": ["car_wash"],
            "craft": ["photographer", "tailor", "shoemaker", "jeweller", "plumber", "electrician", "carpenter", "builder", "painter", "tiler", "gardener", "locksmith", "printer", "signmaker", "upholsterer", "window_construction"],
        },
    },
    "travel": {
        "label": "Туризм",
        "hint": "Готелі, хостели, апартаменти, travel agencies.",
        "tags": {
            "tourism": ["hotel", "guest_house", "hostel", "apartment"],
            "shop": ["travel_agency"],
        },
    },
    "office": {
        "label": "Офіси / послуги",
        "hint": "Юристи, бухгалтери, страхування, агентства, IT.",
        "tags": {
            "office": ["company", "estate_agent", "insurance", "lawyer", "accountant", "consulting", "advertising_agency", "it", "therapist"],
            "amenity": ["coworking_space", "conference_centre", "events_venue"],
        },
    },
    "kids": {
        "label": "Діти / навчання",
        "hint": "Садочки, школи, курси, музичні та мовні школи.",
        "tags": {
            "amenity": ["kindergarten", "language_school", "driving_school", "music_school", "prep_school", "childcare", "school", "college", "training"],
        },
    },
    "auto": {
        "label": "Авто",
        "hint": "СТО, мийки, запчастини, шини, велосервіси.",
        "tags": {
            "shop": ["car_repair", "car_parts", "tyres", "bicycle"],
            "amenity": ["car_wash"],
            "craft": ["mechanic"],
        },
    },
    "home": {
        "label": "Дім / ремонт",
        "hint": "Майстри, меблі, інтер'єр, будматеріали, сад.",
        "tags": {
            "shop": ["hardware", "doityourself", "furniture", "interior_decoration", "garden_centre"],
            "craft": ["plumber", "electrician", "carpenter", "builder", "painter", "tiler", "gardener", "locksmith", "upholsterer", "window_construction"],
        },
    },
    "sport": {
        "label": "Спорт / wellness",
        "hint": "Фітнес, танці, басейни, сауни, спорттовари.",
        "tags": {
            "leisure": ["fitness_centre", "sports_centre", "dance", "sauna", "sports_hall", "swimming_pool"],
            "shop": ["sports", "outdoor", "nutrition_supplements"],
        },
    },
    "events": {
        "label": "Івенти / B2B",
        "hint": "Студії, фотографи, друк, рекламісти, зали подій.",
        "tags": {
            "amenity": ["events_venue", "conference_centre", "studio", "coworking_space"],
            "craft": ["photographer", "printer", "signmaker"],
            "office": ["advertising_agency", "consulting"],
        },
    },
}

SEARCH_PROFILE_LABELS = {key: value["label"] for key, value in SEARCH_PROFILES.items()}

CHAIN_HINTS = {
    "атб",
    "silpo",
    "сільпо",
    "fora",
    "фора",
    "eva",
    "watsons",
    "rozetka",
    "mcdonald",
    "kfc",
    "burger king",
    "nova poshta",
    "нова пошта",
    "ukrposhta",
    "укрпошта",
    "privatbank",
    "приватбанк",
    "monobank",
    "otp bank",
    "raiffeisen",
    "vodafone",
    "kyivstar",
    "lifecell",
    "brsm",
    "wog",
    "okko",
    "soc ar",
    "socar",
}

CSV_FIELDS = [
    "score",
    "priority",
    "name",
    "category",
    "category_label",
    "business_direction",
    "city",
    "address",
    "phone",
    "email",
    "website",
    "social_links",
    "messengers",
    "opening_hours",
    "brand",
    "operator",
    "has_website",
    "offer_angle",
    "source",
    "source_id",
    "lat",
    "lon",
    "call_status",
    "notes",
]


@dataclass
class Lead:
    score: int
    priority: str
    name: str
    category: str
    category_label: str
    business_direction: str
    city: str
    address: str
    phone: str
    email: str
    website: str
    social_links: str
    messengers: str
    opening_hours: str
    brand: str
    operator: str
    has_website: str
    offer_angle: str
    source: str
    source_id: str
    lat: str = ""
    lon: str = ""
    call_status: str = "new"
    notes: str = ""


def request_json(url: str, *, data: str | None = None, timeout: int = 60) -> Any:
    body = data.encode("utf-8") if data is not None else None
    headers = {"User-Agent": USER_AGENT}
    if body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class OverpassAttemptError(RuntimeError):
    def __init__(self, endpoint: str, radius_km: float, original: Exception):
        self.endpoint = endpoint
        self.radius_km = radius_km
        self.original = original
        super().__init__(f"{endpoint} / {radius_km:g} км: {original}")


class OverpassUnavailable(RuntimeError):
    def __init__(self, attempts: list[OverpassAttemptError]):
        self.attempts = attempts
        detail = "; ".join(str(attempt) for attempt in attempts[-4:])
        super().__init__(f"Overpass сейчас не ответил. Последние попытки: {detail}")


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def normalize_phone(tags: dict[str, Any]) -> str:
    raw = (
        tags.get("contact:phone")
        or tags.get("phone")
        or tags.get("mobile")
        or tags.get("contact:mobile")
        or tags.get("contact:phone:mobile")
        or tags.get("phone:mobile")
        or ""
    )
    return clean_text(raw)


def normalize_url(value: str) -> str:
    value = clean_text(value)
    if not value:
        return ""
    if value.startswith(("http://", "https://")):
        return value
    if "." in value and " " not in value:
        return f"https://{value}"
    return value


def first_tag(tags: dict[str, Any], *names: str) -> str:
    for name in names:
        if tags.get(name):
            return clean_text(tags[name])
    return ""


def tags_for_profile(profile: str = "all") -> dict[str, list[str]]:
    selected = SEARCH_PROFILES.get(profile, SEARCH_PROFILES["all"])["tags"]
    return deepcopy(selected)


def profile_label(profile: str = "all") -> str:
    return SEARCH_PROFILE_LABELS.get(profile, SEARCH_PROFILE_LABELS["all"])


def is_chain_like(tags: dict[str, Any]) -> bool:
    text = " ".join(
        clean_text(tags.get(key, "")).lower()
        for key in ("name", "brand", "operator", "official_name", "network")
    )
    return any(hint in text for hint in CHAIN_HINTS)


@lru_cache(maxsize=128)
def geocode_city(city: str, nominatim_url: str = DEFAULT_NOMINATIM_URL) -> dict[str, Any]:
    query = urllib.parse.urlencode(
        {
            "q": f"{city}, Ukraine",
            "format": "jsonv2",
            "limit": "1",
            "addressdetails": "1",
        }
    )
    results = request_json(f"{nominatim_url}?{query}", timeout=30)
    if not results:
        raise RuntimeError(f"Не нашёл город через Nominatim: {city}")
    south, north, west, east = [float(x) for x in results[0]["boundingbox"]]
    return {
        "south": south,
        "west": west,
        "north": north,
        "east": east,
        "lat": float(results[0]["lat"]),
        "lon": float(results[0]["lon"]),
    }


def place_from_coordinates(lat: float, lon: float) -> dict[str, Any]:
    return {
        "south": lat,
        "west": lon,
        "north": lat,
        "east": lon,
        "lat": lat,
        "lon": lon,
    }


def build_overpass_query(place: dict[str, Any], limit: int, radius_km: float, profile: str = "all") -> str:
    radius_m = int(radius_km * 1000)
    lat = place["lat"]
    lon = place["lon"]
    selectors: list[str] = []
    for key, values in tags_for_profile(profile).items():
        value_expr = "|".join(re.escape(value) for value in values)
        selectors.append(f'nwr["{key}"~"^({value_expr})$"](around:{radius_m},{lat},{lon});')
    return f"""
[out:json][timeout:45];
(
  {' '.join(selectors)}
);
out center tags {limit};
"""


def build_overpass_bbox_query(
    south: float,
    west: float,
    north: float,
    east: float,
    limit: int,
    profile: str = "all",
) -> str:
    selectors: list[str] = []
    for key, values in tags_for_profile(profile).items():
        value_expr = "|".join(re.escape(value) for value in values)
        selectors.append(f'node["{key}"~"^({value_expr})$"]({south},{west},{north},{east});')
        selectors.append(f'way["{key}"~"^({value_expr})$"]({south},{west},{north},{east});')
    return f"""
[out:json][timeout:35];
(
  {' '.join(selectors)}
);
out center tags {limit};
"""


def category_from_tags(tags: dict[str, Any]) -> str:
    for key in ("shop", "amenity", "craft", "tourism", "office", "leisure", "healthcare"):
        if tags.get(key):
            return f"{key}:{tags[key]}"
    return "business"


def business_direction(category: str) -> str:
    if any(x in category for x in ("cafe", "restaurant", "fast_food", "bar", "pub", "bakery", "confectionery")):
        return "Їжа та заклади"
    if any(x in category for x in ("beauty", "hairdresser", "cosmetics")):
        return "Краса та догляд"
    if any(x in category for x in ("dentist", "clinic", "doctors", "pharmacy", "veterinary")):
        return "Медицина та здоров'я"
    if any(x in category for x in ("hotel", "guest_house", "hostel", "apartment")):
        return "Туризм та розміщення"
    if any(x in category for x in ("car_repair", "mobile_phone", "computer", "bicycle")):
        return "Сервіс та ремонт"
    if any(x in category for x in ("clothes", "shoes", "jewelry", "florist", "furniture", "pet")):
        return "Роздріб та магазини"
    if any(x in category for x in ("estate_agent", "lawyer", "accountant", "insurance", "company")):
        return "Професійні послуги"
    if any(x in category for x in ("fitness_centre", "sports_centre", "dance", "sauna", "escape_game")):
        return "Спорт та дозвілля"
    if "craft:" in category:
        return "Майстри та локальні послуги"
    return "Малий бізнес"


def category_label(category: str) -> str:
    labels = {
        "amenity:cafe": "кафе",
        "amenity:restaurant": "ресторан",
        "amenity:fast_food": "фастфуд",
        "shop:hairdresser": "перукарня",
        "shop:beauty": "beauty-салон",
        "amenity:dentist": "стоматологія",
        "amenity:clinic": "клініка",
        "tourism:hotel": "готель",
        "tourism:hostel": "хостел",
        "shop:car_repair": "автосервис",
        "leisure:fitness_centre": "фітнес-центр",
        "leisure:sports_centre": "спортцентр",
        "leisure:dance": "танцювальна студія",
        "amenity:coworking_space": "коворкінг",
        "shop:electronics": "електроніка",
        "shop:hardware": "господарчий магазин",
    }
    return labels.get(category, category.replace(":", " / "))


def links_from_tags(tags: dict[str, Any], names: tuple[str, ...]) -> str:
    values = []
    for name in names:
        value = first_tag(tags, name)
        if value:
            values.append(f"{name}={value}")
    return " | ".join(values)


def address_from_tags(tags: dict[str, Any]) -> str:
    parts = [
        first_tag(tags, "addr:street"),
        first_tag(tags, "addr:housenumber"),
        first_tag(tags, "addr:unit"),
        first_tag(tags, "addr:place"),
        first_tag(tags, "addr:district"),
        first_tag(tags, "addr:city"),
        first_tag(tags, "addr:postcode"),
    ]
    return clean_text(", ".join(part for part in parts if part))


def operational_notes(tags: dict[str, Any]) -> str:
    interesting = {
        "cuisine": "кухня",
        "delivery": "доставка",
        "takeaway": "takeaway",
        "reservation": "бронь",
        "payment:cash": "готівка",
        "payment:cards": "картки",
        "wheelchair": "доступність",
        "internet_access": "wi-fi",
        "capacity": "місткість",
        "rooms": "кімнати",
        "stars": "зірки",
        "service": "послуги",
        "service:bicycle:repair": "ремонт велосипедів",
        "service:vehicle:repair": "ремонт авто",
        "opening_hours": "графік",
        "addr:floor": "поверх",
    }
    notes = []
    for key, label in interesting.items():
        value = first_tag(tags, key)
        if value:
            notes.append(f"{label}: {value}")
    return " | ".join(notes)


def offer_for(category: str, has_website: bool, has_phone: bool) -> str:
    base = "швидкий сайт-візитка з кнопками дзвінка та месенджерів"
    if any(x in category for x in ("cafe", "restaurant", "fast_food", "bar", "pub")):
        base = "меню, карта, бронювання столика і кнопка замовлення"
    elif any(x in category for x in ("beauty", "hairdresser", "cosmetics")):
        base = "лендинг салону з прайсом, записом і портфоліо робіт"
    elif any(x in category for x in ("dentist", "clinic", "doctors", "veterinary")):
        base = "сайт послуг із довірою, записом і відгуками"
    elif any(x in category for x in ("hotel", "guest_house", "hostel", "apartment")):
        base = "сторінка розміщення з фото, цінами та бронюванням"
    elif any(x in category for x in ("car_repair", "bicycle")):
        base = "сайт сервісу з послугами, цінами та заявкою"
    elif any(x in category for x in ("fitness_centre", "sports_centre", "dance", "sauna")):
        base = "сторінка з абонементами, розкладом, тренерами та записом"

    if not has_website and has_phone:
        return f"немає сайту, є телефон: запропонувати {base}"
    if not has_website:
        return f"немає сайту: запропонувати {base}, спочатку знайти контакт"
    return "сайт уже є: запропонувати аудит, редизайн або рекламу"


def score_lead(tags: dict[str, Any], category: str) -> int:
    website = first_tag(tags, "website", "contact:website", "url", "contact:url", "website:official")
    phone = normalize_phone(tags)
    email = first_tag(tags, "email", "contact:email")
    score = 40
    if phone:
        score += 35
    if email:
        score += 15
    if not website:
        score += 30
    else:
        score -= 15
    if first_tag(tags, "opening_hours"):
        score += 5
    if links_from_tags(tags, ("contact:instagram", "instagram", "contact:facebook", "facebook")):
        score += 8
    if links_from_tags(tags, ("contact:telegram", "telegram", "contact:viber", "viber", "contact:whatsapp", "whatsapp")):
        score += 8
    if address_from_tags(tags):
        score += 4
    if operational_notes(tags):
        score += 4
    if any(x in category for x in ("beauty", "hairdresser", "cafe", "restaurant", "dentist", "clinic", "hotel", "car_repair")):
        score += 10
    if is_chain_like(tags):
        score -= 25
    return max(0, min(score, 100))


def priority(score: int) -> str:
    if score >= 85:
        return "hot"
    if score >= 65:
        return "warm"
    return "cold"


def parse_overpass_elements(data: dict[str, Any], city: str, limit: int) -> list[Lead]:
    leads: list[Lead] = []
    seen: set[str] = set()

    for item in data.get("elements", []):
        tags = item.get("tags") or {}
        name = clean_text(tags.get("name"))
        if not name:
            continue
        source_id = f"osm:{item.get('type')}:{item.get('id')}"
        if source_id in seen:
            continue
        seen.add(source_id)

        category = category_from_tags(tags)
        phone = normalize_phone(tags)
        email = first_tag(tags, "email", "contact:email")
        website = normalize_url(first_tag(tags, "website", "contact:website", "url", "contact:url", "website:official"))
        social_links = links_from_tags(
            tags,
            (
                "contact:instagram",
                "instagram",
                "brand:instagram",
                "contact:facebook",
                "facebook",
                "brand:facebook",
                "contact:youtube",
                "youtube",
                "contact:tiktok",
                "tiktok",
                "contact:linkedin",
                "linkedin",
            ),
        )
        messengers = links_from_tags(
            tags,
            (
                "contact:telegram",
                "telegram",
                "contact:viber",
                "viber",
                "contact:whatsapp",
                "whatsapp",
            ),
        )
        score = score_lead(tags, category)
        center = item.get("center") or {}
        lat = item.get("lat", center.get("lat", ""))
        lon = item.get("lon", center.get("lon", ""))
        leads.append(
            Lead(
                score=score,
                priority=priority(score),
                name=name,
                category=category,
                category_label=category_label(category),
                business_direction=business_direction(category),
                city=city,
                address=address_from_tags(tags),
                phone=phone,
                email=email,
                website=website,
                social_links=social_links,
                messengers=messengers,
                opening_hours=first_tag(tags, "opening_hours"),
                brand=first_tag(tags, "brand", "brand:en", "brand:uk"),
                operator=first_tag(tags, "operator", "operator:en", "operator:uk"),
                has_website="yes" if website else "no",
                offer_angle=offer_for(category, bool(website), bool(phone)),
                source="OpenStreetMap Overpass",
                source_id=source_id,
                lat=clean_text(lat),
                lon=clean_text(lon),
                notes=operational_notes(tags),
            )
        )
    leads.sort(key=lambda lead: lead.score, reverse=True)
    return leads[:limit]


def leads_from_overpass(city: str, limit: int, overpass_url: str, radius_km: float, profile: str = "all") -> list[Lead]:
    place = geocode_city(city)
    query = build_overpass_query(place, limit, radius_km, profile)
    payload = urllib.parse.urlencode({"data": query})
    data = request_json(overpass_url, data=payload, timeout=70)
    return parse_overpass_elements(data, city, limit)


def fallback_radii(radius_km: float) -> list[float]:
    candidates = [radius_km, min(radius_km, 5), 3, 2, 1]
    result: list[float] = []
    for value in candidates:
        rounded = round(max(float(value), 0.5), 1)
        if rounded not in result:
            result.append(rounded)
    return result


def bbox_around(lat: float, lon: float, radius_km: float) -> tuple[float, float, float, float]:
    lat_delta = radius_km / 111.0
    lon_delta = radius_km / (111.0 * max(math.cos(math.radians(lat)), 0.2))
    return lat - lat_delta, lon - lon_delta, lat + lat_delta, lon + lon_delta


def approx_distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    lat_km = (lat2 - lat1) * 111.0
    lon_km = (lon2 - lon1) * 111.0 * max(math.cos(math.radians((lat1 + lat2) / 2)), 0.2)
    return math.hypot(lat_km, lon_km)


def grid_bboxes(place: dict[str, Any], radius_km: float) -> list[tuple[float, float, float, float]]:
    south, west, north, east = bbox_around(place["lat"], place["lon"], radius_km)
    cell_size_km = 2.5 if radius_km <= 20 else 8.0
    grid = min(12, max(2, math.ceil(radius_km / cell_size_km)))
    lat_step = (north - south) / grid
    lon_step = (east - west) / grid
    cells: list[tuple[float, float, float, float]] = []
    center_lat = place["lat"]
    center_lon = place["lon"]
    for row in range(grid):
        for col in range(grid):
            cell_south = south + row * lat_step
            cell_north = cell_south + lat_step
            cell_west = west + col * lon_step
            cell_east = cell_west + lon_step
            cell_lat = (cell_south + cell_north) / 2
            cell_lon = (cell_west + cell_east) / 2
            if approx_distance_km(center_lat, center_lon, cell_lat, cell_lon) > radius_km * 1.08:
                continue
            cells.append((cell_south, cell_west, cell_north, cell_east))
    cells.sort(
        key=lambda cell: abs(((cell[0] + cell[2]) / 2) - center_lat)
        + abs(((cell[1] + cell[3]) / 2) - center_lon)
    )
    return cells


def dedupe_leads(leads: list[Lead]) -> list[Lead]:
    result: list[Lead] = []
    seen: set[str] = set()
    for lead in sorted(leads, key=lambda item: item.score, reverse=True):
        key = lead.source_id or "|".join([lead.name.lower(), lead.city.lower(), lead.address.lower()])
        if key in seen:
            continue
        seen.add(key)
        result.append(lead)
    return result


def resilient_leads_from_overpass(
    city: str,
    limit: int,
    radius_km: float,
    endpoints: list[str] | None = None,
    progress_callback=None,
    profile: str = "all",
) -> tuple[list[Lead], dict[str, Any]]:
    place = geocode_city(city)
    attempts: list[OverpassAttemptError] = []
    endpoint_list = endpoints or OVERPASS_ENDPOINTS
    adjusted_limit = min(max(limit, 1), 600)
    total_attempts = len(fallback_radii(radius_km)) * len(endpoint_list)

    for radius in fallback_radii(radius_km):
        query = build_overpass_query(place, adjusted_limit, radius, profile)
        payload = urllib.parse.urlencode({"data": query})
        for endpoint in endpoint_list:
            try:
                if progress_callback:
                    progress_callback(
                        len(attempts) + 1,
                        total_attempts,
                        endpoint,
                        radius,
                    )
                data = request_json(endpoint, data=payload, timeout=22)
                leads = parse_overpass_elements(data, city, limit)
                meta = {
                    "endpoint": endpoint,
                    "radius_km": radius,
                    "requested_radius_km": radius_km,
                    "limit": adjusted_limit,
                    "attempts": len(attempts) + 1,
                    "fallback_used": endpoint != endpoint_list[0] or radius != radius_km,
                    "profile": profile,
                    "profile_label": profile_label(profile),
                }
                return leads, meta
            except (HTTPError, URLError, TimeoutError, OSError) as exc:
                attempts.append(OverpassAttemptError(endpoint, radius, exc))
                if isinstance(exc, HTTPError) and exc.code not in {429, 500, 502, 503, 504}:
                    raise
    raise OverpassUnavailable(attempts)


def aggressive_leads_from_overpass(
    city: str,
    limit: int,
    radius_km: float,
    endpoints: list[str] | None = None,
    progress_callback=None,
    center_lat: float | None = None,
    center_lon: float | None = None,
    profile: str = "all",
) -> tuple[list[Lead], dict[str, Any]]:
    place = place_from_coordinates(center_lat, center_lon) if center_lat is not None and center_lon is not None else geocode_city(city)
    endpoint_list = endpoints or OVERPASS_ENDPOINTS
    cells = grid_bboxes(place, radius_km)
    all_leads: list[Lead] = []
    attempts: list[OverpassAttemptError] = []
    target_limit = max(1, limit)
    per_cell_limit = min(250, max(60, math.ceil(target_limit / max(len(cells), 1)) + 40))
    total_attempts = len(cells) * len(endpoint_list)
    last_endpoint = ""
    last_radius = radius_km

    for cell_index, (south, west, north, east) in enumerate(cells, start=1):
        if len(dedupe_leads(all_leads)) >= target_limit:
            break
        query = build_overpass_bbox_query(south, west, north, east, per_cell_limit, profile)
        payload = urllib.parse.urlencode({"data": query})
        for endpoint_index, endpoint in enumerate(endpoint_list, start=1):
            attempt = ((cell_index - 1) * len(endpoint_list)) + endpoint_index
            if progress_callback:
                progress_callback(attempt, total_attempts, endpoint, radius_km)
            try:
                data = request_json(endpoint, data=payload, timeout=6)
                all_leads.extend(parse_overpass_elements(data, city, per_cell_limit))
                last_endpoint = endpoint
                break
            except (HTTPError, URLError, TimeoutError, OSError) as exc:
                attempts.append(OverpassAttemptError(endpoint, radius_km, exc))
                if isinstance(exc, HTTPError) and exc.code not in {429, 500, 502, 503, 504}:
                    raise

    leads = dedupe_leads(all_leads)[:target_limit]
    if not leads and attempts:
        raise OverpassUnavailable(attempts)
    return leads, {
        "endpoint": last_endpoint or (endpoint_list[0] if endpoint_list else ""),
        "radius_km": last_radius,
        "requested_radius_km": radius_km,
        "limit": target_limit,
        "attempts": min(total_attempts, len(attempts) + len(cells)),
        "fallback_used": bool(attempts),
        "cells": len(cells),
        "partial_errors": len(attempts),
        "strategy": "aggressive-grid",
        "profile": profile,
        "profile_label": profile_label(profile),
    }


def get_fop_resource() -> dict[str, Any]:
    url = f"https://data.gov.ua/api/3/action/package_show?id={DATA_GOV_PACKAGE_ID}"
    package = request_json(url, timeout=30)
    resources = package["result"]["resources"]
    fop_resources = [r for r in resources if clean_text(r.get("name")).lower() == "fop.zip"]
    if not fop_resources:
        raise RuntimeError("Не нашёл FOP.zip в официальном наборе ЕДР.")
    return sorted(fop_resources, key=lambda r: r.get("last_modified") or r.get("created") or "", reverse=True)[0]


def download_file(url: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(target.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as response, part.open("wb") as out:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        last_report = time.time()
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if time.time() - last_report > 2:
                if total:
                    print(f"downloaded {done / total:.1%}", file=sys.stderr)
                else:
                    print(f"downloaded {done // (1024 * 1024)} MB", file=sys.stderr)
                last_report = time.time()
    part.replace(target)


def iter_fop_subjects(zip_path: Path) -> Iterable[dict[str, str]]:
    with zipfile.ZipFile(zip_path) as archive:
        xml_names = [name for name in archive.namelist() if name.lower().endswith(".xml")]
        if not xml_names:
            raise RuntimeError(f"В архиве нет XML: {zip_path}")
        with archive.open(xml_names[0]) as xml_file:
            for _, elem in ET.iterparse(CleanXmlReader(xml_file), events=("end",)):
                if elem.tag.endswith("SUBJECT"):
                    row = {child.tag.split("}")[-1]: clean_text(child.text) for child in list(elem)}
                    yield row
                    elem.clear()


def leads_from_fop(zip_path: Path, city: str, limit: int) -> list[Lead]:
    leads: list[Lead] = []
    for row in iter_fop_subjects(zip_path):
        state = row.get("STAN", "")
        terminated = row.get("TERMINATED_INFO", "")
        if terminated or any(marker in state.lower() for marker in ("припин", "прекращ", "terminated")):
            continue
        name = row.get("NAME", "")
        if not name:
            continue
        score = 35
        if row.get("REGISTRATION"):
            score += 5
        leads.append(
            Lead(
                score=score,
                priority=priority(score),
                name=name,
                category="FOP/EDR",
                category_label="ФОП з ЄДР",
                business_direction="Офіційний ФОП",
                city=city,
                address="",
                phone="",
                email="",
                website="",
                social_links="",
                messengers="",
                opening_hours="",
                brand="",
                operator="",
                has_website="unknown",
                offer_angle="офіційний ФОП з ЄДР: перед дзвінком потрібно окремо знайти телефон, сайт або соцмережі",
                source="data.gov.ua EDR FOP",
                source_id=row.get("RECORD", ""),
                notes=f"state={state}; registration={row.get('REGISTRATION', '')}",
            )
        )
        if len(leads) >= limit:
            break
    return leads


def write_csv(leads: list[Lead], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for lead in leads:
            writer.writerow({field: asdict(lead).get(field, "") for field in CSV_FIELDS})


def write_json(leads: list[Lead], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(lead) for lead in leads], ensure_ascii=False, indent=2), encoding="utf-8")


def write_html(leads: list[Lead], path: Path, title: str) -> None:
    rows = []
    for lead in leads:
        phone = f'<a href="tel:{html.escape(lead.phone)}">{html.escape(lead.phone)}</a>' if lead.phone else ""
        website = f'<a href="{html.escape(lead.website)}" target="_blank">site</a>' if lead.website else "нет"
        map_link = ""
        if lead.lat and lead.lon:
            map_link = f'<a href="https://www.openstreetmap.org/?mlat={html.escape(lead.lat)}&mlon={html.escape(lead.lon)}#map=18/{html.escape(lead.lat)}/{html.escape(lead.lon)}" target="_blank">map</a>'
        rows.append(
            "<tr>"
            f"<td><b>{lead.score}</b><span>{html.escape(lead.priority)}</span></td>"
            f"<td>{html.escape(lead.name)}<small>{html.escape(lead.category)}</small></td>"
            f"<td>{html.escape(lead.address)}</td>"
            f"<td>{phone}<small>{html.escape(lead.email)}</small></td>"
            f"<td>{website}</td>"
            f"<td>{html.escape(lead.offer_angle)}</td>"
            f"<td>{map_link}</td>"
            "</tr>"
        )
    document = f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    :root {{ color-scheme: light; --ink:#17202a; --muted:#637083; --line:#d9e1ea; --hot:#bd2d2d; --warm:#996c00; --bg:#f6f8fb; --card:#ffffff; }}
    body {{ margin:0; font:14px/1.45 Arial, sans-serif; background:var(--bg); color:var(--ink); }}
    header {{ padding:28px 32px 18px; background:#ffffff; border-bottom:1px solid var(--line); }}
    h1 {{ margin:0 0 8px; font-size:26px; }}
    p {{ margin:0; color:var(--muted); }}
    main {{ padding:24px 32px; }}
    table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); }}
    th, td {{ padding:12px; border-bottom:1px solid var(--line); vertical-align:top; text-align:left; }}
    th {{ font-size:12px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; background:#f9fbfd; }}
    td:first-child {{ width:76px; }}
    span, small {{ display:block; color:var(--muted); margin-top:3px; }}
    a {{ color:#0b64b4; text-decoration:none; }}
    @media (max-width: 820px) {{ main, header {{ padding-left:14px; padding-right:14px; }} table {{ font-size:12px; }} th, td {{ padding:8px; }} }}
  </style>
</head>
<body>
  <header>
    <h1>{html.escape(title)}</h1>
    <p>Лиды отсортированы по приоритету: выше балл, тем лучше кандидат для предложения сайта.</p>
  </header>
  <main>
    <table>
      <thead><tr><th>Балл</th><th>Бизнес</th><th>Адрес</th><th>Контакт</th><th>Сайт</th><th>Что продавать</th><th>Карта</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
  </main>
</body>
</html>
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document, encoding="utf-8")


def write_outputs(leads: list[Lead], out_dir: Path, stem: str, title: str) -> None:
    write_csv(leads, out_dir / f"{stem}.csv")
    write_json(leads, out_dir / f"{stem}.json")
    write_html(leads, out_dir / f"{stem}.html", title)


def cmd_osm(args: argparse.Namespace) -> None:
    if args.overpass_url == DEFAULT_OVERPASS_URL:
        leads, meta = resilient_leads_from_overpass(args.city, args.limit, args.radius_km, profile=args.profile)
        if meta["fallback_used"]:
            print(
                "Запасной режим: "
                f"endpoint={meta['endpoint']}, radius={meta['radius_km']} км, attempts={meta['attempts']}"
            )
    else:
        leads = leads_from_overpass(args.city, args.limit, args.overpass_url, args.radius_km, profile=args.profile)
    stem = f"osm_{slugify(args.city)}_{args.profile}"
    write_outputs(leads, Path(args.out), stem, f"Ліди малого бізнесу: {args.city} · {profile_label(args.profile)}")
    print(f"Готово: {len(leads)} лидов -> {args.out}/{stem}.csv, .json, .html")


def cmd_edr(args: argparse.Namespace) -> None:
    resource = get_fop_resource()
    print(f"FOP.zip обновлён: {resource.get('last_modified')}; url: {resource.get('url')}")
    zip_path = Path(args.cache) / "fop.zip"
    if args.download:
        print(f"Скачиваю официальный архив ФОП в {zip_path}. Он большой, это нормально.")
        download_file(resource["url"], zip_path)
    elif not zip_path.exists():
        raise RuntimeError(
            f"Архива ещё нет локально: {zip_path}. Запустите эту же команду с --download."
        )
    leads = leads_from_fop(zip_path, args.city, args.limit)
    stem = f"edr_fop_{slugify(args.city)}"
    write_outputs(leads, Path(args.out), stem, f"ЕДР ФОП: {args.city}")
    print(f"Готово: {len(leads)} записей -> {args.out}/{stem}.csv, .json, .html")


def slugify(value: str) -> str:
    value = value.lower().strip()
    value = re.sub(r"[^0-9a-zа-яіїєґё_-]+", "_", value, flags=re.IGNORECASE)
    return value.strip("_") or "ukraine"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Бесплатный парсер лидов малого бизнеса Украины для продажи сайтов."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    osm = sub.add_parser("osm", help="Найти бизнесы в городе через OpenStreetMap/Overpass.")
    osm.add_argument("--city", required=True, help="Город в Украине, например: Kyiv, Lviv, Odesa.")
    osm.add_argument("--limit", type=int, default=300, help="Сколько лидов сохранить.")
    osm.add_argument("--radius-km", type=float, default=6.0, help="Радиус от центра города. Увеличивайте для большего охвата.")
    osm.add_argument("--profile", choices=sorted(SEARCH_PROFILES.keys()), default="all", help="Ніша пошуку: all, food, beauty, health, retail, service, travel, office, kids, auto, home, sport, events.")
    osm.add_argument("--out", default="output", help="Папка для CSV/JSON/HTML.")
    osm.add_argument("--overpass-url", default=DEFAULT_OVERPASS_URL, help="Endpoint Overpass API.")
    osm.set_defaults(func=cmd_osm)

    edr = sub.add_parser("edr-fop", help="Выгрузить активных ФОП из официального архива ЕДР.")
    edr.add_argument("--city", default="Ukraine", help="Метка города/региона для экспорта.")
    edr.add_argument("--limit", type=int, default=1000, help="Сколько записей сохранить.")
    edr.add_argument("--out", default="output", help="Папка для CSV/JSON/HTML.")
    edr.add_argument("--cache", default=".cache", help="Папка для большого архива FOP.zip.")
    edr.add_argument("--download", action="store_true", help="Перекачать FOP.zip даже если он уже есть.")
    edr.set_defaults(func=cmd_edr)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
        return 0
    except KeyboardInterrupt:
        print("Остановлено пользователем.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
