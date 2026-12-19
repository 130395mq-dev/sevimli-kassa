"""Navbatdagi cheklarni MoySklad'ga yuborish — bitta joyda.

Ilgari bu mantiq `sync_sales` buyrug'ining ichida edi. Endi u shu yerda,
chunki uni ikki joy ishlatadi:

  * `sales-sync` xizmati (`sync_sales --loop`) — asosiy yo'l, 20 soniyada bir;
  * panel serveri (`sales/healer.py`) — ZAXIRA yo'l: `sales-sync` jim qolsa
    (o'lib qolsa, Railway'da to'xtasa) cheklar baribir MoySklad'ga boradi.

Qayta urinish oralig'i o'sib boradi (1, 2, 4, 8… daqiqa): MoySklad bir xil
xatoli so'rov takrorlanaversa API'ni o'chirib qo'yadi. `SYNC_MAX_ATTEMPTS`
dan keyin chek `stuck` bo'ladi — sinov o'tganda (`selftest`) yoki paneldagi
«Qayta yuborish» bilan navbatga qaytadi.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from moysklad.client import MoySkladClient
from config.work_locks import work_lock

from .models import Sale
from .writer import REVIEW_PREFIX, ReturnMismatch, SaleWriter, SumMismatch, WriteError

logger = logging.getLogger(__name__)

BACKOFF_MINUTES = [1, 2, 4, 8, 15, 30, 60]


def due_filter(now):
    """Vaqti kelgan cheklar: yangi, yoki kutish muddati o'tgan."""
    return Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)


def due_queue(now=None, limit: int = 100) -> list[Sale]:
    now = now or timezone.now()
    return list(
        Sale.objects.filter(sync_status__in=[Sale.NEW, Sale.FAILED])
        .filter(due_filter(now))
        .select_related("shift__register__store", "customer")
        .order_by("created_at", "pk")[:limit]
    )


def due_exists(now=None) -> bool:
    now = now or timezone.now()
    return (
        Sale.objects.filter(sync_status__in=[Sale.NEW, Sale.FAILED])
        .filter(due_filter(now)).exists()
    )


def mark_sent(sale: Sale) -> None:
    sale.sync_status = Sale.SENT
    sale.synced_at = timezone.now()
    sale.sync_error = ""
    sale.next_attempt_at = None
    sale.save(update_fields=["sync_status", "synced_at", "sync_error", "next_attempt_at"])


def mark_failed(sale: Sale, error: str) -> None:
    sale.sync_attempts += 1
    sale.sync_error = error[:2000]
    if sale.sync_attempts >= settings.SYNC_MAX_ATTEMPTS:
        sale.sync_status = Sale.STUCK
        sale.next_attempt_at = None
    else:
        sale.sync_status = Sale.FAILED
        idx = min(sale.sync_attempts - 1, len(BACKOFF_MINUTES) - 1)
        sale.next_attempt_at = timezone.now() + timedelta(minutes=BACKOFF_MINUTES[idx])
    sale.save(update_fields=["sync_attempts", "sync_error", "sync_status", "next_attempt_at"])


def mark_stuck(sale: Sale, error: str) -> None:
    sale.sync_attempts += 1
    sale.sync_error = error[:2000]
    sale.sync_status = Sale.STUCK
    sale.next_attempt_at = None
    sale.save(update_fields=["sync_attempts", "sync_error", "sync_status", "next_attempt_at"])


def send_one(writer: SaleWriter, sale: Sale, *, only_due=False) -> tuple[str, str]:
    with work_lock(f"sale:{sale.pk}") as acquired:
        if not acquired:
            return "skipped", ""
        sale.refresh_from_db(fields=["sync_status", "sync_attempts", "next_attempt_at",
                                     "ms_demand_id", "receipt_number"])
        if sale.sync_status == Sale.SENT:
            return "sent", ""
        if only_due and (sale.sync_status not in (Sale.NEW, Sale.FAILED)
                         or (sale.next_attempt_at and sale.next_attempt_at > timezone.now())):
            return "skipped", ""
        return _send_locked(writer, sale)


def _send_locked(writer: SaleWriter, sale: Sale) -> tuple[str, str]:
    """Bitta chekni yozadi. Qaytaradi: ("sent"|"failed"|"stuck", xato matni)."""
    try:
        writer.send(sale)
    except SumMismatch as e:
        # Hujjat yozildi, lekin raqam mos kelmadi. Qayta yuborish yordam
        # bermaydi — odam ko'rishi kerak.
        mark_stuck(sale, str(e))
        return "stuck", str(e)
    except ReturnMismatch as e:
        # Qaytarish asl Отгрузка'ga mos emas (MoySklad 3007). Har soat qayta
        # urinish natijani o'zgartirmaydi — darhol to'xtatamiz.
        mark_stuck(sale, str(e))
        return "stuck", str(e)
    except WriteError as e:
        mark_failed(sale, str(e))
        return "failed", str(e)
    except Exception as e:  # noqa: BLE001
        # Kutilmagan xato (baza, kod) — BITTA chek belgilanadi, sikl
        # to'xtamaydi. Aks holda bitta chek butun navbatni to'sib qo'yardi
        # (2026-09-16: receipt_number unique to'qnashuvi shunday qildi).
        logger.exception("Chek #%s: kutilmagan xato", sale.pk)
        mark_failed(sale, f"Kutilmagan xato: {e}")
        return "failed", str(e)
    mark_sent(sale)
    return "sent", ""


def send_due(limit: int = 100, writer: SaleWriter | None = None, now=None) -> dict:
    """Navbatni yuboradi. Natija: {"sent", "failed", "stuck", "errors": [(sale, matn)]}."""
    result = {"sent": 0, "failed": 0, "stuck": 0, "errors": []}
    queue = due_queue(now, limit)
    if not queue:
        return result
    if writer is None:
        if not settings.MOYSKLAD_TOKEN:
            return result
        writer = SaleWriter(MoySkladClient(token=settings.MOYSKLAD_TOKEN))
    for sale in queue:
        status, error = send_one(writer, sale, only_due=True)
        if status == "skipped":
            continue
        result[status] += 1
        if error:
            result["errors"].append((sale, error))
    return result


def requeue_one(sale_id: int) -> bool:
    """Bitta yozilmagan chekni DARHOL navbatga qo'yadi (egasi chek sahifasida
    «Hozir yuborish» ni bosadi, 2026-11-07). Kutish muddati (1…60 daqiqa)
    bekor bo'ladi — yozuvchi uni keyingi aylanishda oladi. Yozilgan (sent)
    chekka tegilmaydi."""
    return bool(
        Sale.objects.filter(pk=sale_id, sync_status__in=[Sale.NEW, Sale.FAILED, Sale.STUCK])
        .update(sync_status=Sale.NEW, sync_attempts=0, next_attempt_at=None)
    )


def requeue_stuck(auto: bool = False) -> int:
    """Tiqilgan cheklarni navbatga qaytaradi. Qaytaradi: nechta.

    `auto=True` — sinov o'tganda o'zi chaqiriladi: «Menejer tekshirsin»
    belgili cheklar (masalan, asl Отгрузка'ga mos kelmagan qaytarish)
    qaytarilmaydi, chunki MoySklad ularni baribir rad etadi. Panel tugmasi
    va chek sahifasidagi «Hozir yuborish» ularni ham qaytaradi.
    """
    rows = Sale.objects.filter(sync_status=Sale.STUCK)
    if auto:
        rows = rows.exclude(sync_error__startswith=REVIEW_PREFIX)
    return rows.update(
        sync_status=Sale.NEW, sync_attempts=0, next_attempt_at=None,
    )
