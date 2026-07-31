from django.db import models
from django.utils import timezone


class Lead(models.Model):
    STATUS_NEW = "new"
    STATUS_FIND_CONTACT = "find_contact"
    STATUS_READY_TO_CALL = "ready_to_call"
    STATUS_CALLED = "called"
    STATUS_INTERESTED = "interested"
    STATUS_FOLLOW_UP = "follow_up"
    STATUS_NO_ANSWER = "no_answer"
    STATUS_REFUSED = "refused"
    STATUS_CLIENT = "client"

    STATUS_CHOICES = [
        (STATUS_NEW, "Новый"),
        (STATUS_FIND_CONTACT, "Найти контакт"),
        (STATUS_READY_TO_CALL, "Готов к звонку"),
        (STATUS_CALLED, "Позвонили"),
        (STATUS_INTERESTED, "Интерес"),
        (STATUS_FOLLOW_UP, "Дожать позже"),
        (STATUS_NO_ANSWER, "Не отвечает"),
        (STATUS_REFUSED, "Отказ"),
        (STATUS_CLIENT, "Клиент"),
    ]

    PRIORITY_CHOICES = [
        ("hot", "Горячий"),
        ("warm", "Тёплый"),
        ("cold", "Холодный"),
    ]

    WEBSITE_AUDIT_UNKNOWN = "unknown"
    WEBSITE_AUDIT_OK = "ok"
    WEBSITE_AUDIT_WEAK = "weak"
    WEBSITE_AUDIT_DOWN = "down"
    WEBSITE_AUDIT_NO_SITE = "no_site"

    WEBSITE_AUDIT_CHOICES = [
        (WEBSITE_AUDIT_UNKNOWN, "Аудит не робили"),
        (WEBSITE_AUDIT_OK, "Сайт нормальний"),
        (WEBSITE_AUDIT_WEAK, "Сайт слабкий"),
        (WEBSITE_AUDIT_DOWN, "Сайт не відкрився"),
        (WEBSITE_AUDIT_NO_SITE, "Сайту немає"),
    ]

    score = models.PositiveSmallIntegerField(default=0, db_index=True)
    priority = models.CharField(max_length=16, choices=PRIORITY_CHOICES, default="cold", db_index=True)
    name = models.CharField(max_length=255, db_index=True)
    category = models.CharField(max_length=120, blank=True, db_index=True)
    category_label = models.CharField(max_length=160, blank=True, db_index=True)
    business_direction = models.CharField(max_length=160, blank=True, db_index=True)
    city = models.CharField(max_length=120, blank=True, db_index=True)
    address = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=120, blank=True)
    email = models.EmailField(blank=True)
    website = models.URLField(blank=True)
    social_links = models.TextField(blank=True)
    messengers = models.TextField(blank=True)
    opening_hours = models.CharField(max_length=255, blank=True)
    brand = models.CharField(max_length=160, blank=True)
    operator = models.CharField(max_length=160, blank=True)
    has_website = models.CharField(max_length=16, blank=True, db_index=True)
    website_audit_status = models.CharField(max_length=16, choices=WEBSITE_AUDIT_CHOICES, default=WEBSITE_AUDIT_UNKNOWN, db_index=True)
    website_audit_score = models.PositiveSmallIntegerField(default=0, db_index=True)
    website_audit_summary = models.TextField(blank=True)
    website_checked_at = models.DateTimeField(null=True, blank=True)
    offer_angle = models.TextField(blank=True)
    source = models.CharField(max_length=120, blank=True)
    source_id = models.CharField(max_length=120, blank=True, db_index=True)
    fingerprint = models.CharField(max_length=320, unique=True, db_index=True)
    lat = models.CharField(max_length=40, blank=True)
    lon = models.CharField(max_length=40, blank=True)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_NEW, db_index=True)
    contact_search = models.TextField(blank=True)
    contact_url = models.URLField(blank=True)
    notes = models.TextField(blank=True)
    last_contacted_at = models.DateTimeField(null=True, blank=True)
    next_follow_up_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-score", "-created_at"]

    def __str__(self) -> str:
        return self.name

    @property
    def card_icon(self) -> str:
        text = f"{self.category} {self.category_label} {self.business_direction}".lower()
        icon_map = [
            (("cafe", "coffee", "tea"), "coffee"),
            (("restaurant", "fast_food", "bar", "pub", "bakery", "confectionery", "їжа", "еда"), "utensils"),
            (("beauty", "hairdresser", "cosmetics", "крас", "краса", "salon"), "scissors"),
            (("dentist", "clinic", "doctor", "pharmacy", "veterinary", "мед", "health"), "heart-pulse"),
            (("hotel", "hostel", "guest_house", "apartment", "tourism", "туризм"), "hotel"),
            (("car_repair", "car_wash", "car_parts", "tyres", "авто", "сто"), "car"),
            (("hardware", "doityourself", "plumber", "electrician", "carpenter", "builder", "interior", "garden_centre"), "house"),
            (("events_venue", "conference", "studio", "photographer", "advertising", "івент", "event"), "calendar-days"),
            (("bicycle", "computer", "mobile_phone", "service", "сервіс", "сервис"), "wrench"),
            (("fitness", "sports", "dance", "sauna", "спорт"), "dumbbell"),
            (("estate_agent", "lawyer", "accountant", "insurance", "office", "послуги", "услуги"), "briefcase"),
            (("craft", "tailor", "shoemaker", "plumber", "electrician", "майстри", "мастера"), "hammer"),
            (("shop", "retail", "florist", "clothes", "jewelry", "pet", "furniture", "роздріб", "магаз"), "shopping-bag"),
        ]
        for needles, icon in icon_map:
            if any(needle in text for needle in needles):
                return icon
        return "store"

    @property
    def card_tone(self) -> str:
        text = f"{self.category} {self.business_direction}".lower()
        if any(value in text for value in ("cafe", "restaurant", "bar", "pub", "bakery", "їжа", "еда")):
            return "food"
        if any(value in text for value in ("beauty", "hairdresser", "крас", "краса")):
            return "beauty"
        if any(value in text for value in ("clinic", "doctor", "dentist", "pharmacy", "мед")):
            return "health"
        if any(value in text for value in ("hotel", "hostel", "tourism", "туризм")):
            return "travel"
        if any(value in text for value in ("car_repair", "car_wash", "car_parts", "tyres", "авто", "сто")):
            return "auto"
        if any(value in text for value in ("hardware", "doityourself", "plumber", "electrician", "builder", "interior", "garden_centre")):
            return "home"
        if any(value in text for value in ("events_venue", "conference", "studio", "photographer", "advertising", "івент", "event")):
            return "events"
        if any(value in text for value in ("service", "repair", "сервіс", "сервис")):
            return "service"
        if any(value in text for value in ("office", "lawyer", "accountant", "послуги", "услуги")):
            return "office"
        if any(value in text for value in ("fitness", "sports", "dance", "спорт")):
            return "sport"
        return "retail"

    @property
    def status_icon(self) -> str:
        return {
            self.STATUS_NEW: "circle",
            self.STATUS_FIND_CONTACT: "search",
            self.STATUS_READY_TO_CALL: "phone-call",
            self.STATUS_CALLED: "phone-outgoing",
            self.STATUS_INTERESTED: "star",
            self.STATUS_FOLLOW_UP: "calendar-clock",
            self.STATUS_NO_ANSWER: "phone-off",
            self.STATUS_REFUSED: "circle-x",
            self.STATUS_CLIENT: "badge-check",
        }.get(self.status, "circle")

    @property
    def website_audit_icon(self) -> str:
        return {
            self.WEBSITE_AUDIT_OK: "shield-check",
            self.WEBSITE_AUDIT_WEAK: "shield-alert",
            self.WEBSITE_AUDIT_DOWN: "wifi-off",
            self.WEBSITE_AUDIT_NO_SITE: "globe-2",
            self.WEBSITE_AUDIT_UNKNOWN: "circle",
        }.get(self.website_audit_status, "circle")

    @property
    def website_audit_badge_class(self) -> str:
        return {
            self.WEBSITE_AUDIT_OK: "badge-good",
            self.WEBSITE_AUDIT_WEAK: "badge-warn",
            self.WEBSITE_AUDIT_DOWN: "badge-hot",
            self.WEBSITE_AUDIT_NO_SITE: "badge-hot",
            self.WEBSITE_AUDIT_UNKNOWN: "badge-muted",
        }.get(self.website_audit_status, "badge-muted")


class ParserRun(models.Model):
    SOURCE_OSM = "osm"
    SOURCE_EDR = "edr_fop"
    SOURCE_WEB = "web_search"
    SOURCE_FULL = "full_cycle"
    SOURCE_AUDIT = "site_audit"
    PROFILE_ALL = "all"
    STATUS_QUEUED = "queued"
    STATUS_RUNNING = "running"
    STATUS_DONE = "done"
    STATUS_FAILED = "failed"

    STATUS_CHOICES = [
        (STATUS_QUEUED, "В очереди"),
        (STATUS_RUNNING, "В работе"),
        (STATUS_DONE, "Готово"),
        (STATUS_FAILED, "Ошибка"),
    ]

    source = models.CharField(max_length=32, default=SOURCE_OSM)
    search_profile = models.CharField(max_length=32, default=PROFILE_ALL, db_index=True)
    city = models.CharField(max_length=120)
    limit = models.PositiveIntegerField(default=300)
    radius_km = models.FloatField(default=6)
    center_lat = models.FloatField(null=True, blank=True)
    center_lon = models.FloatField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_QUEUED, db_index=True)
    progress = models.PositiveSmallIntegerField(default=0)
    progress_message = models.CharField(max_length=255, blank=True, default="")
    endpoint = models.CharField(max_length=255, blank=True, default="")
    used_radius_km = models.FloatField(null=True, blank=True)
    created = models.PositiveIntegerField(default=0)
    updated = models.PositiveIntegerField(default=0)
    duplicates = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    started_at = models.DateTimeField(default=timezone.now)
    heartbeat_at = models.DateTimeField(null=True, blank=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]
