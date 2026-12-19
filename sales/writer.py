"""
Chekni MoySklad'ga yozish.

Yo'l: **Отгрузка** (`demand`) + to'lov hujjatlari.
  naqd    → `cashin`     (Приходный ордер)
  naqdsiz → `paymentin`  (Входящий платёж)

Nega Отгрузка, Розничная продажа emas — chunki `retaildemand` uchun
MoySklad'da pullik «Точка продаж» opsiyasi kerak, sizning maqsadingiz esa
aynan o'sha to'lovdan qutulish edi.

---

Bu modulda uchta ehtiyot chorasi bor, uchalasi ham bir xil narsadan
qo'rqadi: **bitta savdo ikki marta yozilib qolishi.**

1. Har bir hujjatning `syncId` si bor va u bizning bazadagi `local_uuid`.
   Bir xil `syncId` bilan ikkinchi hujjat yaratilmaydi.

2. Natijasi noma'lum bo'lgan xatolarda (tarmoq uzildi, timeout, 5xx)
   darhol qayta yubormaymiz — avval `syncId` bo'yicha qidiramiz.
   Balki hujjat yozilgan, javob yo'lda yo'qolgan.

3. Yozilgandan keyin hujjat summasi tekshiriladi. MoySklad hisoblagan
   summa bizning summamizga teng bo'lmasa — chek `stuck` holatiga o'tadi
   va panelda ko'rinadi. Jimgina noto'g'ri raqam qolgandan ko'ra,
   ko'rinadigan xato yaxshi.

---

JONLI HISOBDA TASDIQLANGAN (2026-09): Отгрузка + kirim, Возврат + chiqim —
hammasi yoziladi. Ikki narsa jonli hisobda aniqlandi va tuzatildi:

  - `moment` MoySklad hisobining zonasida (Moskva) bo'lishi kerak, aks
    holda hujjat kelajakka tushib qoldiq kamaymaydi (`ms_moment`);
  - `cashout`/`paymentout` uchun xarajat moddasi (`expenseItem`) MAJBURIY
    (`_expense_item_id`).

Bundan keyin hisob sozlamasi o'zgarib biror hujjat rad etilsa, buni
`sales/selftest.py` (MoySklad o'z-o'zini tekshirish) haqiqiy chek
tiqilishidan oldin ko'rsatadi.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.utils import timezone

from moysklad.client import BASE_URL, MoySkladClient, MoySkladError

from .models import Payment, Sale

logger = logging.getLogger(__name__)

#: Sinov (selftest) hujjatlarining eski nom prefiksi. MoySklad shu nomni
#: «davom ettirib» haqiqiy chekka berishi mumkin — shunday nomlar oddiy
#: raqamga almashtiriladi (healer ham, writer ham).
TEST_NAME_PREFIX = "SINOV"


def _is_test_name(name: str) -> bool:
    return str(name or "").strip().upper().startswith(TEST_NAME_PREFIX)


def _is_name_taken(e: MoySkladError) -> bool:
    """MoySklad 412, kod 3006, parametr 'name' — «нарушено ограничение
    уникальности параметра 'name'»: bu nom shu hujjat turida allaqachon bor."""
    if e.status != 412:
        return False
    for err in getattr(e, "errors", None) or []:
        if err.get("code") == 3006 and err.get("parameter") == "name":
            return True
    return "'name'" in str(e)


def _last_plain_number(kind: str) -> int | None:
    """Shu turdagi cheklar ichida eng katta raqamli nom (faqat raqamdan
    iborat). Uzunroq satr = kattaroq raqam, teng uzunlikda alifbo tartibi."""
    from django.db.models.functions import Length

    row = (
        Sale.objects.filter(kind=kind, receipt_number__regex=r"^[0-9]+$")
        .order_by(Length("receipt_number").desc(), "-receipt_number")
        .values_list("receipt_number", flat=True)
        .first()
    )
    return int(row) if row else None


class WriteError(Exception):
    """Chekni yozib bo'lmadi. Xabar panelda ko'rinadi."""


class SumMismatch(WriteError):
    """MoySklad hisoblagan summa bizniki bilan teng emas — odam ko'rishi kerak."""


#: Bunday xatoli chek avtomatik qayta yuborilmaydi (sinov o'tganda ham).
#: Belgi `sync_error` boshida turadi — yangi maydon/migratsiya kerak emas.
REVIEW_PREFIX = "Menejer tekshirsin:"


class ReturnMismatch(WriteError):
    """Qaytarish asl Отгрузка'ga mos kelmadi (MoySklad 412, kod 3007).

    Masalan, tovar MoySklad'da avvalroq qaytarilgan yoki Отгрузка keyin
    tahrirlangan. Qayta urinish natijani o'zgartirmaydi — har soat bir xil
    xato bilan MoySklad'ni bezovta qilmaslik uchun chek darhol to'xtatiladi
    va odam ko'radi (2026-12-19, «Qaytarish #2», LACTEL sut).
    """


def _is_return_mismatch(e: BaseException | None) -> bool:
    """MoySklad: «позиция ... не соответствует какой-либо позиции продажи»."""
    if not isinstance(e, MoySkladError) or e.status != 412:
        return False
    if 3007 not in (e.codes or []):
        return False
    return "соответствует" in str(e)


#: Bog'langan qaytarishda asl narx olinganda qator summasi shuncha tiyingacha
#: (1 so'm) farq qilishi mumkin — bu faqat tiyin bo'laklarini yaxlitlash.
RETURN_PRICE_TOLERANCE = 100


def _href_id(ref: dict | None) -> str:
    href = ((ref or {}).get("meta") or {}).get("href") or ""
    return href.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def _qty(value) -> Decimal:
    return Decimal(str(value or 0)).normalize()


def position_price(amount: int, quantity: Decimal) -> float:
    """Keep fractional tiyin: rounding the unit price changes the line total.

    Remap defines price as Float in minor currency units. Use Decimal for
    division and verify the JSON number still reproduces the receipt line.
    The returned document total is checked separately, without a tolerance.
    """
    price = float(Decimal(amount) / quantity)
    actual = (Decimal(str(price)) * quantity).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if actual != amount:
        raise WriteError("Qator narxini aniq yuborib bo'lmadi; summa o'zgartirilmadi")
    return price


def receipt_description(sale) -> str:
    """MoySklad hujjati izohida faqat kassa nomi yoziladi."""
    return sale.shift.register.name.strip()[:500]


def meta(entity_type: str, ms_id) -> dict:
    """MoySklad havolasi. Hamma bog'lanish shu ko'rinishda bo'ladi."""
    return {
        "meta": {
            "href": f"{BASE_URL}/entity/{entity_type}/{ms_id}",
            "type": entity_type,
            "mediaType": "application/json",
        }
    }


def ms_moment(dt: datetime) -> str:
    """MoySklad uchun vaqt: 2026-08-31 21:39:00.

    MUHIM — nega mahalliy (Toshkent) vaqt EMAS:

    MoySklad kelgan vaqtni O'Z HISOBINING vaqt zonasida tushunadi, bizning
    zonamizda emas. Hisob Moskva (UTC+3) da bo'lsa va biz Toshkent (UTC+5)
    vaqtini yuborsak — hujjat 2 soat KELAJAKKA tushadi. MoySklad esa
    «hozirgi qoldiq»ni hisoblaganda kelajakdagi hujjatlarni QO'SHMAYDI.
    Natija: Отгрузка ro'yxatda ko'rinadi, lekin ostatka kamaymaydi —
    ombor hisobi yolg'on bo'lib qoladi.

    Shuning uchun vaqtni MoySklad hisobining zonasiga o'giramiz. Zona
    MOYSKLAD_TZ sozlamasida (Railway muhit o'zgaruvchisi) — hisob zonasi
    o'zgarsa, kodni emas, o'sha sozlamani almashtirish kifoya.
    """
    from zoneinfo import ZoneInfo

    # Naive vaqt kelib qolsa (eski yozuv) — avval mahalliy deb qaraymiz,
    # aks holda astimezone() xato beradi.
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt.astimezone(ZoneInfo(settings.MOYSKLAD_TZ)).strftime("%Y-%m-%d %H:%M:%S")


def allocate(reduction: int, amounts: list[int]) -> list[int]:
    """`reduction` ni qatorlarga ulushiga qarab taqsimlaydi.

    Qoldiq oxirgi qatorga tushadi, shuning uchun yig'indi **aniq** to'g'ri
    chiqadi. Yaxlitlash tufayli bir tiyin yo'qolishi mumkin emas.

    Hech bir qatorga o'z summasidan KO'P chegirma tushmaydi (2026-11-07):
    chek deyarli to'liq ball bilan to'langanda (56 757 ball + 0,82 naqd)
    yaxlitlash qoldig'i (5 tiyin) oxirgi 1 000 so'mlik qatorga sig'masdi —
    narx −3 tiyin chiqib, MoySklad 412 «price не может быть отрицательным»
    bilan rad etardi. Endi oxirgi qatorga sig'magan qoldiq oldingi
    qatorlarga o'tadi; sig'gan holatda natija avvalgidek.
    """
    if reduction <= 0 or not amounts:
        return [0] * len(amounts)

    total = sum(amounts)
    if total <= 0:
        return [0] * len(amounts)

    out = [amount * reduction // total for amount in amounts]
    rest = reduction - sum(out)
    for i in range(len(out) - 1, -1, -1):
        if rest <= 0:
            break
        take = min(rest, max(amounts[i] - out[i], 0))
        out[i] += take
        rest -= take
    # Chegirma chek summasidan katta bo'lsagina (bunday chek bo'lmasligi
    # kerak) qoldiq avvalgidek oxirgi qatorga — summa baribir aniq qoladi
    out[-1] += rest
    return out


class SaleWriter:
    """Bitta chekni MoySklad'ga yozadi."""

    def __init__(
        self,
        client: MoySkladClient,
        *,
        dry_run: bool = False,
        applicable: bool | None = None,
        name_prefix: str = "",
        description_prefix: str = "",
    ):
        self.client = client
        self.dry_run = dry_run
        self.payloads: list[tuple[str, dict]] = []  # dry-run uchun
        # SINOV rejimi (sales/selftest.py): hujjatlar «проведён» QILINMAYDI
        # (applicable=False — qoldiq va pulga tegmaydi) va nomi
        # «SINOV-…» bo'ladi (MoySklad'ning avtomatik raqamlarini
        # sarflamaydi, ro'yxatda darrov tanilyadi). Haqiqiy yozuvda
        # ikkalasi ham None/bo'sh — hech narsa o'zgarmaydi.
        self.applicable = applicable
        self.name_prefix = name_prefix
        # Sinov hujjatlarini NOM bilan emas, IZOH (description) bilan
        # belgilaymiz (2026-09-17): MoySklad keyingi hujjat raqamini «oxirgi
        # hujjat nomi + 1» deb hisoblaydi — «SINOV-490acbcb» dan keyingi
        # haqiqiy chek «SINOV-490acbcb1» bo'lib qolgan edi. Nomsiz sinov
        # hujjatini MoySklad o'zi raqamlaydi, u darhol o'chiriladi.
        self.description_prefix = description_prefix

    # ------------------------------------------------------------ asosiy

    def send(self, sale: Sale) -> dict:
        """Chekni to'liq yozadi: Отгрузка + to'lovlar + ball.

        Xato bo'lsa `WriteError` ko'taradi. Yozilgan qismlar bazada
        belgilanadi, shuning uchun keyingi urinish ularni takrorlamaydi.
        """
        if sale.kind == Sale.RETURN:
            return self._send_return(sale)

        demand = self._write_demand(sale)
        self._check_sum(sale, demand)

        for payment in sale.payments.select_related("method"):
            self._write_payment(sale, payment, demand)

        # BALL MoySklad'ga YOZILMAYDI. MoySklad bonus dasturi faqat o'z
        # kassa ilovasidagi roznitsa savdosida ishlaydi — Отгрузка yo'lida
        # emas (MoySklad rasmiy javobi, 2026-09). Ilgari bu yerda
        # `bonustransaction` yozardik; u har doim rad etilib, butun savdoni
        # STUCK qilardi. Endi ballni FAQAT o'zimiz (SEVIMLI BONUS,
        # server bazasi) yuritamiz. Bu chaqiruv ataylab olib tashlandi.
        return demand

    def _send_return(self, sale: Sale) -> dict:
        """Qaytarishni yozadi: Возврат (salesreturn) + pulni qaytarish.

        Savdo teskarisiga: Отгрузка o'rniga Возврат, kirim o'rniga chiqim.
        Naqd qaytarilsa — Расходный ордер (cashout), kartaga qaytarilsa —
        Исходящий платёж (paymentout).

        Iloji bo'lsa asl Отгрузка'ga bog'lanadi — shunda MoySklad'da
        «qaysi savdodan qaytdi» ko'rinib turadi. Bog'lanmasa ham yoziladi:
        eski chek MoySklad'ga hali yetib bormagan bo'lishi mumkin.

        UNKNOWN: qaytarishda ball qaytarilishi hali qo'shilmagan. Sabab —
        buni to'g'ri qilish uchun asl savdoning ball tranzaksiyasi kerak,
        va MoySklad Kassa'ning aynan xatti-harakati tasdiqlanmagan. Hozircha
        qaytarishda ballga tegilmaydi.
        """
        salesreturn = self._write_salesreturn(sale)
        self._check_sum(sale, salesreturn)

        # Asl narx bilan yozilgan Возврат summasi qaytarilgan puldan tiyin
        # bo'lagiga kam bo'lishi mumkin: bog'lanadigan summa hujjatdan oshmasin.
        doc_sum = salesreturn.get("sum")
        left = doc_sum if isinstance(doc_sum, int) and doc_sum < sale.net_total else None
        for payment in sale.payments.select_related("method"):
            linked = None
            if left is not None:
                linked = max(0, min(payment.amount, left))
                left -= linked
            self._write_refund(sale, payment, salesreturn, linked_sum=linked)
        return salesreturn

    def _save_doc_ref(self, sale: Sale, doc: dict) -> None:
        """MoySklad hujjat ID'si va u bergan raqamni («1163») saqlaydi.

        MUHIM (2026-09-16): `receipt_number` bazada unique (savdo va
        qaytarish ALOHIDA: Отгрузка 12 va Возврат 12 bir-biriga xalaqit
        bermaydi). MoySklad bir xil turdagi ikki hujjatga bir xil raqam
        bersa (raqamlash qayta boshlangan, qo'lda o'zgartirilgan), ilgari
        IntegrityError butun yuborish siklini yiqitib navbatni to'xtatardi.
        Endi (egasining talabi: «chek navbatda turib qolmasin, keyingi
        raqamni olib ketsin»):
          1) bazada bo'sh turgan KEYINGI raqam topiladi (1162 band → 1163),
          2) MoySklad'dagi hujjat shu raqamga qayta nomlanadi (PUT name),
          3) chek shu raqam bilan saqlanadi.
        Qayta nomlab bo'lmasa — hujjat baribir yozilgan: ms_demand_id
        saqlanadi, raqam bo'sh qoladi, sikl davom etadi.
        """
        from django.db import IntegrityError, transaction

        sale.ms_demand_id = doc["id"]
        name = str(doc.get("name") or "").strip()[:40]
        if name and not self.name_prefix and _is_test_name(name):
            # MoySklad haqiqiy chekka sinov nomini «davom ettirib» berdi
            # (SINOV-…1). Darhol oddiy raqamga o'tkazamiz.
            fixed = self.rename_to_plain_number(sale, doc, name)
            if fixed:
                name = fixed
        if name:
            sale.receipt_number = name
            try:
                with transaction.atomic():
                    sale.save(update_fields=["ms_demand_id", "receipt_number"])
                return
            except IntegrityError:
                logger.warning(
                    "MoySklad raqami takrorlangan: %s allaqachon boshqa chekda "
                    "(chek #%s, syncId=%s) — keyingi raqam beriladi",
                    name, sale.pk, sale.local_uuid,
                )
            renamed = self._rename_to_next_number(sale, doc, name)
            if renamed:
                sale.receipt_number = renamed
                try:
                    with transaction.atomic():
                        sale.save(update_fields=["ms_demand_id", "receipt_number"])
                    return
                except IntegrityError:  # bir vaqtda ikki chek — juda kam
                    logger.warning("Keyingi raqam ham band: %s (chek #%s)", renamed, sale.pk)
            sale.receipt_number = None
        sale.save(update_fields=["ms_demand_id", "receipt_number"])

    def rename_to_plain_number(self, sale: Sale, doc: dict, name: str) -> str | None:
        """Chekka oddiy (raqamli) nom beradi: bazadagi shu turdagi eng katta
        raqam + 1 (1174 → 1175). MoySklad'dagi hujjat PUT bilan qayta
        nomlanadi. Raqamli chek umuman bo'lmasa — None (nom o'zgarmaydi)."""
        last = _last_plain_number(sale.kind)
        if last is None:
            return None
        entity = "salesreturn" if sale.kind == Sale.RETURN else "demand"
        n = last
        # MoySklad'da nom har hujjat turi ichida UNIQUE (412, kod 3006):
        # bizning bazada yo'q raqam MoySklad'da band bo'lishi mumkin
        # (eski hujjatlar) — unda keyingisini sinaymiz.
        for _ in range(60):
            n += 1
            candidate = str(n)
            if Sale.objects.filter(kind=sale.kind, receipt_number=candidate).exists():
                continue
            try:
                self.client.put(f"entity/{entity}/{doc['id']}", {"name": candidate})
            except MoySkladError as e:
                if _is_name_taken(e):
                    continue
                logger.warning(
                    "Sinov nomli chekni qayta nomlab bo'lmadi (%s → %s, chek #%s): %s",
                    name, candidate, sale.pk, e,
                )
                return None
            logger.warning("Chek #%s: MoySklad sinov nomini berdi (%s) → %s", sale.pk, name, candidate)
            doc["name"] = candidate
            return candidate
        logger.warning("Chek #%s: bo'sh raqam topilmadi (%s dan keyin 60 ta band)", sale.pk, last)
        return None

    def _rename_to_next_number(self, sale: Sale, doc: dict, name: str) -> str | None:
        """Band raqam o'rniga bazada bo'sh turgan keyingi raqamni topib,
        MoySklad'dagi hujjatni shunga qayta nomlaydi. Prefiks va nol
        to'ldirish saqlanadi («ОТ-0208» → «ОТ-0209», «1162» → «1163»).
        Muvaffaqiyatda yangi nomni, aks holda None qaytaradi."""
        import re

        m = re.search(r"(\d+)$", name)
        if not m:
            return None
        prefix, digits = name[: m.start()], m.group(1)
        n = int(digits)
        entity = "salesreturn" if sale.kind == Sale.RETURN else "demand"
        for _ in range(60):
            n += 1
            candidate = f"{prefix}{str(n).zfill(len(digits))}"
            if Sale.objects.filter(kind=sale.kind, receipt_number=candidate).exists():
                continue
            try:
                self.client.put(f"entity/{entity}/{doc['id']}", {"name": candidate})
            except MoySkladError as e:
                if _is_name_taken(e):      # MoySklad'da band — keyingisi
                    continue
                logger.warning(
                    "MoySklad hujjatini qayta nomlab bo'lmadi (%s → %s, chek #%s): %s",
                    name, candidate, sale.pk, e,
                )
                return None
            logger.info("Chek #%s: MoySklad raqami %s → %s", sale.pk, name, candidate)
            doc["name"] = candidate
            return candidate
        return None

    def _write_salesreturn(self, sale: Sale) -> dict:
        if sale.ms_demand_id:
            return self._fetch("salesreturn", sale.local_uuid) or {
                "id": str(sale.ms_demand_id)
            }

        payload = self._salesreturn_payload(sale)
        try:
            doc = self._ensure("salesreturn", sale.local_uuid, payload)
        except WriteError as e:
            if _is_return_mismatch(e.__cause__):
                raise ReturnMismatch(self._return_mismatch_text(sale, e.__cause__)) from e
            raise
        if self.dry_run:
            return doc

        # ms_demand_id maydonini qayta ishlatamiz — u shunchaki «shu chekning
        # MoySklad'dagi hujjati». Qaytarish uchun salesreturn ID'sini saqlaydi.
        self._save_doc_ref(sale, doc)
        return doc

    def _salesreturn_payload(self, sale: Sale) -> dict:
        # Возврат Отгрузка bilan bir xil qatordan iborat — kod takrorlanmasin
        payload = self._demand_payload(sale)

        # Asl savdoga bog'lanish (agar u MoySklad'ga yozilgan bo'lsa)
        if sale.origin_id and sale.origin and sale.origin.ms_demand_id:
            payload["demand"] = meta("demand", sale.origin.ms_demand_id)
            if not self.dry_run:
                self._use_origin_prices(sale, payload)

        return payload

    def _use_origin_prices(self, sale: Sale, payload: dict) -> None:
        """Bog'langan qaytarishda narxni asl Отгрузка qatoridan oladi.

        MoySklad bog'langan Возврат qatorini asl Отгрузка qatoriga tovar va
        NARX bo'yicha solishtiradi. Bizning narx = qaytariladigan pul / miqdor;
        asl chekda ball yoki chegirma qatorlarga bo'lingan bo'lsa, yoki qisman
        qaytarishda, u asl narxdan tiyinning bir qismiga farq qiladi va
        MoySklad 412/3007 bilan rad etadi (2026-12-19, LACTEL sut).

        Faqat farq qator summasida RETURN_PRICE_TOLERANCE tiyindan oshmasa
        almashtiriladi; katta farq (boshqa narx) — o'zgarishsiz qoladi va
        MoySklad rad etsa, «Menejer tekshirsin» bilan to'xtaydi. Pul
        hujjatlari (chiqim) baribir haqiqiy qaytarilgan summa bilan yoziladi.
        """
        try:
            rows = (self.client.get(
                f"entity/demand/{sale.origin.ms_demand_id}/positions", limit=1000
            ) or {}).get("rows") or []
        except Exception as e:  # noqa: BLE001 — o'qilmasa avvalgidek yozamiz
            logger.warning("Asl Отгрузка qatorlari o'qilmadi (qaytarish #%s): %s", sale.number, e)
            return
        by_product: dict[str, list[Decimal]] = {}
        for row in rows:
            if row.get("discount") or row.get("price") is None:
                continue
            by_product.setdefault(_href_id(row.get("assortment")), []).append(
                Decimal(str(row["price"]))
            )
        for pos, item in zip(payload["positions"], sale.items.all()):
            prices = by_product.get(str(item.ms_product_id or ""))
            if not prices:
                continue
            qty = Decimal(str(pos["quantity"]))
            ours = Decimal(str(pos["price"]))
            best = min(prices, key=lambda p: abs(p - ours))
            if best == ours:
                continue
            new_sum = (best * qty).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            old_sum = (ours * qty).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            if abs(new_sum - old_sum) > RETURN_PRICE_TOLERANCE:
                logger.warning(
                    "Qaytarish #%s «%s»: asl narx %s, bizniki %s — farq katta, almashtirilmadi",
                    sale.number, item.name, best, ours,
                )
                continue
            logger.info(
                "Qaytarish #%s «%s»: narx asl Отгрузка'dagidek %s (bizniki %s)",
                sale.number, item.name, best, ours,
            )
            pos["price"] = float(best)

    def _return_mismatch_text(self, sale: Sale, error: MoySkladError) -> str:
        """Asl Отгрузка'ni o'qib (faqat o'qish), nima mos emasligini yozadi.

        Bu tekshiruv faqat MoySklad rad etgandan keyin ishlaydi — oddiy
        qaytarishlarga qo'shimcha so'rov qo'shilmaydi.
        """
        head = f"{REVIEW_PREFIX} qaytarish asl savdoga mos emas, avtomatik qayta yuborish to'xtatildi."
        try:
            details = self._diagnose_return(sale)
        except Exception as e:  # noqa: BLE001 — tashxis yiqilsa ham chek to'xtasin
            logger.warning("Qaytarish tashxisi o'qilmadi: %s", e)
            details = []
        if not details:
            details = [f"MoySklad javobi: {str(error)[:300]}"]
        return " ".join([head, *details])

    def _diagnose_return(self, sale: Sale) -> list[str]:
        origin = sale.origin if sale.origin_id else None
        if origin is None or not origin.ms_demand_id:
            return []
        demand_id = str(origin.ms_demand_id)
        demand = self.client.get(f"entity/demand/{demand_id}") or {}
        rows = (self.client.get(f"entity/demand/{demand_id}/positions", limit=1000) or {}).get("rows") or []
        sold: dict[str, Decimal] = {}
        sold_prices: dict[str, list] = {}
        for row in rows:
            key = _href_id(row.get("assortment"))
            sold[key] = sold.get(key, Decimal(0)) + _qty(row.get("quantity"))
            if row.get("price") is not None:
                sold_prices.setdefault(key, []).append(row.get("price"))

        returned: dict[str, Decimal] = {}
        others = []
        for ref in demand.get("returns") or []:
            rid = _href_id(ref)
            if not rid:
                continue
            doc = self.client.get(f"entity/salesreturn/{rid}") or {}
            if str(doc.get("syncId") or "") == str(sale.local_uuid):
                continue  # o'zimiz (bo'lishi mumkin emas, lekin sanamaymiz)
            others.append(doc.get("name") or rid[:8])
            prow = (self.client.get(f"entity/salesreturn/{rid}/positions", limit=1000) or {}).get("rows") or []
            for row in prow:
                key = _href_id(row.get("assortment"))
                returned[key] = returned.get(key, Decimal(0)) + _qty(row.get("quantity"))

        name = demand.get("name") or (origin.receipt_number or f"#{origin.number}")
        out = [f"Asl Отгрузка: {name}."]
        for item in sale.items.all():
            key = str(item.ms_product_id or "")
            qty = _qty(item.quantity)
            if key not in sold:
                out.append(f"«{item.name}» asl Отгрузка'da yo'q (hujjat keyin tahrirlangan bo'lishi mumkin).")
                continue
            left = sold[key] - returned.get(key, Decimal(0))
            if left < qty:
                out.append(
                    f"«{item.name}»: sotilgan {sold[key]}, MoySklad'da avval qaytarilgan "
                    f"{returned.get(key, Decimal(0))}, qolgani {max(left, Decimal(0))}, "
                    f"endi {qty} qaytarilmoqchi."
                )
            elif key in sold_prices:
                amount = item.total
                ours = position_price(amount, Decimal(item.quantity)) if Decimal(item.quantity) > 0 else None
                if ours is not None and all(Decimal(str(p)) != Decimal(str(ours)) for p in sold_prices[key]):
                    asl = ", ".join(str(p) for p in sold_prices[key][:3])
                    out.append(f"«{item.name}»: narx farq qiladi — asl Отгрузка'da {asl}, qaytarishda {ours} (tiyin).")
        if others:
            out.append("Shu Отгрузка'ga bog'langan qaytarishlar: " + ", ".join(others[:5]) + ".")
        if len(out) == 1:
            out.append("Tovar va miqdor yetarli ko'rinadi; narx farq qilishi mumkin.")
        return out

    def _write_refund(self, sale: Sale, payment: Payment, doc: dict,
                      linked_sum: int | None = None) -> None:
        """Pulni qaytaradi: naqd → cashout, karta → paymentout.

        `linked_sum` — Возврат'ga bog'lanadigan qism (odatda to'lovning o'zi;
        hujjat summasi kamroq bo'lsa, undan oshmaydi). Chiqim summasi
        har doim haqiqiy qaytarilgan pul."""
        if payment.ms_payment_id:
            return

        entity = "cashout" if payment.method.is_cash else "paymentout"
        sync_id = str(payment.local_uuid)

        payload = {
            "syncId": sync_id,
            "moment": ms_moment(sale.created_at),
            "sum": payment.amount,
            "organization": meta(
                "organization", sale.shift.register.organization_ms_id
            ),
            "agent": self._agent(sale),
            # Возврат'ni «to'langan» (pul qaytarilgan) qiladi
            "operations": [
                {
                    "meta": meta("salesreturn", doc["id"])["meta"],
                    "linkedSum": payment.amount if linked_sum is None else linked_sum,
                }
            ],
            "description": receipt_description(sale),
        }

        if not payment.method.is_cash and payment.method.ms_account_id:
            payload["organizationAccount"] = meta("account", payment.method.ms_account_id)

        # Xarajat moddasi (Статья расходов) — MAJBURIY. Jonli hisobda
        # tasdiqlandi (2026-09): usiz MoySklad 412 qaytaradi —
        # «поле 'expenseItem' не может быть пустым» — va qaytarish
        # cheki STUCK bo'lib qoladi. Расходный ордер uchun ham, Исходящий
        # платёж uchun ham qo'yamiz.
        payload["expenseItem"] = meta("expenseitem", self._expense_item_id())

        result = self._ensure(entity, sync_id, payload)
        if self.dry_run:
            return

        payment.ms_payment_id = result["id"]
        payment.save(update_fields=["ms_payment_id"])

    # ----------------------------------------------------------- Отгрузка

    def _write_demand(self, sale: Sale) -> dict:
        if sale.ms_demand_id:
            # Allaqachon yozilgan — qayta yubormaymiz
            return self._fetch("demand", sale.local_uuid) or {
                "id": str(sale.ms_demand_id)
            }

        payload = self._demand_payload(sale)
        doc = self._ensure("demand", sale.local_uuid, payload)
        if self.dry_run:
            return doc

        # MoySklad o'zining umumiy hujjatlar ketma-ketligidan haqiqiy
        # raqamni beradi (masalan, ОТ-0208). Kassa chekida aynan shu raqam
        # ko'rsatiladi; alohida SK-* raqam yasamaymiz.
        self._save_doc_ref(sale, doc)
        return doc

    def _demand_payload(self, sale: Sale) -> dict:
        register = sale.shift.register

        organization_id = register.organization_ms_id
        if not organization_id:
            raise WriteError(
                f"«{register.name}» uchun tashkilot ko'rsatilmagan. "
                "Panel → Kassalar → Sozlash → Hisob bo'limida tanlang."
            )
        warehouse_id = register.warehouse_ms_id
        if not warehouse_id:
            raise WriteError(
                f"«{register.name}» uchun ombor tanlanmagan. "
                "Panel → Kassalar → Sozlash → Tovarlar bo'limida tanlang."
            )

        items = list(sale.items.all())
        if not items:
            raise WriteError("Chek bo'sh")

        # Ball bilan to'langan qism qatorlarga taqsimlanadi, chunki
        # Отгрузка'da «ball» degan to'lov turi yo'q — bu chegirma kabi
        # ishlaydi. Haqiqiy pul hujjatlari faqat naqd va kartani qoplaydi.
        reductions = allocate(sale.points_spent * 100, [i.total for i in items])

        positions = []
        for item, cut in zip(items, reductions):
            amount = item.total - cut
            qty = Decimal(item.quantity)
            if qty <= 0:
                raise WriteError(f"«{item.name}» miqdori noto'g'ri: {qty}")

            if not item.ms_product_id:
                raise WriteError(f"«{item.name}» MoySklad'da topilmadi")

            positions.append(
                {
                    "quantity": float(qty),
                    "price": position_price(amount, qty),
                    "assortment": meta("product", item.ms_product_id),
                }
            )

        payload = {
            "syncId": str(sale.local_uuid),
            "moment": ms_moment(sale.created_at),
            "applicable": True,
            "organization": meta("organization", organization_id),
            "agent": self._agent(sale),
            "positions": positions,
            # Ombor — kassaga biriktirilgani. Busiz MoySklad tovarni
            # hisobdan chiqarmaydi, ya'ni qoldiq yolg'on bo'lib qoladi.
            "store": meta("store", warehouse_id),
            # Izoh — qaysi kassaning cheki. MoySklad'da hamma kassaning
            # Отгрузка/Возврат'lari bitta ro'yxatda ko'rinadi; izohsiz
            # qaysi kassadan kelgani bilinmasdi (2026-09-28).
            "description": receipt_description(sale),
        }

        return payload

    def _agent(self, sale: Sale) -> dict:
        # ms_local — mijoz kassada yaratilgan, MoySklad'da hali yo'q: chek
        # «Розничный покупатель» ga yoziladi (ball baribir bizda hisoblanadi).
        if sale.customer_id and sale.customer.ms_id and not sale.customer.ms_local:
            return meta("counterparty", sale.customer.ms_id)
        return meta("counterparty", self._retail_agent_id())

    # Bitta sync_sales ishida takror qidirmaslik uchun jarayon ichida keshlanadi
    _retail_id_cache: str | None = None

    def _retail_agent_id(self) -> str:
        """Mijozsiz savdo uchun «Розничный покупатель» kontragenti ID'si.

        Tartib: (1) sozlamadagi ID, (2) lokal bazadagi mos kontragent,
        (3) MoySklad'dan qidirish, (4) topilmasa — yaratish. Topilgach
        lokalga yoziladi va keyingi savdolar qayta qidirmaydi. Shu tufayli
        do'kon egasi hech qanday ID qo'lda kiritmaydi.
        """
        if SaleWriter._retail_id_cache:
            return SaleWriter._retail_id_cache

        from catalog.models import Customer

        configured = (getattr(settings, "MOYSKLAD_RETAIL_CUSTOMER_ID", "") or "").strip()
        if configured:
            SaleWriter._retail_id_cache = configured
            return configured

        local = (
            Customer.objects.filter(name__iexact="Розничный покупатель").first()
            or Customer.objects.filter(name__icontains="Розничный покупатель").first()
        )
        if local and local.ms_id:
            SaleWriter._retail_id_cache = str(local.ms_id)
            return SaleWriter._retail_id_cache

        # Lokalda yo'q — MoySklad'dan qidiramiz
        try:
            rows = (
                self.client.get("entity/counterparty", search="Розничный покупатель", limit=5)
                or {}
            ).get("rows") or []
        except MoySkladError:
            rows = []
        for row in rows:
            if "розничн" in (row.get("name", "").lower()):
                Customer.objects.update_or_create(
                    ms_id=row["id"],
                    defaults={"name": row.get("name", "Розничный покупатель")},
                )
                SaleWriter._retail_id_cache = row["id"]
                return row["id"]

        # Umuman yo'q — yaratamiz (bir marta)
        created = self.client.post(
            "entity/counterparty", {"name": "Розничный покупатель"}
        )
        Customer.objects.update_or_create(
            ms_id=created["id"],
            defaults={"name": created.get("name", "Розничный покупатель")},
        )
        SaleWriter._retail_id_cache = created["id"]
        return created["id"]

    # Xarajat moddasi ID'si — jarayon ichida bir marta qidiriladi
    _expense_item_cache: str | None = None

    def _expense_item_id(self) -> str:
        """Qaytarilgan pul uchun «Статья расходов» ID'si.

        Tartib: (1) MOYSKLAD_EXPENSE_ITEM_ID sozlamasi, (2) MoySklad'dagi
        ro'yxatdan nomi «возврат»/«qaytar» bo'lgani, (3) bo'lmasa —
        ro'yxatdagi birinchisi. Ro'yxat umuman bo'sh bo'lsa — tushunarli
        xato: do'kon egasi MoySklad'da bitta modda yaratishi kerak.
        Topilgani jarayon ichida keshlanadi (har chekda qayta so'ralmaydi).
        """
        if self.dry_run:
            return "dry-run-expenseitem"
        if SaleWriter._expense_item_cache:
            return SaleWriter._expense_item_cache

        configured = (getattr(settings, "MOYSKLAD_EXPENSE_ITEM_ID", "") or "").strip()
        if configured:
            SaleWriter._expense_item_cache = configured
            return configured

        try:
            rows = (self.client.get("entity/expenseitem", limit=100) or {}).get("rows") or []
        except MoySkladError as e:
            raise WriteError(f"Xarajat moddalari ro'yxati olinmadi: {e}") from e
        rows = [r for r in rows if r.get("id") and not r.get("archived")]
        if not rows:
            raise WriteError(
                "MoySklad'da xarajat moddasi (Статья расходов) yo'q. "
                "MoySklad → Настройки → Справочники → Статьи расходов bo'limida "
                "bitta modda yarating (masalan «Возврат покупателю»)."
            )
        chosen = next(
            (r for r in rows
             if any(k in (r.get("name") or "").lower() for k in ("возврат", "qaytar", "vozvrat"))),
            rows[0],
        )
        logger.info("Qaytarish uchun xarajat moddasi: «%s»", chosen.get("name"))
        SaleWriter._expense_item_cache = chosen["id"]
        return chosen["id"]

    # ------------------------------------------------------------ to'lov

    def _write_payment(self, sale: Sale, payment: Payment, demand: dict) -> None:
        if payment.ms_payment_id:
            return

        entity = "cashin" if payment.method.is_cash else "paymentin"
        sync_id = str(payment.local_uuid)

        payload = {
            "syncId": sync_id,
            "moment": ms_moment(sale.created_at),
            "sum": payment.amount,
            "organization": meta(
                "organization", sale.shift.register.organization_ms_id
            ),
            "agent": self._agent(sale),
            # Shu qator Отгрузка'ni «to'langan» qiladi
            "operations": [
                {
                    "meta": meta("demand", demand["id"])["meta"],
                    "linkedSum": payment.amount,
                }
            ],
            "description": receipt_description(sale),
        }

        if not payment.method.is_cash and payment.method.ms_account_id:
            payload["organizationAccount"] = meta(
                "account", payment.method.ms_account_id
            )

        doc = self._ensure(entity, sync_id, payload)
        if self.dry_run:
            return

        payment.ms_payment_id = doc["id"]
        payment.save(update_fields=["ms_payment_id"])

    # ---------------------------------------------------------- tekshirish

    def _check_sum(self, sale: Sale, demand: dict) -> None:
        """MoySklad hisoblagan summa bizniki bilan tengmi."""
        if self.dry_run:
            return

        got = demand.get("sum")
        if got is None:
            return

        expected = sale.net_total
        if got != expected:
            # Only an unpaid, previously blocked document matching the old
            # rounding algorithm may be repaired. No new shipment is created.
            from .rounding_repair import repair_legacy_rounding

            repaired = repair_legacy_rounding(self.client, sale, demand)
            if repaired is not None:
                demand.update(repaired)
                got = demand.get("sum")
        if (got != expected and sale.kind == Sale.RETURN and demand.get("demand")
                and abs(got - expected) <= RETURN_PRICE_TOLERANCE * max(1, len(list(sale.items.all())))):
            # Bog'langan qaytarish asl Отгрузка narxi bilan yozilgan: hujjat
            # summasi tiyin bo'laklari qadar farq qiladi. Pul hujjati haqiqiy
            # qaytarilgan summa bilan yoziladi.
            logger.info(
                "Qaytarish #%s: Возврат summasi %s, qaytarilgan pul %s (asl narx yaxlitlashi)",
                sale.number, got, expected,
            )
            return
        if got != expected:
            raise SumMismatch(
                f"MoySklad summani boshqacha hisobladi: {got} tiyin, "
                f"bizda {expected} tiyin (farq {got - expected}). "
                "Chek yozildi, lekin tekshirish kerak."
            )

    # ------------------------------------------------------ past daraja

    def _ensure(self, entity: str, sync_id, payload: dict) -> dict:
        """Hujjatni yaratadi. Allaqachon bor bo'lsa — borini qaytaradi.

        Ikki marta yozilmasligining kafolati shu yerda.
        """
        if self.applicable is not None:
            payload["applicable"] = self.applicable
        if self.name_prefix:
            payload["name"] = f"{self.name_prefix}{str(sync_id)[:8]}"
        if self.description_prefix:
            payload["description"] = (
                f"{self.description_prefix} · {payload['description']}"
                if payload.get("description") else self.description_prefix
            )

        if self.dry_run:
            self.payloads.append((entity, payload))
            return {"id": f"dry-run-{entity}", "sum": None}

        # Balki oldingi urinishda yozilgan
        existing = self._fetch(entity, sync_id)
        if existing:
            logger.info("%s allaqachon mavjud (syncId=%s)", entity, sync_id)
            return existing

        try:
            return self.client.post(f"entity/{entity}", payload)
        except MoySkladError as e:
            # Natija noma'lum bo'lishi mumkin — qidirib ko'ramiz.
            # Topilsa, demak hujjat yozilgan, javob yetib kelmagan.
            found = self._fetch(entity, sync_id)
            if found:
                logger.warning("%s xatodan keyin topildi (syncId=%s)", entity, sync_id)
                return found
            raise WriteError(f"{entity}: {e}") from e
        except Exception as e:  # tarmoq uzildi
            found = self._fetch(entity, sync_id)
            if found:
                return found
            raise WriteError(f"{entity}: {e}") from e

    def _fetch(self, entity: str, sync_id) -> dict | None:
        """`syncId` bo'yicha hujjatni qidiradi."""
        try:
            result = self.client.get(f"entity/{entity}", filter=f"syncId={sync_id}")
        except MoySkladError:
            return None
        rows = (result or {}).get("rows") or []
        return rows[0] if rows else None
