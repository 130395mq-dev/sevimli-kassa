"""«Sevimli Go» ilovasidan ro'yxatdan o'tgan mijoz kassada o'zi ochiladi (2026-12-26)."""

from __future__ import annotations

import json
import uuid
from unittest.mock import MagicMock, patch

import requests
from django.test import override_settings

from api.tests import ApiTestCase
from catalog import mijozlar
from catalog.models import Customer
from catalog.test_mijozlar import KassaBase
from sales.models import BonusProgram

SOROV = "ab" * 24
YANGI = {"phone": "+998901112233", "name": "Aliyev Bek", "birthday": "05.09", "card": "98000011112222", "create": True}


@override_settings(ILOVA_URL="https://ilova.test")
class IlovaMijozTest(KassaBase):
    def yubor(self, data=None, *, status=200, sorov=SOROV, xato=None):
        javob = MagicMock(status_code=status)
        javob.json.return_value = data
        javob.raise_for_status.side_effect = requests.HTTPError() if status >= 400 else None
        with patch("api.ilova.requests.get", return_value=javob, side_effect=xato) as self.get:
            return self.client.post("/api/v1/ilova/mijoz", data=json.dumps({"sorov": sorov}),
                                    content_type="application/json")

    def test_yangi_mijoz_ochiladi_va_kassa_shtrix_kodni_taniydi(self):
        r = self.yubor(YANGI)
        self.assertEqual(r.json()["customer"], {"name": "Aliyev Bek", "card": "98000011112222", "bonus": 0,
                                                "birthday": "05.09"})
        self.assertEqual(self.get.call_args.args[0], f"https://ilova.test/api/kassa/sorov/{SOROV}")
        topilgan = self.find("98000011112222")               # kassa skanerining o'z so'rovi
        self.assertEqual([(c["name"], c["phone"], c["birthday"]) for c in topilgan],
                         [("Aliyev Bek", "+998901112233", "05.09")])
        c = Customer.objects.get()
        self.assertTrue(c.ms_local)                           # MoySklad'ga fon ishi yozadi
        self.assertIsNone(c.sms_rozi)                         # SMS roziligi so'ralmagan

    def test_qayta_yuborilsa_ikkinchi_mijoz_ochilmaydi(self):
        self.yubor(YANGI)
        r = self.yubor({**YANGI, "card": "98999999999999", "name": "Boshqa Ism"})
        self.assertEqual((r.json()["customer"]["card"], r.json()["customer"]["name"]), ("98000011112222", "Aliyev Bek"))
        self.assertEqual(Customer.objects.count(), 1)

    def test_kartasi_bor_mijozning_kartasi_va_bali_ozgarmaydi(self):
        Customer.objects.create(ms_id=uuid.uuid4(), name="Eski", phone="+998901112233", bonus_points=900)
        Customer.objects.create(ms_id=uuid.uuid4(), name="Kartali", phone="90 111-22-33", discount_card="55009999",
                                bonus_points=450)
        r = self.yubor(YANGI)
        self.assertEqual((r.json()["customer"]["card"], r.json()["customer"]["bonus"]), ("55009999", 450))
        self.assertEqual(Customer.objects.count(), 2)
        self.assertFalse(self.find("98000011112222"))

    def test_kartasiz_eski_mijozga_karta_beriladi_bali_qoladi(self):
        old = Customer.objects.create(ms_id=uuid.uuid4(), name="Eski", phone="+998901112233", bonus_points=900)
        r = self.yubor(YANGI)
        self.assertEqual((r.json()["customer"]["card"], r.json()["customer"]["bonus"]), ("98000011112222", 900))
        old.refresh_from_db()
        self.assertTrue(old.ms_card_pending)

    def test_faqat_qidirish_hech_narsa_yaratmaydi(self):
        self.assertIsNone(self.yubor({"phone": "+998901112233", "create": False}).json()["customer"])
        self.assertFalse(Customer.objects.exists())

    def test_begona_sorov_otmaydi(self):
        for sorov in ("", "x" * 48, "../../admin", SOROV + "a", None):
            self.assertEqual(self.yubor(YANGI, sorov=sorov).status_code, 400, sorov)
            self.get.assert_not_called()
        self.assertEqual(self.yubor(status=404).status_code, 404)      # ilova serveri bunday so'rovni bilmaydi
        self.assertEqual(self.client.post("/api/v1/ilova/mijoz", "[1]", content_type="application/json").status_code, 400)
        self.assertEqual(self.client.get("/api/v1/ilova/mijoz").status_code, 405)
        self.assertFalse(Customer.objects.exists())

    def test_ilova_serveri_ishlamasa(self):
        self.assertEqual(self.yubor(status=500).status_code, 502)
        self.assertEqual(self.yubor(xato=requests.ConnectionError()).status_code, 502)
        with override_settings(ILOVA_URL=""):
            self.assertEqual(self.yubor(YANGI).status_code, 503)
        self.assertFalse(Customer.objects.exists())

    def test_begona_sorovlar_kassa_oqimlarini_band_qilmaydi(self):
        from api import ilova
        self.assertTrue(ilova._joylar.acquire(blocking=False) and ilova._joylar.acquire(blocking=False))
        try:
            self.assertEqual(self.yubor(YANGI).status_code, 503)
            self.get.assert_not_called()
        finally:
            ilova._joylar.release(2)
        self.assertEqual(self.yubor(YANGI).status_code, 200)

    def test_notogri_malumot(self):
        for d in ({"phone": "123"}, {"card": ""}, {"card": "a b c d"}, {"name": "A"}, {"birthday": "31.02"}):
            self.assertEqual(self.yubor({**YANGI, **d}).status_code, 400, d)
        # taklif qilingan karta boshqa mijozniki — uning yozuviga tegilmaydi
        mijozlar.register("Begona", "+998909999999", "98000011112222")
        self.assertEqual(self.yubor(YANGI).status_code, 409)
        self.assertEqual(Customer.objects.count(), 1)


@override_settings(ILOVA_URL="https://ilova.test")
class IlovaMijoziBalliTest(ApiTestCase):
    def test_ilovada_ochilgan_karta_ball_yigadi_va_sarflaydi(self):
        self.open_shift()
        p = BonusProgram.get()
        p.active = p.redeem_enabled = True
        p.earn_percent, p.max_redeem_percent = 1, 100
        p.save()
        javob = MagicMock(status_code=200)
        javob.json.return_value = YANGI
        with patch("api.ilova.requests.get", return_value=javob):
            self.post("/api/v1/ilova/mijoz", {"sorov": SOROV})
        # kassir shtrix-kodni skanerladi
        mijoz = self.client.get(f"/api/v1/customers?card={YANGI['card']}", **self.auth()).json()["customers"][0]

        def ball():
            return self.client.get(f"/api/v1/customers?card={YANGI['card']}", **self.auth()).json()["customers"][0]["bonus_points"]

        chek = self.sale_payload(customer_id=mijoz["id"])
        self.assertEqual(self.post("/api/v1/sales", chek).status_code, 201)
        self.assertEqual(ball(), 30)                          # 3 000 so'm xarid, 1 %
        chek = self.sale_payload(customer_id=mijoz["id"], points_spent=30)
        chek["payments"] = [{"method": "naqd", "amount": 300000 - 30 * 100}]
        self.assertEqual(self.post("/api/v1/sales", chek).status_code, 201)
        self.assertEqual(ball(), 29)                          # 30 ball sarflandi, 2 970 so'mdan 29 ball qo'shildi
