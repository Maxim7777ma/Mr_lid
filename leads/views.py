from __future__ import annotations

import hashlib
import re
import threading
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote_plus, urlparse

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from lead_parser import (
    OverpassUnavailable,
    SEARCH_PROFILE_LABELS,
    aggressive_leads_from_overpass,
    download_file,
    get_fop_resource,
    leads_from_fop,
)

from .models import Lead, ParserRun


def normalize(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def make_fingerprint(data: dict[str, str]) -> str:
    if data.get("source_id"):
        raw = f"source:{data.get('source_id')}"
    else:
        raw = "|".join(
            normalize(data.get(key, ""))
            for key in ("name", "city", "address", "phone", "website")
        )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def phone_key(value: str) -> str:
    return re.sub(r"\D+", "", value or "")


def website_key(value: str) -> str:
    value = (value or "").strip().lower()
    if not value:
        return ""
    parsed = urlparse(value if "://" in value else f"https://{value}")
    host = parsed.netloc.removeprefix("www.")
    path = parsed.path.rstrip("/")
    return f"{host}{path}"


GENERIC_WEBSITE_KEYS = {
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "t.me",
    "telegram.me",
    "google.com",
    "maps.google.com",
    "prom.ua",
    "olx.ua",
}


def business_key(value: str) -> str:
    value = normalize(value)
    value = re.sub(r"[^\wа-яіїєґё]+", " ", value, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", value).strip()


def append_unique_value(current: str, incoming: str, limit: int = 120) -> str:
    current = (current or "").strip()
    incoming = (incoming or "").strip()
    if not incoming:
        return current
    if not current:
        return incoming[:limit]
    parts = [part.strip() for part in current.split(";") if part.strip()]
    if incoming in parts:
        return current
    merged = f"{current}; {incoming}"
    return merged[:limit]


def find_existing_lead(data: dict[str, str]) -> Lead | None:
    fingerprint = data.get("fingerprint", "")
    if fingerprint:
        existing = Lead.objects.filter(fingerprint=fingerprint).first()
        if existing:
            return existing

    source_id = (data.get("source_id") or "").strip()
    if source_id:
        existing = Lead.objects.filter(source_id=source_id).first()
        if existing:
            return existing

    city = (data.get("city") or "").strip()
    incoming_phone = phone_key(data.get("phone", ""))
    if len(incoming_phone) >= 7:
        candidates = Lead.objects.exclude(phone="")
        if city:
            candidates = candidates.filter(city__iexact=city)
        for lead in candidates.only("id", "phone")[:10000]:
            existing_phone = phone_key(lead.phone)
            if existing_phone and (
                existing_phone == incoming_phone
                or existing_phone.endswith(incoming_phone[-9:])
                or incoming_phone.endswith(existing_phone[-9:])
            ):
                return lead

    incoming_site = website_key(data.get("website", ""))
    if incoming_site and incoming_site not in GENERIC_WEBSITE_KEYS:
        for lead in Lead.objects.exclude(website="").only("id", "website")[:10000]:
            if website_key(lead.website) == incoming_site:
                return lead

    incoming_name = business_key(data.get("name", ""))
    incoming_address = business_key(data.get("address", ""))
    if incoming_name and city:
        candidates = Lead.objects.filter(city__iexact=city).only("id", "name", "address")[:10000]
        for lead in candidates:
            same_name = business_key(lead.name) == incoming_name
            same_address = incoming_address and business_key(lead.address) == incoming_address
            if same_name and (same_address or not incoming_address):
                return lead
    return None


def merge_existing_lead(existing: Lead, defaults: dict[str, str], incoming_status: str) -> bool:
    changed = False
    for field, value in defaults.items():
        current = getattr(existing, field)
        if field == "source":
            merged = append_unique_value(current, value)
            if merged != current:
                setattr(existing, field, merged)
                changed = True
            continue
        if field == "source_id":
            if not current and value:
                setattr(existing, field, value)
                changed = True
            continue
        if not current and value:
            setattr(existing, field, value)
            changed = True
        elif field in {"score", "priority", "offer_angle"} and current != value:
            setattr(existing, field, value)
            changed = True
    if existing.status == Lead.STATUS_NEW:
        existing.status = incoming_status
        changed = True
    return changed


def import_leads(parsed_leads) -> tuple[int, int, int]:
    created = updated = duplicates = 0
    for parsed in parsed_leads:
        data = asdict(parsed)
        data["status"] = Lead.STATUS_READY_TO_CALL if data.get("phone") else Lead.STATUS_FIND_CONTACT
        data["fingerprint"] = make_fingerprint(data)
        defaults = {
            "score": data["score"],
            "priority": data["priority"],
            "name": data["name"],
            "category": data["category"],
            "category_label": data.get("category_label", ""),
            "business_direction": data.get("business_direction", ""),
            "city": data["city"],
            "address": data["address"],
            "phone": data["phone"],
            "email": data["email"],
            "website": data["website"],
            "social_links": data.get("social_links", ""),
            "messengers": data.get("messengers", ""),
            "opening_hours": data.get("opening_hours", ""),
            "brand": data.get("brand", ""),
            "operator": data.get("operator", ""),
            "has_website": data["has_website"],
            "offer_angle": data["offer_angle"],
            "source": data["source"],
            "source_id": data["source_id"],
            "lat": data["lat"],
            "lon": data["lon"],
            "notes": data.get("notes", ""),
        }
        existing = find_existing_lead(data)
        if existing:
            duplicates += 1
            if merge_existing_lead(existing, defaults, data["status"]):
                existing.save()
                updated += 1
            continue
        Lead.objects.create(fingerprint=data["fingerprint"], status=data["status"], **defaults)
        created += 1
    return created, updated, duplicates


def parser_error_hint(exc: Exception) -> str:
    text = str(exc)
    if any(part in text.lower() for part in ["xml", "fop", "edr", "data.gov", "invalid character"]):
        return (
            "Офіційний архів EDR/ФОП прочитався з помилкою у даних. "
            "Система чистить XML і пробує повторно; якщо не вийде, перезапусти EDR / ФОП ще раз."
        )
    if "504" in text or "Gateway Timeout" in text:
        return (
            "Overpass перегружен или запрос слишком широкий. "
            "Попробуйте радиус 1-3 км, лимит 50-200, либо запустите город частями."
        )
    if "429" in text:
        return "Слишком много запросов. Подождите 5-10 минут и запустите меньший радиус."
    if "Nominatim" in text:
        return "Город не найден. Попробуйте английское название: Kyiv, Lviv, Odesa, Dnipro."
    return "Попробуйте меньший радиус/лимит или повторите через пару минут."


def update_run(run: ParserRun, progress: int, message: str, **fields) -> None:
    run.progress = progress
    run.progress_message = message
    run.heartbeat_at = timezone.now()
    for field, value in fields.items():
        setattr(run, field, value)
    run.save()


def mark_stale_parser_runs(max_age_minutes: int = 15) -> int:
    cutoff = timezone.now() - timedelta(minutes=max_age_minutes)
    stale = ParserRun.objects.filter(
        Q(status__in=[ParserRun.STATUS_QUEUED, ParserRun.STATUS_RUNNING])
        & (Q(heartbeat_at__lt=cutoff) | Q(heartbeat_at__isnull=True, started_at__lt=cutoff))
    )
    return stale.update(
        status=ParserRun.STATUS_FAILED,
        progress=100,
        progress_message="Запуск зупинився після перезавантаження сервера. Запусти ще раз з меншим радіусом або тією ж нішею.",
        error="Stale parser run: no heartbeat from worker thread.",
        finished_at=timezone.now(),
    )


def ensure_fop_archive(resource: dict[str, str], run: ParserRun) -> Path:
    target = Path("output") / "fop.zip"

    def archive_ok(path: Path) -> bool:
        if not path.exists() or path.stat().st_size < 1024:
            return False
        try:
            with zipfile.ZipFile(path) as archive:
                return archive.testzip() is None and any(name.lower().endswith(".xml") for name in archive.namelist())
        except zipfile.BadZipFile:
            return False

    if archive_ok(target):
        return target
    if target.exists():
        target.unlink()
    update_run(run, 35, "Завантажуємо свіжий FOP.zip з data.gov.ua", endpoint=resource.get("url", ""))
    download_file(resource["url"], target)
    if not archive_ok(target):
        raise RuntimeError("EDR/FOP archive downloaded, but ZIP/XML is not readable")
    return target


def search_url(query: str) -> str:
    return f"https://www.google.com/search?q={quote_plus(query)}"


def maps_search_url(query: str) -> str:
    return f"https://www.google.com/maps/search/{quote_plus(query)}"


def build_web_contact_plan(lead: Lead) -> str:
    name = lead.name.strip()
    city = lead.city.strip()
    address = lead.address.strip()
    direction = (lead.business_direction or lead.category_label or lead.category).strip()
    core = " ".join(part for part in [name, city] if part)
    with_address = " ".join(part for part in [name, address, city] if part)
    exact = f'"{name}" {city}'.strip()
    direction_query = " ".join(part for part in [name, city, direction] if part)
    phone_words = "телефон OR phone OR контакти OR контакты"

    links = [
        ("Google точний телефон", search_url(f'{exact} {phone_words}')),
        ("Google назва + адреса", search_url(f'{with_address} телефон контакти')),
        ("Google Maps картка бізнесу", maps_search_url(with_address or core)),
        ("Сайт домен .ua", search_url(f'{exact} site:.ua')),
        ("Instagram", search_url(f'{exact} instagram')),
        ("Facebook", search_url(f'{exact} facebook')),
        ("TikTok", search_url(f'{exact} tiktok')),
        ("Telegram", search_url(f'{exact} telegram')),
        ("Prom.ua", search_url(f'{direction_query} site:prom.ua')),
        ("OLX", search_url(f'{direction_query} site:olx.ua')),
        ("Opendatabot", search_url(f'{exact} site:opendatabot.ua')),
        ("YouControl", search_url(f'{exact} site:youcontrol.com.ua')),
    ]

    lines = [
        "WEB-SEARCH v2",
        f"Лід: {name}",
        f"Місто/адреса: {' · '.join(part for part in [city, address] if part) or 'не вказано'}",
        "Ціль: знайти телефон, сайт, Instagram/Facebook, месенджер або сторінку з контактами.",
        "Порядок: Google Maps -> точний Google -> соцмережі -> Prom/OLX -> EDR-перевірка.",
    ]
    lines.extend(f"{label}: {url}" for label, url in links)
    lines.append("Після знахідки: внеси телефон/сайт/посилання і постав статус 'готовий до дзвінка'.")
    return "\n".join(lines)


def contact_link_icon(label: str) -> str:
    text = label.lower()
    if "maps" in text:
        return "map-pin"
    if "instagram" in text:
        return "camera"
    if "facebook" in text:
        return "share-2"
    if "telegram" in text:
        return "send"
    if "prom" in text or "olx" in text:
        return "shopping-bag"
    if "opendatabot" in text or "youcontrol" in text:
        return "landmark"
    if "сайт" in text or "домен" in text:
        return "globe-2"
    return "search"


def extract_contact_links(text: str) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    for line in (text or "").splitlines():
        match = re.search(r"^(?P<label>[^:]{2,80}):\s*(?P<url>https?://\S+)", line.strip())
        if not match:
            continue
        label = match.group("label").strip()
        links.append({"label": label, "url": match.group("url"), "icon": contact_link_icon(label)})
    return links


PROFILE_TEXT_HINTS = {
    "food": ("їжа", "еда", "cafe", "restaurant", "bar", "pub", "кафе", "ресторан", "fast_food", "bakery"),
    "beauty": ("краса", "beauty", "hairdresser", "salon", "салон", "перук", "космет"),
    "health": ("мед", "health", "clinic", "doctor", "dentist", "pharmacy", "стомат", "ветерин"),
    "retail": ("роздріб", "магаз", "shop", "florist", "clothes", "electronics", "furniture", "pet"),
    "service": ("сервіс", "service", "repair", "ремонт", "craft", "майстр", "авто"),
    "travel": ("туризм", "hotel", "hostel", "tourism", "апартамент", "готел"),
    "office": ("office", "офіс", "послуг", "lawyer", "accountant", "company", "agency", "estate"),
    "kids": ("дит", "school", "kindergarten", "школ", "садоч", "навч", "курси"),
    "auto": ("авто", "car", "tyres", "шини", "сто", "мийка", "car_repair", "car_wash"),
    "home": ("дім", "ремонт", "майстр", "hardware", "furniture", "plumber", "electrician", "builder", "interior"),
    "sport": ("спорт", "fitness", "dance", "sauna", "wellness", "басейн", "фітнес"),
    "events": ("івент", "event", "studio", "photographer", "printer", "advertising", "conference", "b2b"),
}


def lead_matches_profile(lead: Lead, profile: str) -> bool:
    if profile in {"", "all"}:
        return True
    text = f"{lead.category} {lead.category_label} {lead.business_direction} {lead.name}".lower()
    return any(hint in text for hint in PROFILE_TEXT_HINTS.get(profile, ()))


def prepare_web_contact_search(run: ParserRun) -> int:
    base = Lead.objects.filter(Q(phone="") | Q(website="") | Q(contact_url=""))
    city_token = run.city.split(",")[0].strip() if run.city else ""
    scoped = base.filter(city__icontains=city_token) if city_token else base
    if city_token and not scoped.exists():
        scoped = base
    if run.search_profile and run.search_profile != "all":
        profile_ids = [lead.pk for lead in scoped[:2000] if lead_matches_profile(lead, run.search_profile)]
        if profile_ids:
            scoped = scoped.filter(pk__in=profile_ids)
    leads = list(scoped.filter(phone="").order_by("-score", "-created_at")[: run.limit])
    if len(leads) < run.limit:
        leads.extend(
            list(scoped.exclude(phone="").order_by("-score", "-created_at")[: run.limit - len(leads)])
        )
    updated = 0
    for lead in leads:
        lead.contact_search = build_web_contact_plan(lead)
        if not lead.phone:
            lead.status = Lead.STATUS_FIND_CONTACT
        lead.save(update_fields=["contact_search", "status", "updated_at"])
        updated += 1
    return updated


SOCIAL_PLATFORM_HOSTS = {
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "t.me",
    "telegram.me",
    "prom.ua",
    "olx.ua",
    "linktr.ee",
    "taplink.cc",
}


def first_website_url(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    return value.split(";")[0].strip()


def host_without_www(value: str) -> str:
    parsed = urlparse(value if "://" in value else f"https://{value}")
    return parsed.netloc.lower().removeprefix("www.")


def fetch_site_html(url: str, timeout: int = 7) -> tuple[str, int, str, str]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; UALeadCRM/1.0; +https://localhost)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "uk,en;q=0.8",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        status = getattr(response, "status", response.getcode())
        content_type = response.headers.get("Content-Type", "")
        raw = response.read(180_000)
        charset_match = re.search(r"charset=([\w-]+)", content_type, flags=re.IGNORECASE)
        charset = charset_match.group(1) if charset_match else "utf-8"
        return response.geturl(), status, raw.decode(charset, errors="ignore"), content_type


def audit_website_value(raw_website: str) -> dict[str, str | int]:
    raw = first_website_url(raw_website)
    if not raw:
        return {
            "status": Lead.WEBSITE_AUDIT_NO_SITE,
            "score": 0,
            "summary": "Сайту немає: найпростіший привід запропонувати сайт-візитку, меню/послуги, кнопки дзвінка і заявки.",
        }

    host = host_without_www(raw)
    if any(host == platform or host.endswith(f".{platform}") for platform in SOCIAL_PLATFORM_HOSTS):
        return {
            "status": Lead.WEBSITE_AUDIT_WEAK,
            "score": 45,
            "summary": "Замість власного сайту використовується соцмережа або маркетплейс. Пітч: власний домен, SEO, швидка заявка, кнопки месенджерів.",
        }

    candidates = [raw] if "://" in raw else [f"https://{raw}", f"http://{raw}"]
    last_error = ""
    for url in candidates:
        try:
            final_url, http_status, html, content_type = fetch_site_html(url)
            if http_status >= 400:
                last_error = f"HTTP {http_status}"
                continue
            text = html.lower()
            score = 25
            reasons: list[str] = []
            if final_url.startswith("https://"):
                score += 15
            else:
                reasons.append("немає HTTPS")
            if "viewport" in text and "width=device-width" in text:
                score += 15
            else:
                reasons.append("не видно адаптивної mobile-розмітки")
            has_contact = bool(
                re.search(r"(tel:|mailto:|viber|telegram|whatsapp|messenger)", text)
                or re.search(r"(\+?38)?\s?\(?0\d{2}\)?[\s\-.]?\d{3}[\s\-.]?\d{2}[\s\-.]?\d{2}", html)
            )
            if has_contact:
                score += 20
            else:
                reasons.append("контакт або кнопка дзвінка не помітні")
            has_action = any(
                word in text
                for word in (
                    "замов",
                    "запис",
                    "бронь",
                    "booking",
                    "appointment",
                    "order",
                    "contact",
                    "call",
                    "callback",
                    "звон",
                    "дзв",
                )
            )
            if has_action:
                score += 10
            else:
                reasons.append("немає явного CTA")
            title_match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.IGNORECASE | re.DOTALL)
            title = re.sub(r"\s+", " ", title_match.group(1)).strip() if title_match else ""
            if title:
                score += 10
            else:
                reasons.append("слабкий title")
            if any(token in text for token in ("application/ld+json", "og:title", "meta name=\"description\"")):
                score += 5
            else:
                reasons.append("немає базових SEO/meta-сигналів")
            if "text/html" not in content_type.lower() and "<html" not in text:
                score = min(score, 55)
                reasons.append("сторінка не схожа на повноцінний HTML-сайт")
            score = min(score, 100)
            if score >= 78 and len(reasons) <= 2:
                return {
                    "status": Lead.WEBSITE_AUDIT_OK,
                    "score": score,
                    "summary": "Сайт відкрився і має базові ознаки нормального сайту: HTTPS/mobile/контакти або CTA. Дзвінок краще вести через покращення конверсії.",
                }
            return {
                "status": Lead.WEBSITE_AUDIT_WEAK,
                "score": score,
                "summary": f"Слабке місце: {', '.join(reasons[:4])}. Пітч: швидший сучасний сайт з формою заявки, месенджерами і зрозумілим офером.",
            }
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
        except Exception as exc:
            last_error = str(exc)[:120]

    return {
        "status": Lead.WEBSITE_AUDIT_DOWN,
        "score": 0,
        "summary": f"Сайт не відкрився ({last_error or 'timeout'}). Сильний привід: бізнес втрачає заявки, потрібен робочий сайт або посадкова сторінка.",
    }


def prepare_site_audit(run: ParserRun) -> dict[str, int]:
    base = Lead.objects.all()
    city_token = run.city.split(",")[0].strip() if run.city else ""
    scoped = base.filter(city__icontains=city_token) if city_token else base
    if city_token and not scoped.exists():
        scoped = base
    if run.search_profile and run.search_profile != "all":
        profile_ids = [lead.pk for lead in scoped[:5000] if lead_matches_profile(lead, run.search_profile)]
        scoped = scoped.filter(pk__in=profile_ids) if profile_ids else scoped.none()

    candidates = list(scoped.order_by("website_checked_at", "-score", "-created_at")[: run.limit])
    total = len(candidates)
    counts = {"checked": 0, "problem": 0, "weak": 0, "down": 0, "no_site": 0, "ok": 0}
    if not candidates:
        return counts

    def save_audit(lead: Lead, result: dict[str, str | int]) -> None:
        lead.website_audit_status = str(result["status"])
        lead.website_audit_score = int(result["score"])
        lead.website_audit_summary = str(result["summary"])[:900]
        lead.website_checked_at = timezone.now()
        lead.save(update_fields=["website_audit_status", "website_audit_score", "website_audit_summary", "website_checked_at", "updated_at"])

    immediate = [lead for lead in candidates if not first_website_url(lead.website)]
    websites = [lead for lead in candidates if first_website_url(lead.website)]
    for lead in immediate:
        save_audit(lead, audit_website_value(""))
        counts["checked"] += 1
        counts["no_site"] += 1
        counts["problem"] += 1

    max_workers = min(14, max(4, len(websites)))
    if websites:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {executor.submit(audit_website_value, lead.website): lead for lead in websites}
            for future in as_completed(future_map):
                lead = future_map[future]
                result = future.result()
                save_audit(lead, result)
                status = str(result["status"])
                counts["checked"] += 1
                if status == Lead.WEBSITE_AUDIT_OK:
                    counts["ok"] += 1
                elif status == Lead.WEBSITE_AUDIT_DOWN:
                    counts["down"] += 1
                    counts["problem"] += 1
                else:
                    counts["weak"] += 1
                    counts["problem"] += 1
                if counts["checked"] == total or counts["checked"] % 10 == 0:
                    percent = min(92, 30 + int((counts["checked"] / max(total, 1)) * 60))
                    update_run(run, percent, f"Аудит сайтів {counts['checked']}/{total}: проблемних {counts['problem']}, не відкрились {counts['down']}")
    return counts


def execute_parser_run(run_id: int) -> None:
    run = ParserRun.objects.get(pk=run_id)
    try:
        if run.source == ParserRun.SOURCE_AUDIT:
            update_run(run, 12, "Відбираємо ліди для аудиту сайту", status=ParserRun.STATUS_RUNNING)
            update_run(run, 28, "Перевіряємо сайти: доступність, HTTPS, mobile, контакти і CTA")
            counts = prepare_site_audit(run)
            run.created = counts["problem"]
            run.updated = counts["checked"]
            run.duplicates = counts["down"]
            run.finished_at = timezone.now()
            run.heartbeat_at = timezone.now()
            run.status = ParserRun.STATUS_DONE
            run.progress = 100
            run.progress_message = (
                f"Аудит готовий: перевірено {counts['checked']}, "
                f"проблемних {counts['problem']}, не відкрились {counts['down']}, нормальних {counts['ok']}"
            )
            run.save()
            return

        if run.source == ParserRun.SOURCE_EDR:
            update_run(run, 10, "Шукаємо офіційний архів ФОП/EDR на data.gov.ua", status=ParserRun.STATUS_RUNNING)
            resource = get_fop_resource()
            update_run(run, 35, "Завантажуємо або оновлюємо архів ФОП", endpoint=resource.get("url", ""))
            target = ensure_fop_archive(resource, run)
            update_run(run, 65, "Читаємо ФОП і готуємо імпорт у CRM")
            parsed = leads_from_fop(target, run.city, run.limit)
            with transaction.atomic():
                created, updated, duplicates = import_leads(parsed)
                run.created = created
                run.updated = updated
                run.duplicates = duplicates
                run.finished_at = timezone.now()
                run.heartbeat_at = timezone.now()
                run.status = ParserRun.STATUS_DONE
                run.progress = 100
                run.progress_message = f"Готово: ФОП/EDR, нових {created}, оновлено {updated}, дублів {duplicates}"
                run.save()
            return

        if run.source == ParserRun.SOURCE_WEB:
            update_run(run, 20, "Відбираємо ліди без телефону, сайту або джерела контакту", status=ParserRun.STATUS_RUNNING)
            update_run(run, 45, "Генеруємо точні web-запити: Google, Maps, соцмережі, Prom/OLX, EDR")
            updated = prepare_web_contact_search(run)
            update_run(run, 80, f"Записуємо плани web-пошуку в CRM для {updated} лідів")
            run.created = 0
            run.updated = updated
            run.duplicates = 0
            run.finished_at = timezone.now()
            run.heartbeat_at = timezone.now()
            run.status = ParserRun.STATUS_DONE
            run.progress = 100
            run.progress_message = f"Готово: підготовлено {updated} планів web-пошуку"
            run.save()
            return

        if run.source == ParserRun.SOURCE_FULL:
            update_run(run, 8, "360° збір: стартуємо з нових бізнес-точок OSM", status=ParserRun.STATUS_RUNNING)
            if run.center_lat is not None and run.center_lon is not None:
                update_run(run, 12, "360°: використовуємо вибрану точку на карті")
            else:
                update_run(run, 12, "360°: шукаємо координати міста і готуємо плитки")
            update_run(run, 18, "360°: збираємо нові точки, дублі будуть об'єднані")

            def full_progress_callback(attempt: int, total: int, endpoint: str, radius: float) -> None:
                percent = min(58, 18 + int((attempt / max(total, 1)) * 40))
                short_endpoint = endpoint.replace("https://", "").replace("/api/interpreter", "")
                update_run(
                    run,
                    percent,
                    f"360° OSM {attempt}/{total}: {SEARCH_PROFILE_LABELS.get(run.search_profile, 'Усі ніші')}, {short_endpoint}, радіус {radius:g} км",
                    endpoint=endpoint,
                    used_radius_km=radius,
                )

            parsed, meta = aggressive_leads_from_overpass(
                run.city,
                run.limit,
                run.radius_km,
                progress_callback=full_progress_callback,
                center_lat=run.center_lat,
                center_lon=run.center_lon,
                profile=run.search_profile,
            )
            update_run(
                run,
                62,
                f"360°: отримали {len(parsed)} точок. Чистимо дублі і оновлюємо CRM",
                endpoint=meta.get("endpoint", ""),
                used_radius_km=meta.get("radius_km"),
            )
            with transaction.atomic():
                created, osm_updated, duplicates = import_leads(parsed)
                run.created = created
                run.updated = osm_updated
                run.duplicates = duplicates
                run.save()
            update_run(
                run,
                76,
                f"360°: нових точок {created}, оновлено {osm_updated}, дублів {duplicates}. Готуємо web-плани",
                created=created,
                updated=osm_updated,
                duplicates=duplicates,
            )
            web_prepared = prepare_web_contact_search(run)
            run.updated = web_prepared
            run.finished_at = timezone.now()
            run.heartbeat_at = timezone.now()
            run.status = ParserRun.STATUS_DONE
            run.progress = 100
            if meta["fallback_used"]:
                run.error = (
                    "360 grid: "
                    f"endpoint={meta['endpoint']}, radius={meta['radius_km']} km, "
                    f"profile={meta.get('profile')}, cells={meta.get('cells')}, "
                    f"partial_errors={meta.get('partial_errors')}, osm_updated={osm_updated}"
                )
            run.progress_message = (
                f"360° готово: нових точок {created}, web-планів {web_prepared}, "
                f"оновлено точок {osm_updated}, дублів {duplicates}"
            )
            run.save()
            return

        if run.center_lat is not None and run.center_lon is not None:
            update_run(run, 10, "Используем выбранную точку на карте", status=ParserRun.STATUS_RUNNING)
        else:
            update_run(run, 10, "Готовим запрос и ищем координаты города", status=ParserRun.STATUS_RUNNING)
        update_run(run, 25, "Агрессивный режим: разбиваем город на плитки и собираем лиды частями")

        def progress_callback(attempt: int, total: int, endpoint: str, radius: float) -> None:
            percent = min(65, 25 + int((attempt / max(total, 1)) * 35))
            short_endpoint = endpoint.replace("https://", "").replace("/api/interpreter", "")
            update_run(
                run,
                percent,
                f"Плитковий збір {attempt}/{total}: {SEARCH_PROFILE_LABELS.get(run.search_profile, 'Усі ніші')}, {short_endpoint}, радіус {radius:g} км",
                endpoint=endpoint,
                used_radius_km=radius,
            )

        parsed, meta = aggressive_leads_from_overpass(
            run.city,
            run.limit,
            run.radius_km,
            progress_callback=progress_callback,
            center_lat=run.center_lat,
            center_lon=run.center_lon,
            profile=run.search_profile,
        )
        update_run(
            run,
            70,
            f"Получили {len(parsed)} объектов. Проверяем дубли и обновляем базу",
            endpoint=meta.get("endpoint", ""),
            used_radius_km=meta.get("radius_km"),
        )
        with transaction.atomic():
            created, updated, duplicates = import_leads(parsed)
            run.created = created
            run.updated = updated
            run.duplicates = duplicates
            run.finished_at = timezone.now()
            run.heartbeat_at = timezone.now()
            run.status = ParserRun.STATUS_DONE
            run.progress = 100
            if meta["fallback_used"]:
                run.error = (
                    "Aggressive grid: "
                    f"endpoint={meta['endpoint']}, radius={meta['radius_km']} km, "
                    f"profile={meta.get('profile')}, cells={meta.get('cells')}, partial_errors={meta.get('partial_errors')}"
                )
                run.progress_message = (
                    f"Готово: {meta.get('profile_label')}, плитки {meta.get('cells')}, новых {created}, обновлено {updated}, дублей {duplicates}"
                )
            else:
                run.progress_message = f"Готово: {meta.get('profile_label')}, новых {created}, обновлено {updated}, дублей {duplicates}"
            run.save()
    except OverpassUnavailable as exc:
        run.status = ParserRun.STATUS_FAILED
        run.error = str(exc)
        run.progress = 100
        run.heartbeat_at = timezone.now()
        run.progress_message = parser_error_hint(exc)
        run.finished_at = timezone.now()
        run.save()
    except Exception as exc:
        run.status = ParserRun.STATUS_FAILED
        run.error = str(exc)
        run.progress = 100
        run.heartbeat_at = timezone.now()
        run.progress_message = parser_error_hint(exc)
        run.finished_at = timezone.now()
        run.save()


def lead_list(request, page_mode: str = "leads"):
    mark_stale_parser_runs()
    leads = Lead.objects.all()
    q = request.GET.get("q", "").strip()
    mode = request.GET.get("mode", "").strip()
    if not mode:
        mode = "ready" if page_mode == "leads" else "all"
    status = request.GET.get("status", "").strip()
    priority = request.GET.get("priority", "").strip()
    city = request.GET.get("city", "").strip()
    website = request.GET.get("website", "").strip()
    website_audit = request.GET.get("website_audit", "").strip()
    if website_audit and website_audit not in dict(Lead.WEBSITE_AUDIT_CHOICES):
        website_audit = ""
    phone = request.GET.get("phone", "").strip()
    direction = request.GET.get("direction", "").strip()
    provider = request.GET.get("provider", "").strip()
    niche = request.GET.get("niche", "").strip()
    if niche not in SEARCH_PROFILE_LABELS or niche == "all":
        niche = ""
    sort = request.GET.get("sort", "-score").strip()
    highlight = request.GET.get("highlight", "").strip()
    page_size = min(max(int(request.GET.get("page_size") or 24), 12), 96)

    if q:
        leads = leads.filter(
            Q(name__icontains=q)
            | Q(phone__icontains=q)
            | Q(email__icontains=q)
            | Q(address__icontains=q)
            | Q(category__icontains=q)
            | Q(category_label__icontains=q)
            | Q(business_direction__icontains=q)
            | Q(social_links__icontains=q)
            | Q(messengers__icontains=q)
            | Q(brand__icontains=q)
            | Q(operator__icontains=q)
            | Q(notes__icontains=q)
        )
    if status:
        leads = leads.filter(status=status)
    if priority:
        leads = leads.filter(priority=priority)
    if city:
        leads = leads.filter(city__iexact=city)
    if website:
        leads = leads.filter(has_website=website)
    if website_audit:
        leads = leads.filter(website_audit_status=website_audit)
    if phone == "yes":
        leads = leads.exclude(phone="")
    elif phone == "no":
        leads = leads.filter(phone="")
    if direction:
        leads = leads.filter(business_direction=direction)
    if provider:
        leads = leads.filter(source=provider)
    if niche:
        niche_ids = [lead.pk for lead in leads[:10000] if lead_matches_profile(lead, niche)]
        leads = leads.filter(pk__in=niche_ids) if niche_ids else leads.none()
    if not status:
        if mode == "ready":
            leads = leads.filter(status=Lead.STATUS_READY_TO_CALL)
        elif mode == "contact":
            leads = leads.filter(Q(status=Lead.STATUS_FIND_CONTACT) | Q(phone=""))
        elif mode == "follow":
            leads = leads.filter(status__in=[Lead.STATUS_FOLLOW_UP, Lead.STATUS_NO_ANSWER])
        elif mode == "interest":
            leads = leads.filter(status=Lead.STATUS_INTERESTED)
        elif mode == "closed":
            leads = leads.filter(status__in=[Lead.STATUS_CLIENT, Lead.STATUS_REFUSED])
        elif mode == "audit":
            leads = leads.filter(
                website_audit_status__in=[
                    Lead.WEBSITE_AUDIT_WEAK,
                    Lead.WEBSITE_AUDIT_DOWN,
                    Lead.WEBSITE_AUDIT_NO_SITE,
                ]
            )

    filtered_leads = leads
    sort_options = {
        "-score": "-score",
        "created": "-created_at",
        "name": "name",
        "status": "status",
    }
    filtered_leads = filtered_leads.order_by(sort_options.get(sort, "-score"), "-created_at")
    paginator = Paginator(filtered_leads, page_size)
    page = paginator.get_page(request.GET.get("page"))
    first_lead = page.object_list[0] if page.object_list else None
    query_params = request.GET.copy()
    query_params.pop("page", None)
    page_query = query_params.urlencode()
    stats = {
        "total": Lead.objects.count(),
        "hot": Lead.objects.filter(priority="hot").count(),
        "need_contact": Lead.objects.filter(status=Lead.STATUS_FIND_CONTACT).count(),
        "ready": Lead.objects.filter(status=Lead.STATUS_READY_TO_CALL).count(),
        "audit": Lead.objects.filter(
            website_audit_status__in=[
                Lead.WEBSITE_AUDIT_WEAK,
                Lead.WEBSITE_AUDIT_DOWN,
                Lead.WEBSITE_AUDIT_NO_SITE,
            ]
        ).count(),
    }
    workflow = [
        {"label": "Знайти контакт", "status": Lead.STATUS_FIND_CONTACT, "icon": "search", "count": Lead.objects.filter(status=Lead.STATUS_FIND_CONTACT).count()},
        {"label": "Готові до дзвінка", "status": Lead.STATUS_READY_TO_CALL, "icon": "phone-call", "count": Lead.objects.filter(status=Lead.STATUS_READY_TO_CALL).count()},
        {"label": "Дожати пізніше", "status": Lead.STATUS_FOLLOW_UP, "icon": "calendar-clock", "count": Lead.objects.filter(status=Lead.STATUS_FOLLOW_UP).count()},
        {"label": "Є інтерес", "status": Lead.STATUS_INTERESTED, "icon": "sparkles", "count": Lead.objects.filter(status=Lead.STATUS_INTERESTED).count()},
        {"label": "Клієнти", "status": Lead.STATUS_CLIENT, "icon": "badge-check", "count": Lead.objects.filter(status=Lead.STATUS_CLIENT).count()},
    ]
    work_modes = [
        {
            "key": "ready",
            "label": "Готові до дзвінка",
            "hint": "Телефон є, дзвонимо зараз",
            "icon": "phone-call",
            "count": Lead.objects.filter(status=Lead.STATUS_READY_TO_CALL).count(),
        },
        {
            "key": "contact",
            "label": "Знайти контакт",
            "hint": "Добрати телефон або сайт",
            "icon": "search",
            "count": Lead.objects.filter(Q(status=Lead.STATUS_FIND_CONTACT) | Q(phone="")).count(),
        },
        {
            "key": "follow",
            "label": "Follow-up",
            "hint": "Передзвонити / дожати",
            "icon": "calendar-clock",
            "count": Lead.objects.filter(status__in=[Lead.STATUS_FOLLOW_UP, Lead.STATUS_NO_ANSWER]).count(),
        },
        {
            "key": "interest",
            "label": "Є інтерес",
            "hint": "Готувати пропозицію",
            "icon": "sparkles",
            "count": Lead.objects.filter(status=Lead.STATUS_INTERESTED).count(),
        },
        {
            "key": "closed",
            "label": "Закриті",
            "hint": "Клієнти та відмови",
            "icon": "badge-check",
            "count": Lead.objects.filter(status__in=[Lead.STATUS_CLIENT, Lead.STATUS_REFUSED]).count(),
        },
        {
            "key": "audit",
            "label": "Слабкі сайти",
            "hint": "Готовий привід для продажу",
            "icon": "shield-alert",
            "count": Lead.objects.filter(
                website_audit_status__in=[
                    Lead.WEBSITE_AUDIT_WEAK,
                    Lead.WEBSITE_AUDIT_DOWN,
                    Lead.WEBSITE_AUDIT_NO_SITE,
                ]
            ).count(),
        },
        {
            "key": "all",
            "label": "Усі ліди",
            "hint": "Повна база",
            "icon": "database",
            "count": Lead.objects.count(),
        },
    ]
    cities = Lead.objects.values("city").annotate(total=Count("id")).order_by("city")
    directions = Lead.objects.exclude(business_direction="").values("business_direction").annotate(total=Count("id")).order_by("business_direction")
    providers = Lead.objects.exclude(source="").values("source").annotate(total=Count("id")).order_by("source")
    runs = list(ParserRun.objects.all()[:5])
    for run in runs:
        run.profile_label = SEARCH_PROFILE_LABELS.get(run.search_profile, run.search_profile)
    map_leads = []
    for lead in filtered_leads.exclude(lat="").exclude(lon="")[:2000]:
        try:
            map_leads.append(
                {
                    "id": lead.pk,
                    "name": lead.name,
                    "score": lead.score,
                    "priority": lead.priority,
                    "status": lead.get_status_display(),
                    "category": lead.category,
                    "category_label": lead.category_label,
                    "business_direction": lead.business_direction,
                    "city": lead.city,
                    "address": lead.address,
                    "phone": lead.phone,
                    "website": lead.website,
                    "source": lead.source,
                    "url": reverse("leads:detail", args=[lead.pk]),
                    "lat": float(lead.lat),
                    "lon": float(lead.lon),
                }
            )
        except ValueError:
            continue

    return render(
        request,
        "leads/list.html",
        {
            "page": page,
            "stats": stats,
            "workflow": workflow,
            "work_modes": work_modes,
            "first_lead": first_lead,
            "runs": runs,
            "cities": cities,
            "status_choices": Lead.STATUS_CHOICES,
            "priority_choices": Lead.PRIORITY_CHOICES,
            "website_audit_choices": Lead.WEBSITE_AUDIT_CHOICES,
            "directions": directions,
            "providers": providers,
            "search_profiles": SEARCH_PROFILE_LABELS,
            "filters": {
                "q": q,
                "mode": mode,
                "status": status,
                "priority": priority,
                "city": city,
                "website": website,
                "website_audit": website_audit,
                "phone": phone,
                "direction": direction,
                "provider": provider,
                "niche": niche,
                "sort": sort,
                "page_size": page_size,
            },
            "page_query": page_query,
            "map_leads": map_leads,
            "map_count": len(map_leads),
            "highlight_parser": highlight == "parser",
            "page_mode": page_mode,
        },
    )


def launch_page(request):
    return lead_list(request, "launch")


def map_page(request):
    return lead_list(request, "map")


@require_POST
def run_parser(request):
    city = request.POST.get("city", "").strip()
    source = request.POST.get("source", ParserRun.SOURCE_OSM).strip()
    if source not in {ParserRun.SOURCE_OSM, ParserRun.SOURCE_EDR, ParserRun.SOURCE_WEB, ParserRun.SOURCE_FULL, ParserRun.SOURCE_AUDIT}:
        source = ParserRun.SOURCE_OSM
    search_profile = request.POST.get("search_profile", "all").strip()
    if search_profile not in SEARCH_PROFILE_LABELS:
        search_profile = "all"
    try:
        limit = min(max(int(request.POST.get("limit") or 1000), 1), 10000)
    except (TypeError, ValueError):
        limit = 1000
    try:
        radius_km = min(max(float(request.POST.get("radius_km") or 8), 0.5), 100)
    except (TypeError, ValueError):
        radius_km = 8
    center_lat_raw = request.POST.get("center_lat", "").strip()
    center_lon_raw = request.POST.get("center_lon", "").strip()
    try:
        center_lat = float(center_lat_raw) if center_lat_raw else None
        center_lon = float(center_lon_raw) if center_lon_raw else None
    except ValueError:
        center_lat = None
        center_lon = None
    if not city:
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"ok": False, "error": "Укажите город."}, status=400)
        messages.error(request, "Укажите город.")
        return redirect("leads:launch")

    run = ParserRun.objects.create(
        source=source,
        search_profile=search_profile,
        city=city,
        limit=limit,
        radius_km=radius_km,
        center_lat=center_lat,
        center_lon=center_lon,
        endpoint="",
        used_radius_km=None,
        status=ParserRun.STATUS_QUEUED,
        progress=3,
        heartbeat_at=timezone.now(),
        progress_message="Задача создана. Запускаем парсер",
    )
    thread = threading.Thread(target=execute_parser_run, args=(run.pk,), daemon=True)
    thread.start()
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "run_id": run.pk, "status_url": reverse("leads:run_status", args=[run.pk])})
    messages.success(request, "Парсер запущен в фоне. Обновите страницу через минуту.")
    return redirect("leads:launch")


def run_status(request, pk: int):
    try:
        mark_stale_parser_runs()
        run = ParserRun.objects.get(pk=pk)
    except ParserRun.DoesNotExist:
        return JsonResponse(
            {
                "id": pk,
                "status": ParserRun.STATUS_FAILED,
                "progress": 100,
                "message": "Запуск не найден. Обнови страницу и запусти парсер заново.",
                "created": 0,
                "updated": 0,
                "duplicates": 0,
                "error": "ParserRun does not exist",
                "hint": "Старый статус уже недоступен. Запусти новый сбор.",
                "source": ParserRun.SOURCE_OSM,
                "search_profile": "all",
                "search_profile_label": SEARCH_PROFILE_LABELS["all"],
            },
            status=404,
        )
    except DatabaseError as exc:
        return JsonResponse(
            {
                "id": pk,
                "status": ParserRun.STATUS_FAILED,
                "progress": 100,
                "message": "База ещё не готова после обновления. Выполни миграции и обнови страницу.",
                "created": 0,
                "updated": 0,
                "duplicates": 0,
                "error": str(exc),
                "hint": "Нужно применить миграции: python manage.py migrate.",
                "source": ParserRun.SOURCE_OSM,
                "search_profile": "all",
                "search_profile_label": SEARCH_PROFILE_LABELS["all"],
            },
            status=500,
        )
    return JsonResponse(
        {
            "id": run.pk,
            "status": run.status,
            "progress": run.progress,
            "message": run.progress_message,
            "created": run.created,
            "updated": run.updated,
            "duplicates": run.duplicates,
            "error": run.error,
            "hint": parser_error_hint(Exception(run.error)) if run.status == ParserRun.STATUS_FAILED and run.error else "",
            "city": run.city,
            "source": run.source,
            "search_profile": run.search_profile,
            "search_profile_label": SEARCH_PROFILE_LABELS.get(run.search_profile, SEARCH_PROFILE_LABELS["all"]),
            "limit": run.limit,
            "radius_km": run.radius_km,
            "center_lat": run.center_lat,
            "center_lon": run.center_lon,
            "used_radius_km": run.used_radius_km,
            "endpoint": run.endpoint,
        }
    )


def lead_detail(request, pk: int):
    lead = get_object_or_404(Lead, pk=pk)
    ids = list(Lead.objects.order_by("-score", "-created_at").values_list("id", flat=True))
    pos = ids.index(lead.id) if lead.id in ids else 0
    prev_id = ids[pos - 1] if pos > 0 else None
    next_id = ids[pos + 1] if pos + 1 < len(ids) else None
    return render(
        request,
        "leads/detail.html",
        {
            "lead": lead,
            "status_choices": Lead.STATUS_CHOICES,
            "contact_links": extract_contact_links(lead.contact_search),
            "prev_id": prev_id,
            "next_id": next_id,
            "position": pos + 1,
            "total": len(ids),
        },
    )


@require_POST
def update_lead(request, pk: int):
    lead = get_object_or_404(Lead, pk=pk)
    old_status = lead.status
    for field in ("status", "phone", "email", "website", "contact_url", "contact_search", "notes"):
        if field in request.POST:
            setattr(lead, field, request.POST.get(field, "").strip())
    if lead.status in {Lead.STATUS_CALLED, Lead.STATUS_INTERESTED, Lead.STATUS_FOLLOW_UP, Lead.STATUS_NO_ANSWER, Lead.STATUS_REFUSED, Lead.STATUS_CLIENT}:
        if old_status != lead.status:
            lead.last_contacted_at = timezone.now()
    if "next_follow_up_at" in request.POST:
        follow_up = request.POST.get("next_follow_up_at", "").strip()
        lead.next_follow_up_at = follow_up or None
    lead.has_website = "yes" if lead.website else ("no" if lead.has_website != "unknown" else "unknown")
    lead.save()
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse(
            {
                "ok": True,
                "id": lead.pk,
                "status": lead.status,
                "status_label": lead.get_status_display(),
                "status_icon": lead.status_icon,
                "has_phone": bool(lead.phone),
            }
        )
    messages.success(request, "Лид обновлён.")
    next_target = request.POST.get("go")
    return_to = request.POST.get("return_to", "").strip()
    if return_to.startswith("/"):
        return redirect(return_to)
    if next_target == "next":
        ids = list(Lead.objects.order_by("-score", "-created_at").values_list("id", flat=True))
        if lead.id in ids:
            pos = ids.index(lead.id)
            if pos + 1 < len(ids):
                return redirect("leads:detail", pk=ids[pos + 1])
    return redirect("leads:detail", pk=lead.pk)


@require_POST
def delete_lead(request, pk: int):
    lead = get_object_or_404(Lead, pk=pk)
    lead.delete()
    messages.success(request, "Лид удалён.")
    return redirect(reverse("leads:list"))
