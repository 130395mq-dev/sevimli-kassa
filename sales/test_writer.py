"""
Yozuvchi modul testlari.

Bu yerda MoySklad'ga haqiqiy so'rov yuborilmaydi — o'rniga soxta klient
qo'yiladi. Tekshiriladigan narsa: **qanday JSON yuborilishi** va
**takror yozilmasligi**.

Jonli hisobda sinash alohida ish, uni token kelganda qilamiz.

    python manage.py test sales.test_writer
"""

from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone

from catalog.models import Customer, RetailStore

from .models import Payment, PaymentMethod, Register, Sale, SaleItem, Shift
from .writer import SaleWriter, SumMismatch, WriteError, allocate

RETAIL_CUSTOMER = "00000000-0000-0000-0000-0000000000c9"


class FakeClient:
    """MoySklad o'rniga. Nima yuborilganini eslab qoladi."""

    #: Hisobdagi xarajat moddalari (Статьи расходов) — qaytarish uchun
    EXPENSE_ITEMS = [
        {"id": "ee000000-0000-0000-0000-000000000001", "name": "Закупка товаров"},
        {"id": "ee000000-0000-0000-0000-000000000002", "name": "Возврат покупателю"},
    ]

    def __init__(self, *, existing=None, sum_override=None, expense_items=None):
        self.posts: list[tuple[str, dict]] = []
        self.gets: list[tuple[str, dict]] = []
        self.puts: list[tuple[str, dict]] = []
        self.existing = existing or {}  # syncId → hujjat
        self.sum_override = sum_override
        self.expense_items = (
            self.EXPENSE_ITEMS if expense_items is None else expense_items
        )

    def get(self, path, **params):
        self.gets.append((path, params))
        if path == "entity/expenseitem":
            return {"rows": list(self.expense_items)}
        sync_id = (params.get("filter") or "").replace("syncId=", "")
        doc = self.existing.get(sync_id)
        return {"rows": [doc] if doc else []}

    def post(self, path, payload):
        self.posts.append((path, payload))
        doc = {
            "id": "11111111-2222-3333-4444-555555555555",
            "syncId": payload.get("syncId"),
        }
        if path in ("entity/demand", "entity/salesreturn"):
            prefix = "ОТ" if path == "entity/demand" else "ВТ"
            count = sum(1 for posted_path, _ in self.posts if posted_path == path)
            doc["name"] = f"{prefix}-{count:04d}"
            doc["sum"] = (
                self.sum_override
                if self.sum_override is not None
                else sum(
                    round(p["price"] * p["quantity"]) for p in payload["positions"]
                )
            )
        return doc

    def put(self, path, payload):
        self.puts.append((path, payload))
        return {"id": path.rsplit("/", 1)[-1], **payload}

    def posted(self, entity):
        return [p for path, p in self.posts if path == f"entity/{entity}"]


class AllocateTest(TestCase):
    """Taqsimlashda bir tiyin ham yo'qolmasligi kerak."""

    def test_yigindi_aniq(self):
        for reduction, amounts in [
            (100, [333, 333, 334]),
            (1, [1, 1, 1]),
            (7, [10, 20, 30]),
            (99999, [12345, 67890, 111]),
        ]:
            out = allocate(reduction, amounts)
            self.assertEqual(sum(out), reduction, f"{reduction} / {amounts}")

    def test_nol_va_bosh(self):
        self.assertEqual(allocate(0, [10, 20]), [0, 0])
        self.assertEqual(allocate(50, []), [])
        self.assertEqual(allocate(50, [0, 0]), [0, 0])

    def test_deyarli_toliq_ball_manfiy_qator_bermaydi(self):
        """kasssa2, smena #111, chek №194 (2026-11-07): 56 757 ball + 0,82 naqd.

        Avval qoldiq (5 tiyin) oxirgi 100 000 tiyinlik qatorga tushib
        100 003 bo'lardi — qator narxi −3, MoySklad 412 bilan rad etardi.
        """
        amounts = [1525782, 1600000, 1600000, 150000, 200000, 200000, 300000, 100000]
        out = allocate(5675700, amounts)
        self.assertEqual(sum(out), 5675700)
        for cut, amount in zip(out, amounts):
            self.assertGreaterEqual(amount - cut, 0)

    def test_hech_qator_manfiy_bolmaydi(self):
        import random
        rnd = random.Random(20261107)
        for _ in range(3000):
            amounts = [rnd.choice([0, 1, 99, 100, 1000, rnd.randint(1, 3_000_000)])
                       for _ in range(rnd.randint(1, 9))]
            total = sum(amounts)
            if not total:
                continue
            reduction = rnd.choice([total, total - 1, total - rnd.randint(0, 100),
                                    rnd.randint(1, total)])
            reduction = max(reduction, 1)
            out = allocate(reduction, amounts)
            self.assertEqual(sum(out), reduction, (reduction, amounts))
            for cut, amount in zip(out, amounts):
                self.assertTrue(0 <= cut <= amount, (reduction, amounts, out))

    def test_sigsa_avvalgidek_qoldiq_oxirgi_qatorga(self):
        # Oddiy chek: natija o'zgarmaydi (avval yozilgan hujjatlar bilan bir xil)
        self.assertEqual(allocate(100, [333, 333, 334]), [33, 33, 34])
        self.assertEqual(allocate(7, [10, 20, 30]), [1, 2, 4])

    def test_toliq_ball_hamma_qator_nol(self):
        self.assertEqual(allocate(300, [100, 200]), [100, 200])


@override_settings(MOYSKLAD_RETAIL_CUSTOMER_ID=RETAIL_CUSTOMER)
class WriterTest(TestCase):
    def setUp(self):
        self.store = RetailStore.objects.create(
            ms_id="00000000-0000-0000-0000-0000000000de",
            name="Namuna filiali",
            organization_ms_id="00000000-0000-0000-0000-0000000000a1",
            store_ms_id="00000000-0000-0000-0000-0000000000b2",
        )
        self.register = Register.objects.create(
            code="k1", name="Kassa-1", store=self.store
        )
        self.shift = Shift.objects.create(
            register=self.register, number=7, cashier="Test", opened_at=timezone.now()
        )
        self.cash = PaymentMethod.objects.create(
            code="naqd", name="Naqd", is_cash=True, sort=1
        )
        self.card = PaymentMethod.objects.create(
            code="terminal-1", name="Terminal-1", sort=2,
            ms_account_id="00000000-0000-0000-0000-0000000000f1",
        )

    def make_sale(self, lines, pays, points_spent=0, points_earned=0, customer=None):
        gross = sum(t for _, _, t in lines)
        net = gross - points_spent * 100
        sale = Sale.objects.create(
            shift=self.shift, number=1, created_at=timezone.now(),
            gross_total=gross, net_total=net,
            points_spent=points_spent, points_earned=points_earned,
            customer=customer,
        )
        for pos, (name, qty, total) in enumerate(lines, start=1):
            SaleItem.objects.create(
                sale=sale, position=pos, name=name,
                quantity=Decimal(qty), price=total, total=total,
                ms_product_id=f"00000000-0000-0000-0000-00000000010{pos}",
            )
        for method, amount in pays:
            Payment.objects.create(sale=sale, method=method, amount=amount)
        return sale

    # ---------------------------------------------------------------

    def test_otgruzka_yoziladi(self):
        sale = self.make_sale(
            [("Non", "1.000", 3_000_00)], [(self.cash, 3_000_00)]
        )
        client = FakeClient()
        SaleWriter(client).send(sale)

        demands = client.posted("demand")
        self.assertEqual(len(demands), 1)
        d = demands[0]
        self.assertEqual(d["syncId"], str(sale.local_uuid))
        # Nom yuborilmaydi — MoySklad avtomatik ketma-ket raqam beradi
        self.assertNotIn("name", d)
        self.assertTrue(d["applicable"])
        self.assertEqual(len(d["positions"]), 1)
        self.assertEqual(d["positions"][0]["price"], 3_000_00)
        # Izohda qaysi kassa ekani (MoySklad ro'yxatida ajratib ko'rish uchun)
        self.assertEqual(d["description"], "Kassa-1")

        sale.refresh_from_db()
        self.assertIsNotNone(sale.ms_demand_id)

    def test_naqd_cashin_karta_paymentin(self):
        sale = self.make_sale(
            [("Non", "1.000", 100_000_00)],
            [(self.cash, 40_000_00), (self.card, 60_000_00)],
        )
        client = FakeClient()
        SaleWriter(client).send(sale)

        self.assertEqual(len(client.posted("cashin")), 1)
        self.assertEqual(len(client.posted("paymentin")), 1)
        self.assertEqual(client.posted("cashin")[0]["sum"], 40_000_00)
        self.assertEqual(client.posted("paymentin")[0]["sum"], 60_000_00)

        # Kartada hisob raqam ko'rsatilishi kerak, naqdda — yo'q
        self.assertIn("organizationAccount", client.posted("paymentin")[0])
        self.assertNotIn("organizationAccount", client.posted("cashin")[0])

    def test_tolov_otgruzkaga_boglanadi(self):
        sale = self.make_sale(
            [("Non", "1.000", 50_000_00)], [(self.cash, 50_000_00)]
        )
        client = FakeClient()
        SaleWriter(client).send(sale)

        op = client.posted("cashin")[0]["operations"][0]
        self.assertEqual(op["meta"]["type"], "demand")
        self.assertEqual(op["linkedSum"], 50_000_00)

    def test_ball_summani_kamaytiradi(self):
        """Ball bilan to'langan qism Отгрузка summasidan chiqishi kerak."""
        sale = self.make_sale(
            [("Non", "1.000", 100_000_00)],
            [(self.cash, 95_000_00)],
            points_spent=5_000,
        )
        client = FakeClient()
        SaleWriter(client).send(sale)

        d = client.posted("demand")[0]
        total = sum(round(p["price"] * p["quantity"]) for p in d["positions"])
        self.assertEqual(total, 95_000_00)
        self.assertEqual(total, sale.net_total)

    def test_ball_bir_nechta_qatorga_taqsimlanadi(self):
        sale = self.make_sale(
            [("A", "1.000", 33_333_00), ("B", "1.000", 33_333_00),
             ("C", "1.000", 33_334_00)],
            [(self.cash, 90_000_00)],
            points_spent=10_000,
        )
        client = FakeClient()
        SaleWriter(client).send(sale)

        d = client.posted("demand")[0]
        total = sum(round(p["price"] * p["quantity"]) for p in d["positions"])
        self.assertEqual(total, sale.net_total)

    def test_ball_moysklad_ga_yozilmaydi(self):
        # MUHIM: ball MoySklad'ga YOZILMAYDI (Отгрузка yo'lida MoySklad
        # bonusni hisoblamaydi). Ballni faqat SEVIMLI BONUS (server bazasi)
        # yuritadi. Ilgari bu yerda bonustransaction yozardik va u savdoni
        # STUCK qilardi.
        cust = Customer.objects.create(
            ms_id="00000000-0000-0000-0000-0000000000ca", name="Aliyev"
        )
        sale = self.make_sale(
            [("Non", "1.000", 50_000_00)], [(self.cash, 50_000_00)],
            points_earned=500, customer=cust,
        )
        client = FakeClient()
        SaleWriter(client).send(sale)

        # Hech qanday bonustransaction yozilmasligi kerak
        self.assertEqual(client.posted("bonustransaction"), [])
        # Lekin savdo (demand) va to'lov muvaffaqiyatli yozilgan
        self.assertEqual(len(client.posted("demand")), 1)

    # ------------------------------------------------- takror yozilmasin

    def test_mavjud_hujjat_qayta_yozilmaydi(self):
        """MoySklad'da shu syncId bilan hujjat bor bo'lsa — yangisi yaratilmaydi."""
        sale = self.make_sale(
            [("Non", "1.000", 50_000_00)], [(self.cash, 50_000_00)]
        )
        client = FakeClient(existing={
            str(sale.local_uuid): {
                "id": "99999999-9999-9999-9999-999999999999",
                "sum": 50_000_00,
            }
        })
        SaleWriter(client).send(sale)

        self.assertEqual(client.posted("demand"), [])
        sale.refresh_from_db()
        self.assertEqual(str(sale.ms_demand_id), "99999999-9999-9999-9999-999999999999")

    def test_ikki_marta_yuborilsa_bitta_hujjat(self):
        sale = self.make_sale(
            [("Non", "1.000", 50_000_00)], [(self.cash, 50_000_00)]
        )
        client = FakeClient()
        writer = SaleWriter(client)
        writer.send(sale)
        writer.send(sale)  # takroriy urinish

        self.assertEqual(len(client.posted("demand")), 1)
        self.assertEqual(len(client.posted("cashin")), 1)

    # ------------------------------------------------------ tekshirishlar

    def test_summa_mos_kelmasa_xato(self):
        sale = self.make_sale(
            [("Non", "1.000", 50_000_00)], [(self.cash, 50_000_00)]
        )
        client = FakeClient(sum_override=49_999_00)
        with self.assertRaises(SumMismatch):
            SaleWriter(client).send(sale)

    def test_tovarsiz_qator_xato(self):
        sale = self.make_sale(
            [("Non", "1.000", 50_000_00)], [(self.cash, 50_000_00)]
        )
        sale.items.update(ms_product_id=None)
        with self.assertRaises(WriteError):
            SaleWriter(FakeClient()).send(sale)

    def test_tashkilotsiz_nuqta_xato(self):
        self.store.organization_ms_id = None
        self.store.save()
        sale = self.make_sale(
            [("Non", "1.000", 50_000_00)], [(self.cash, 50_000_00)]
        )
        with self.assertRaises(WriteError):
            SaleWriter(FakeClient()).send(sale)

    def test_qaytarish_demand_emas_salesreturn_yozadi(self):
        sale = self.make_sale(
            [("Non", "1.000", 50_000_00)], [(self.cash, 50_000_00)]
        )
        sale.kind = Sale.RETURN
        sale.save()
        client = FakeClient()
        SaleWriter(client).send(sale)
        # Qaytarish Отгрузка emas, Возврат yozadi
        self.assertEqual(client.posted("demand"), [])
        self.assertEqual(len(client.posted("salesreturn")), 1)
        self.assertEqual(client.posted("salesreturn")[0]["description"],
                         "Kassa-1")

    def test_dry_run_hech_narsa_yubormaydi(self):
        sale = self.make_sale(
            [("Non", "1.000", 50_000_00)], [(self.cash, 50_000_00)]
        )
        client = FakeClient()
        writer = SaleWriter(client, dry_run=True)
        writer.send(sale)

        self.assertEqual(client.posts, [])
        self.assertEqual(client.gets, [])
        self.assertEqual(len(writer.payloads), 2)  # demand + cashin

        sale.refresh_from_db()
        self.assertIsNone(sale.ms_demand_id)


@override_settings(MOYSKLAD_RETAIL_CUSTOMER_ID=RETAIL_CUSTOMER)
class ReturnTest(TestCase):
    """Qaytarish — Возврат (salesreturn) + pulni qaytarish."""

    def setUp(self):
        # Xarajat moddasi jarayon ichida keshlanadi — testlar bir-biriga
        # ta'sir qilmasin
        SaleWriter._expense_item_cache = None
        self.store = RetailStore.objects.create(
            ms_id="00000000-0000-0000-0000-0000000000de",
            name="Namuna filiali",
            organization_ms_id="00000000-0000-0000-0000-0000000000a1",
            store_ms_id="00000000-0000-0000-0000-0000000000b2",
        )
        self.register = Register.objects.create(
            code="k1", name="Kassa-1", store=self.store
        )
        self.shift = Shift.objects.create(
            register=self.register, number=7, cashier="Test", opened_at=timezone.now()
        )
        self.cash = PaymentMethod.objects.create(
            code="naqd", name="Naqd", is_cash=True, sort=1
        )
        self.card = PaymentMethod.objects.create(
            code="terminal-1", name="Terminal-1", sort=2,
            ms_account_id="00000000-0000-0000-0000-0000000000f1",
        )

    def make_sale(self, kind=Sale.SALE, number=1, origin=None, ms_demand_id=None):
        sale = Sale.objects.create(
            shift=self.shift, kind=kind, number=number,
            created_at=timezone.now(),
            gross_total=50_000_00, net_total=50_000_00,
            origin=origin, ms_demand_id=ms_demand_id,
        )
        SaleItem.objects.create(
            sale=sale, position=1, name="Non",
            quantity=Decimal("1.000"), price=50_000_00, total=50_000_00,
            ms_product_id="00000000-0000-0000-0000-000000000101",
        )
        return sale

    def test_naqd_qaytarish_salesreturn_va_cashout(self):
        ret = self.make_sale(kind=Sale.RETURN)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)

        client = FakeClient()
        SaleWriter(client).send(ret)

        self.assertEqual(len(client.posted("salesreturn")), 1)
        self.assertEqual(len(client.posted("cashout")), 1)
        # Отгрузка yozilmasligi kerak — bu qaytarish
        self.assertEqual(client.posted("demand"), [])
        self.assertEqual(client.posted("cashin"), [])

    def test_karta_qaytarish_paymentout(self):
        ret = self.make_sale(kind=Sale.RETURN)
        Payment.objects.create(sale=ret, method=self.card, amount=50_000_00)

        client = FakeClient()
        SaleWriter(client).send(ret)

        self.assertEqual(len(client.posted("paymentout")), 1)
        self.assertIn("organizationAccount", client.posted("paymentout")[0])

    def test_pul_qaytarish_salesreturnga_boglanadi(self):
        ret = self.make_sale(kind=Sale.RETURN)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)

        client = FakeClient()
        SaleWriter(client).send(ret)

        op = client.posted("cashout")[0]["operations"][0]
        self.assertEqual(op["meta"]["type"], "salesreturn")
        self.assertEqual(op["linkedSum"], 50_000_00)

    def test_asl_chekka_boglanadi(self):
        origin = self.make_sale(kind=Sale.SALE, number=1,
                                ms_demand_id="99999999-9999-9999-9999-999999999999")
        ret = self.make_sale(kind=Sale.RETURN, number=1, origin=origin)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)

        client = FakeClient()
        SaleWriter(client).send(ret)

        sr = client.posted("salesreturn")[0]
        self.assertEqual(sr["demand"]["meta"]["type"], "demand")
        self.assertIn("99999999", sr["demand"]["meta"]["href"])

    def test_asl_chek_yozilmagan_bolsa_boglanmaydi(self):
        origin = self.make_sale(kind=Sale.SALE, number=1)  # ms_demand_id yo'q
        ret = self.make_sale(kind=Sale.RETURN, number=1, origin=origin)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)

        client = FakeClient()
        SaleWriter(client).send(ret)
        # Bog'lanish yo'q, lekin qaytarish baribir yoziladi
        self.assertNotIn("demand", client.posted("salesreturn")[0])

    def test_takroriy_qaytarish_ikki_marta_yozilmaydi(self):
        ret = self.make_sale(kind=Sale.RETURN)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)

        client = FakeClient()
        writer = SaleWriter(client)
        writer.send(ret)
        writer.send(ret)

        self.assertEqual(len(client.posted("salesreturn")), 1)
        self.assertEqual(len(client.posted("cashout")), 1)

    # ---- xarajat moddasi (expenseItem) — MoySklad'da MAJBURIY --------

    def test_cashout_xarajat_moddasi_bilan_yoziladi(self):
        """Jonli xato (2026-09): expenseItem'siz cashout 412 qaytaradi va
        qaytarish cheki tiqilib qoladi. Endi har doim yuboriladi."""
        ret = self.make_sale(kind=Sale.RETURN)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)

        client = FakeClient()
        SaleWriter(client).send(ret)

        item = client.posted("cashout")[0]["expenseItem"]["meta"]
        self.assertEqual(item["type"], "expenseitem")
        # «Возврат» degani tanlanadi, ro'yxatdagi birinchisi emas
        self.assertIn("ee000000-0000-0000-0000-000000000002", item["href"])

    def test_paymentout_ham_xarajat_moddasi_bilan(self):
        ret = self.make_sale(kind=Sale.RETURN)
        Payment.objects.create(sale=ret, method=self.card, amount=50_000_00)

        client = FakeClient()
        SaleWriter(client).send(ret)

        self.assertIn("expenseItem", client.posted("paymentout")[0])

    def test_vozvrat_bolmasa_birinchisi(self):
        ret = self.make_sale(kind=Sale.RETURN)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)

        client = FakeClient(expense_items=[
            {"id": "ee000000-0000-0000-0000-000000000009", "name": "Прочее"},
        ])
        SaleWriter(client).send(ret)
        self.assertIn("000000000009", client.posted("cashout")[0]["expenseItem"]["meta"]["href"])

    def test_xarajat_moddasi_umuman_yoq_bolsa_tushunarli_xato(self):
        ret = self.make_sale(kind=Sale.RETURN)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)

        client = FakeClient(expense_items=[])
        with self.assertRaises(WriteError) as cm:
            SaleWriter(client).send(ret)
        self.assertIn("Статья расходов", str(cm.exception))
        self.assertIn("yarating", str(cm.exception))

    def test_sozlamadagi_id_ustun_va_moysklad_soralmaydi(self):
        ret = self.make_sale(kind=Sale.RETURN)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)

        client = FakeClient()
        with self.settings(MOYSKLAD_EXPENSE_ITEM_ID="ee000000-0000-0000-0000-0000000000aa"):
            SaleWriter(client).send(ret)
        self.assertIn("0000000000aa", client.posted("cashout")[0]["expenseItem"]["meta"]["href"])
        self.assertFalse([g for g in client.gets if g[0] == "entity/expenseitem"])

    def test_xarajat_moddasi_bir_marta_soraladi(self):
        client = FakeClient()
        writer = SaleWriter(client)
        for n in (1, 2):
            ret = self.make_sale(kind=Sale.RETURN, number=n)
            Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)
            writer.send(ret)
        asked = [g for g in client.gets if g[0] == "entity/expenseitem"]
        self.assertEqual(len(asked), 1)
        self.assertEqual(len(client.posted("cashout")), 2)

    def test_dry_run_xarajat_moddasini_soramaydi(self):
        ret = self.make_sale(kind=Sale.RETURN)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)

        client = FakeClient(expense_items=[])  # so'ralsa xato bo'lardi
        writer = SaleWriter(client, dry_run=True)
        writer.send(ret)
        self.assertTrue(any(e == "cashout" for e, _ in writer.payloads))
        self.assertFalse(client.posts)


@override_settings(MOYSKLAD_RETAIL_CUSTOMER_ID=RETAIL_CUSTOMER)
class DuplicateReceiptNumberTest(TestCase):
    """MoySklad bir xil raqamni ikki chekka bersa (2026-09-16: OT-1162) —
    navbat TO'XTAMASLIGI kerak. Ikkinchi chek KEYINGI bo'sh raqamni oladi
    (MoySklad'dagi hujjat ham qayta nomlanadi); qayta nomlab bo'lmasa —
    raqam bo'sh qoladi, lekin chek SENT."""

    def setUp(self):
        self.store = RetailStore.objects.create(
            ms_id="00000000-0000-0000-0000-0000000000de", name="Namuna",
            organization_ms_id="00000000-0000-0000-0000-0000000000a1",
            store_ms_id="00000000-0000-0000-0000-0000000000b2",
        )
        self.register = Register.objects.create(code="k1", name="Kassa-1", store=self.store)
        self.shift = Shift.objects.create(
            register=self.register, number=7, cashier="Test", opened_at=timezone.now())
        self.cash = PaymentMethod.objects.create(code="naqd", name="Naqd", is_cash=True, sort=1)

    def _make(self, number, total):
        sale = Sale.objects.create(
            shift=self.shift, number=number, created_at=timezone.now(),
            gross_total=total, net_total=total)
        SaleItem.objects.create(sale=sale, position=1, name="T", quantity=Decimal("1"),
                                price=total, total=total,
                                ms_product_id="00000000-0000-0000-0000-000000000101")
        Payment.objects.create(sale=sale, method=self.cash, amount=total)
        return sale

    class _SameNameClient(FakeClient):
        def post(self, path, payload):
            doc = super().post(path, payload)
            if path == "entity/demand":
                doc["id"] = f"aaaaaaaa-0000-0000-0000-{len(self.posts):012d}"
                doc["name"] = "1162"      # MoySklad ikkalasiga ham shu raqam
            return doc

    def test_takror_raqam_keyingi_raqamni_oladi(self):
        from sales import sender

        client = self._SameNameClient()
        a = self._make(1, 3_000_00)
        b = self._make(2, 2_000_00)
        result = sender.send_due(writer=SaleWriter(client))
        a.refresh_from_db(); b.refresh_from_db()

        self.assertEqual(result["sent"], 2)                 # sikl yiqilmadi
        self.assertEqual(a.sync_status, Sale.SENT)
        self.assertEqual(b.sync_status, Sale.SENT)          # ikkinchisi ham SENT
        self.assertEqual(a.receipt_number, "1162")
        self.assertEqual(b.receipt_number, "1163")          # keyingi raqam
        self.assertIsNotNone(b.ms_demand_id)
        # MoySklad'dagi hujjat ham shu raqamga qayta nomlandi
        self.assertEqual(
            client.puts, [(f"entity/demand/{b.ms_demand_id}", {"name": "1163"})])

    def test_prefiks_va_nol_saqlanadi(self):
        from sales import sender

        class Client(self._SameNameClient):
            def post(self, path, payload):
                doc = super().post(path, payload)
                if path == "entity/demand":
                    doc["name"] = "ОТ-0208"
                return doc

        client = Client()
        self._make(1, 3_000_00); b = self._make(2, 2_000_00)
        sender.send_due(writer=SaleWriter(client))
        b.refresh_from_db()
        self.assertEqual(b.receipt_number, "ОТ-0209")

    def test_qayta_nomlab_bolmasa_raqamsiz_lekin_sent(self):
        from moysklad.client import MoySkladError
        from sales import sender

        class NoRename(self._SameNameClient):
            def put(self, path, payload):
                raise MoySkladError(403, message="taqiqlangan")

        a = self._make(1, 3_000_00)
        b = self._make(2, 2_000_00)
        result = sender.send_due(writer=SaleWriter(NoRename()))
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual(result["sent"], 2)
        self.assertEqual(b.sync_status, Sale.SENT)
        self.assertEqual(a.receipt_number, "1162")
        self.assertIsNone(b.receipt_number)                 # raqam bo'sh, lekin yozilgan
        self.assertIsNotNone(b.ms_demand_id)

    def test_savdo_va_qaytarish_bir_xil_raqam_boladi(self):
        """Отгрузка №12 va Возврат №12 — alohida hisoblagichlar, to'qnashmaydi."""
        a = self._make(1, 3_000_00)
        a.receipt_number = "12"; a.save(update_fields=["receipt_number"])
        r = Sale.objects.create(
            shift=self.shift, kind=Sale.RETURN, number=1, created_at=timezone.now(),
            gross_total=1_000_00, net_total=1_000_00, receipt_number="12")
        self.assertEqual(r.receipt_number, a.receipt_number)

    def test_kutilmagan_xato_bitta_chekni_belgilaydi(self):
        from sales import sender

        class Boom(FakeClient):
            def post(self, path, payload):
                if path == "entity/demand" and payload["positions"][0]["price"] == 2_000_00:
                    raise RuntimeError("kutilmagan")
                return super().post(path, payload)

        a = self._make(1, 3_000_00)
        b = self._make(2, 2_000_00)
        result = sender.send_due(writer=SaleWriter(Boom()))
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(a.sync_status, Sale.SENT)
        self.assertEqual(b.sync_status, Sale.FAILED)        # qayta uriniladi, sikl davom etdi


@override_settings(MOYSKLAD_RETAIL_CUSTOMER_ID=RETAIL_CUSTOMER)
class TestNameOnRealSaleTest(TestCase):
    """MoySklad sinov hujjati nomini «davom ettirib» haqiqiy chekka
    «SINOV-490acbcb1» bergan edi (2026-09-17). Bunday nom darhol oddiy
    raqamga (eng katta raqam + 1) almashtiriladi — MoySklad'da ham."""

    def setUp(self):
        self.store = RetailStore.objects.create(
            ms_id="00000000-0000-0000-0000-0000000000df", name="Namuna",
            organization_ms_id="00000000-0000-0000-0000-0000000000a1",
            store_ms_id="00000000-0000-0000-0000-0000000000b2",
        )
        self.register = Register.objects.create(code="k9", name="Kassa-9", store=self.store)
        self.shift = Shift.objects.create(
            register=self.register, number=3, cashier="Test", opened_at=timezone.now())
        self.cash = PaymentMethod.objects.create(code="naqd", name="Naqd", is_cash=True, sort=1)

    def _make(self, number, total, receipt_number=None, kind=Sale.SALE):
        sale = Sale.objects.create(
            shift=self.shift, kind=kind, number=number, created_at=timezone.now(),
            gross_total=total, net_total=total, receipt_number=receipt_number,
            # raqami bor chek — allaqachon yozilgan, navbatga tushmaydi
            sync_status=Sale.SENT if receipt_number else Sale.NEW)
        SaleItem.objects.create(sale=sale, position=1, name="T", quantity=Decimal("1"),
                                price=total, total=total,
                                ms_product_id="00000000-0000-0000-0000-000000000101")
        Payment.objects.create(sale=sale, method=self.cash, amount=total)
        return sale

    def test_sinov_nomi_oddiy_raqamga_almashadi(self):
        from sales import sender

        class SinovNameClient(FakeClient):
            def post(self, path, payload):
                doc = super().post(path, payload)
                if path == "entity/demand":
                    doc["id"] = "aaaaaaaa-0000-0000-0000-000000000009"
                    doc["name"] = "SINOV-490acbcb1"
                return doc

        self._make(1, 1_000_00, receipt_number="1174")          # eski chek
        self._make(2, 1_000_00, receipt_number="999")           # qisqaroq, kichik
        b = self._make(3, 2_000_00)
        client = SinovNameClient()
        sender.send_due(writer=SaleWriter(client))
        b.refresh_from_db()
        self.assertEqual(b.sync_status, Sale.SENT)
        self.assertEqual(b.receipt_number, "1175")
        self.assertEqual(client.puts, [("entity/demand/aaaaaaaa-0000-0000-0000-000000000009", {"name": "1175"})])

    def test_raqamli_chek_yoq_bolsa_nom_qoladi(self):
        from sales import sender

        class SinovNameClient(FakeClient):
            def post(self, path, payload):
                doc = super().post(path, payload)
                if path == "entity/demand":
                    doc["name"] = "SINOV-490acbcb1"
                return doc

        b = self._make(1, 2_000_00)
        client = SinovNameClient()
        sender.send_due(writer=SaleWriter(client))
        b.refresh_from_db()
        self.assertEqual(b.receipt_number, "SINOV-490acbcb1")
        self.assertEqual(client.puts, [])

    def test_healer_eski_sinov_nomlarini_tuzatadi(self):
        from sales.healer import fix_test_names

        self._make(1, 1_000_00, receipt_number="1180")
        bad = self._make(2, 1_000_00, receipt_number="SINOV-490acbcb1")
        bad.ms_demand_id = "aaaaaaaa-0000-0000-0000-000000000011"
        bad.sync_status = Sale.SENT
        bad.save()
        client = FakeClient()
        self.assertEqual(fix_test_names(client), 1)
        bad.refresh_from_db()
        self.assertEqual(bad.receipt_number, "1181")
        self.assertEqual(client.puts, [("entity/demand/aaaaaaaa-0000-0000-0000-000000000011", {"name": "1181"})])
        self.assertEqual(fix_test_names(client), 0)              # qayta tegmaydi

    def test_moyskladda_band_raqam_otkazib_yuboriladi(self):
        """MoySklad'da nom unique: 1175 band bo'lsa (412, kod 3006) — 1176."""
        from moysklad.client import MoySkladError
        from sales import sender

        class Client(FakeClient):
            def post(self, path, payload):
                doc = super().post(path, payload)
                if path == "entity/demand":
                    doc["id"] = "aaaaaaaa-0000-0000-0000-000000000021"
                    doc["name"] = "SINOV-7567d353"
                return doc

            def put(self, path, payload):
                if payload.get("name") == "1175":
                    raise MoySkladError(412, errors=[{"code": 3006, "parameter": "name",
                        "error": "нарушено ограничение уникальности параметра 'name'"}])
                return super().put(path, payload)

        self._make(1, 1_000_00, receipt_number="1174")
        b = self._make(2, 2_000_00)
        client = Client()
        sender.send_due(writer=SaleWriter(client))
        b.refresh_from_db()
        self.assertEqual(b.receipt_number, "1176")
        self.assertEqual(client.puts, [("entity/demand/aaaaaaaa-0000-0000-0000-000000000021", {"name": "1176"})])


# ---------------------------------------------------------------------------
# Qaytarish asl Отгрузка'ga mos kelmasa (MoySklad 412, kod 3007) — 2026-12-19
# ---------------------------------------------------------------------------

DEMAND_ID = "99999999-9999-9999-9999-999999999999"
MILK_ID = "00000000-0000-0000-0000-000000000101"
OTHER_RETURN_ID = "77777777-7777-7777-7777-777777777777"


def _ref(entity, ms_id):
    from moysklad.client import BASE_URL
    return {"meta": {"href": f"{BASE_URL}/entity/{entity}/{ms_id}", "type": entity}}


class MismatchClient(FakeClient):
    """MoySklad Возврат'ni 3007 bilan rad etadi; asl Отгрузка'ni o'qish mumkin."""

    def __init__(self, *, sold=None, returned=None, code=3007, **kw):
        super().__init__(**kw)
        self.sold = {MILK_ID: 1} if sold is None else sold
        self.returned = returned or {}
        self.code = code

    def get(self, path, **params):
        if path == f"entity/demand/{DEMAND_ID}":
            self.gets.append((path, params))
            returns = [_ref("salesreturn", OTHER_RETURN_ID)] if self.returned else []
            return {"id": DEMAND_ID, "name": "277001", "returns": returns}
        if path == f"entity/demand/{DEMAND_ID}/positions":
            self.gets.append((path, params))
            return {"rows": [{"assortment": _ref("product", k), "quantity": q}
                             for k, q in self.sold.items()]}
        if path == f"entity/salesreturn/{OTHER_RETURN_ID}":
            self.gets.append((path, params))
            return {"id": OTHER_RETURN_ID, "name": "1450", "syncId": "aaaa"}
        if path == f"entity/salesreturn/{OTHER_RETURN_ID}/positions":
            self.gets.append((path, params))
            return {"rows": [{"assortment": _ref("product", k), "quantity": q}
                             for k, q in self.returned.items()]}
        return super().get(path, **params)

    def post(self, path, payload):
        if path == "entity/salesreturn":
            from moysklad.client import MoySkladError
            self.posts.append((path, payload))
            raise MoySkladError(412, [{
                "code": self.code,
                "error": "Ошибка валидации сохраняемого объекта: 'Ошибка при сохранении "
                         "возврата покупателя: позиция молоко не соответствует какой-либо "
                         "позиции продажи'",
            }])
        return super().post(path, payload)


class ReturnMismatchTest(TestCase):
    """Asl savdoga mos kelmagan qaytarish darhol to'xtaydi va sababi yoziladi."""

    setUp = ReturnTest.setUp
    make_sale = ReturnTest.make_sale

    def make_return(self):
        origin = self.make_sale(kind=Sale.SALE, number=1, ms_demand_id=DEMAND_ID)
        ret = self.make_sale(kind=Sale.RETURN, number=2, origin=origin)
        Payment.objects.create(sale=ret, method=self.cash, amount=50_000_00)
        return ret

    def test_avval_qaytarilgan_tovar_aniq_yoziladi(self):
        from .writer import REVIEW_PREFIX, ReturnMismatch
        ret = self.make_return()
        client = MismatchClient(returned={MILK_ID: 1})
        with self.assertRaises(ReturnMismatch) as cm:
            SaleWriter(client).send(ret)
        text = str(cm.exception)
        self.assertTrue(text.startswith(REVIEW_PREFIX))
        self.assertIn("277001", text)
        self.assertIn("avval qaytarilgan 1", text)
        self.assertIn("1450", text)
        # Pul hujjati yozilmaydi, MoySklad'ga hech narsa o'zgartirilmaydi
        self.assertEqual(client.posted("cashout"), [])
        self.assertEqual(client.puts, [])

    def test_otgruzkada_yoq_tovar(self):
        from .writer import ReturnMismatch
        ret = self.make_return()
        client = MismatchClient(sold={"00000000-0000-0000-0000-000000000999": 1})
        with self.assertRaises(ReturnMismatch) as cm:
            SaleWriter(client).send(ret)
        self.assertIn("asl Отгрузка'da yo'q", str(cm.exception))

    def test_boshqa_412_oddiy_xato_bolib_qoladi(self):
        from .writer import ReturnMismatch
        ret = self.make_return()
        client = MismatchClient(code=3000)
        with self.assertRaises(WriteError) as cm:
            SaleWriter(client).send(ret)
        self.assertNotIsInstance(cm.exception, ReturnMismatch)

    def test_tashxis_yiqilsa_ham_toxtaydi(self):
        from .writer import REVIEW_PREFIX, ReturnMismatch

        class Broken(MismatchClient):
            def get(self, path, **params):
                if path.startswith("entity/demand/"):
                    raise RuntimeError("tarmoq")
                return super().get(path, **params)

        ret = self.make_return()
        with self.assertRaises(ReturnMismatch) as cm:
            SaleWriter(Broken()).send(ret)
        self.assertTrue(str(cm.exception).startswith(REVIEW_PREFIX))
        self.assertIn("MoySklad javobi", str(cm.exception))

    def test_navbat_darhol_stuck_va_sinov_qaytarmaydi(self):
        from . import sender
        ret = self.make_return()
        status, _ = sender.send_one(SaleWriter(MismatchClient(returned={MILK_ID: 1})), ret)
        ret.refresh_from_db()
        self.assertEqual(status, "stuck")
        self.assertEqual(ret.sync_status, Sale.STUCK)
        self.assertEqual(ret.sync_attempts, 1)

        # Sinov o'tganda o'zi qaytarmaydi
        self.assertEqual(sender.requeue_stuck(auto=True), 0)
        ret.refresh_from_db()
        self.assertEqual(ret.sync_status, Sale.STUCK)

        # Panel tugmasi esa qaytaradi
        self.assertEqual(sender.requeue_stuck(), 1)
        ret.refresh_from_db()
        self.assertEqual(ret.sync_status, Sale.NEW)

    def test_oddiy_tiqilgan_chek_sinovda_qaytadi(self):
        from . import sender
        sale = self.make_sale(kind=Sale.SALE, number=5)
        Sale.objects.filter(pk=sale.pk).update(sync_status=Sale.STUCK, sync_error="MoySklad 412: price")
        self.assertEqual(sender.requeue_stuck(auto=True), 1)



# ---------------------------------------------------------------------------
# Bog'langan qaytarish asl Отгрузка narxi bilan yoziladi — 2026-12-19
# ---------------------------------------------------------------------------


class OriginPriceClient(FakeClient):
    """Asl Отгрузка qatorlari o'qiladi; Возврат javobida demand bog'lanishi bor.

    MoySklad qator summasini tiyingacha yaxlitlaydi — bu yerda pastga
    (eng og'ir holat: hujjat summasi qaytarilgan puldan kam chiqadi).
    """

    def __init__(self, *, price, product=MILK_ID, discount=0, **kw):
        super().__init__(**kw)
        self.price = price
        self.product = product
        self.discount = discount

    def get(self, path, **params):
        if path == f"entity/demand/{DEMAND_ID}/positions":
            self.gets.append((path, params))
            return {"rows": [{"assortment": _ref("product", self.product), "quantity": 2,
                              "price": self.price, "discount": self.discount}]}
        return super().get(path, **params)

    def post(self, path, payload):
        doc = super().post(path, payload)
        if path == "entity/salesreturn":
            from decimal import ROUND_FLOOR
            doc["sum"] = int(sum(
                (Decimal(str(p["price"])) * Decimal(str(p["quantity"]))).quantize(Decimal("1"), rounding=ROUND_FLOOR)
                for p in payload["positions"]
            ))
            if "demand" in payload:
                doc["demand"] = payload["demand"]
        return doc


class OriginPriceTest(TestCase):
    setUp = ReturnTest.setUp

    def make_return(self, refund=1_590_000, linked=True):
        origin = Sale.objects.create(
            shift=self.shift, kind=Sale.SALE, number=1, created_at=timezone.now(),
            gross_total=3_179_999, net_total=3_179_999,
            ms_demand_id=DEMAND_ID if linked else None,
        )
        o_item = SaleItem.objects.create(
            sale=origin, position=1, name="Sut", quantity=Decimal("2.000"),
            price=1_590_000, total=3_179_999, ms_product_id=MILK_ID,
        )
        ret = Sale.objects.create(
            shift=self.shift, kind=Sale.RETURN, number=2, created_at=timezone.now(),
            gross_total=refund, net_total=refund, origin=origin,
        )
        SaleItem.objects.create(
            sale=ret, position=1, name="Sut", quantity=Decimal("1.000"), origin_item=o_item,
            price=1_590_000, total=refund, ms_product_id=MILK_ID,
        )
        Payment.objects.create(sale=ret, method=self.cash, amount=refund)
        return ret

    def test_asl_narx_olinadi_va_pul_toliq_qaytariladi(self):
        ret = self.make_return()
        client = OriginPriceClient(price=1589999.5)
        SaleWriter(client).send(ret)

        pos = client.posted("salesreturn")[0]["positions"][0]
        self.assertEqual(pos["price"], 1589999.5)
        out = client.posted("cashout")[0]
        self.assertEqual(out["sum"], 1_590_000)          # haqiqiy qaytarilgan pul
        self.assertEqual(out["operations"][0]["linkedSum"], 1_589_999)  # hujjatdan oshmaydi
        ret.refresh_from_db()
        self.assertIsNotNone(ret.ms_demand_id)

    def test_katta_farqda_narx_almashtirilmaydi(self):
        ret = self.make_return()
        client = OriginPriceClient(price=1_000_000)
        SaleWriter(client).send(ret)
        self.assertEqual(client.posted("salesreturn")[0]["positions"][0]["price"], 1_590_000.0)

    def test_chegirmali_qator_ishlatilmaydi(self):
        ret = self.make_return()
        client = OriginPriceClient(price=1589999.5, discount=5)
        SaleWriter(client).send(ret)
        self.assertEqual(client.posted("salesreturn")[0]["positions"][0]["price"], 1_590_000.0)

    def test_boglanmagan_qaytarish_otgruzkani_oqimaydi(self):
        ret = self.make_return(linked=False)
        client = OriginPriceClient(price=1589999.5)
        SaleWriter(client).send(ret)
        self.assertFalse([g for g in client.gets if g[0].startswith("entity/demand/")])
        self.assertEqual(client.posted("salesreturn")[0]["positions"][0]["price"], 1_590_000.0)

    def test_qatorlar_oqilmasa_avvalgidek_yoziladi(self):
        class Broken(OriginPriceClient):
            def get(self, path, **params):
                if path.endswith("/positions"):
                    raise RuntimeError("tarmoq")
                return super().get(path, **params)

        ret = self.make_return()
        client = Broken(price=1589999.5)
        SaleWriter(client).send(ret)
        self.assertEqual(client.posted("salesreturn")[0]["positions"][0]["price"], 1_590_000.0)

    def test_boglanmagan_hujjatda_summa_farqi_hali_ham_xato(self):
        from .writer import SumMismatch as SM
        ret = self.make_return(linked=False)
        with self.assertRaises(SM):
            SaleWriter(FakeClient())._check_sum(
                ret, {"id": "x", "sum": ret.net_total - 1})

    def test_boglangan_hujjatda_katta_farq_xato(self):
        from .writer import SumMismatch as SM
        ret = self.make_return()
        with self.assertRaises(SM):
            SaleWriter(FakeClient())._check_sum(
                ret, {"id": "x", "sum": ret.net_total - 500, "demand": _ref("demand", DEMAND_ID)})


class DiagnosisPriceTest(TestCase):
    """Tashxis narx farqini ham ko'rsatadi."""

    setUp = ReturnTest.setUp
    make_sale = ReturnTest.make_sale
    make_return = ReturnMismatchTest.make_return

    def test_narx_farqi_yoziladi(self):
        from .writer import ReturnMismatch

        class PricedMismatch(MismatchClient):
            def get(self, path, **params):
                if path == f"entity/demand/{DEMAND_ID}/positions":
                    return {"rows": [{"assortment": _ref("product", MILK_ID), "quantity": 1,
                                      "price": 1_000_000, "discount": 0}]}
                return super().get(path, **params)

        ret = self.make_return()
        with self.assertRaises(ReturnMismatch) as cm:
            SaleWriter(PricedMismatch()).send(ret)
        self.assertIn("narx farq qiladi", str(cm.exception))
        self.assertIn("1000000", str(cm.exception))
