"""«Sevimli Go» ilovasidan ro'yxatdan o'tgan mijoz kassaga o'zi qo'shiladi.

Egasi (2026-12-26): «ilovadan ro'yxatdan o'tganda shtrix-kod avtomatik bo'lsin,
qo'lda ochib berish bo'lmaydi». Kassa mijozni shu serverdagi bazadan karta raqami
bo'yicha topadi, ilova esa kartani ERP'da ochardi — kassa uni tanimasdi.

Ish tartibi (qo'lda kiritiladigan kalit yo'q):
  1. ilova serveri raqamni SMS kod bilan tasdiqlaydi va bu yerga faqat bir martalik
     so'rov raqamini yuboradi: POST /api/v1/ilova/mijoz {"sorov": "..."};
  2. biz shu raqam bo'yicha ma'lumotni ILOVA SERVERINING O'ZIDAN olamiz
     (settings.ILOVA_URL, HTTPS). Begona odam yuborgan raqam u yerda topilmaydi —
     na mijoz yaratiladi, na ma'lumot qaytadi;
  3. telefon bizda bor bo'lsa — o'sha mijoz, kartasi va bali o'zgarmaydi; yo'q bo'lsa —
     ilova bergan karta raqami bilan yangi mijoz ochiladi (catalog/mijozlar.py).

Kassa dasturi o'zgarmaydi: u shtrix-kodni eskicha `customers?card=` bilan qidiradi.
"""

from __future__ import annotations

import logging
import re
import threading

import requests
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from catalog import mijozlar, telefon
from catalog.models import Customer
from config.work_locks import work_lock

from .auth import error

logger = logging.getLogger("api")

#: Ilova serverining javobini kutish (soniya)
KUTISH = 4
#: Bir jarayonda bir vaqtda shuncha so'rov: begona so'rovlar kassalarga kerakli
#: oqimlarni band qilib qo'ymasin (ortig'i darhol 503 — ilova keyin qayta yuboradi)
_joylar = threading.BoundedSemaphore(2)

_SOROV = re.compile(r"[0-9a-f]{48}")
_KARTA = re.compile(r"[!-~]{4,32}")


def _ilovadan_ol(sorov: str) -> dict | None:
    """So'rov ma'lumoti; ilova serveri bunday so'rovni bilmasa — None."""
    r = requests.get(f"{settings.ILOVA_URL}/api/kassa/sorov/{sorov}", timeout=KUTISH, allow_redirects=False)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    data = r.json()
    return data if isinstance(data, dict) else None


def _bizdagi(phone: str) -> Customer | None:
    """Shu telefondagi mijoz: avval kartasi bori, keyin bali va savdosi ko'pi."""
    bor = mijozlar.find_by_phone(phone)
    return max(bor, key=lambda c: (bool(c.discount_card), c.bonus_points, c.sales_amount, -c.pk)) if bor else None


def _javob(c: Customer | None) -> JsonResponse:
    if c is None:
        return JsonResponse({"customer": None})
    return JsonResponse({"customer": {
        "name": c.name, "card": c.discount_card, "bonus": c.bonus_points,
        "birthday": f"{c.birth_day:02d}.{c.birth_month:02d}" if c.birth_day and c.birth_month else "",
    }})


@csrf_exempt
@require_POST
def mijoz(request):
    from .views import body

    tana = body(request)
    sorov = str(tana.get("sorov") or "") if isinstance(tana, dict) else ""
    if not _SOROV.fullmatch(sorov):
        return error("So'rov noto'g'ri")
    if not settings.ILOVA_URL or not _joylar.acquire(blocking=False):
        return error("Hozir band, keyinroq urinib ko'ring", status=503)
    try:
        d = _ilovadan_ol(sorov)
    except (requests.RequestException, ValueError) as e:
        logger.warning("Ilova serveridan mijoz so'rovi olinmadi: %s", type(e).__name__)
        return error("Ilova serveri javob bermadi", status=502)
    finally:
        _joylar.release()
    if d is None:
        return error("So'rov topilmadi", status=404)

    phone = telefon.bitta(str(d.get("phone") or ""))
    name = " ".join(str(d.get("name") or "").split())[:120]
    card = str(d.get("card") or "").strip()
    if not phone:
        return error("Telefon raqami noto'g'ri")
    # Bitta raqam bir vaqtda ikki marta kelsa (ro'yxatdan o'tish + fon) — bitta mijoz
    with work_lock(f"ilova-mijoz:{phone}") as oldim:
        if not oldim:
            return error("Hozir band, keyinroq urinib ko'ring", status=503)
        c = _bizdagi(phone)
        # `create` yo'q — faqat qidirish (mijoz hali ro'yxatdan o'tmagan)
        if (c and c.discount_card) or not d.get("create"):
            return _javob(c)
        if len(name) < 2 or not _KARTA.fullmatch(card):
            return error("Ism yoki karta raqami noto'g'ri")
        try:
            c, _ = mijozlar.register(name, phone, card, birthday=str(d.get("birthday") or ""), cashier="Sevimli Go")
        except mijozlar.RegistrationError as e:
            return error(str(e), status=e.status)
    # MoySklad'ga yozish — kassada ro'yxatdan o'tganda bo'lgani kabi fon ishida (sales/healer.py)
    return _javob(c)
