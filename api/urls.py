from django.urls import path

from . import ilova, views

app_name = "api"

urlpatterns = [
    path("connect", views.connect, name="connect"),
    path("login", views.login, name="login"),
    path("session/resume", views.session_resume, name="session-resume"),
    path("logout", views.logout, name="logout"),
    path("hello", views.hello, name="hello"),
    path("version", views.version, name="version"),
    path("update/download", views.update_download, name="update-download"),
    # Yangi versiyani skript orqali chiqarish (maxfiy kalit bilan, CSRF'siz)
    path("release/upload", views.release_upload, name="release-upload"),
    path("catalog", views.catalog, name="catalog"),
    path("catalog/refresh", views.catalog_refresh, name="catalog-refresh"),
    path("customers", views.customers, name="customers"),
    path("customers/create", views.create_customer, name="customer-create"),
    path("customers/birthday", views.customer_birthday, name="customer-birthday"),
    path("customers/sms-consent", views.customer_sms_consent, name="customer-sms-consent"),
    # «Sevimli Go» ilovasidan ro'yxatdan o'tgan mijoz (api/ilova.py)
    path("ilova/mijoz", ilova.mijoz, name="ilova-mijoz"),
    path("shift/open", views.shift_open, name="shift-open"),
    path("shift/close", views.shift_close, name="shift-close"),
    path("shift/report", views.shift_report, name="shift-report"),
    path("cash", views.cash_operation, name="cash"),
    path("sales", views.create_sale, name="sales"),
    path("sales/returnable", views.returnable_sales, name="returnable"),
]
