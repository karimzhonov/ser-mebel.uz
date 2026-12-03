from typing import Type

from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _
from djmoney.models.fields import MoneyField
from filer.fields.folder import FilerFolderField
from filer.models.foldermodels import Folder
from phonenumber_field.modelfields import PhoneNumberField
from simple_history.models import HistoricalRecords

from core.exceptions import ServiceError
from core.utils import create_folder

from .constants import (
    ORDER_CHANGE_STATUS_PERMISSION,
    ORDER_REVERSE_STATUS_PERMISSION,
    ORDER_VIEW_PRICE_PERMISSION,
    OrderStatus,
)
from .managers import OrderManager
from .services import resolve_order_status_on_save


class Factory(models.Model):
    """Производственная площадка, на которой делается заказ."""

    name = models.CharField(max_length=255, unique=True, verbose_name="Название")
    address = models.CharField(max_length=255, blank=True, default="", verbose_name="Адрес")
    # Same field type as oauth.User.phone / client.Client.phone.
    phone = PhoneNumberField(blank=True, region="UZ", verbose_name="Телефон")
    ordering = models.IntegerField(default=0, verbose_name="Порядковый номер")

    class Meta:
        verbose_name = "Завод"
        verbose_name_plural = "Заводы"
        ordering = ["ordering", "name"]

    def __str__(self):
        return self.name


class Order(models.Model):
    id = models.BigAutoField(primary_key=True)
    # null=True only to bootstrap new rows (see save()) before a number is assigned;
    # always populated after the first save — see save() below.
    order_number = models.PositiveIntegerField(
        unique=True, db_index=True, null=True, blank=False, verbose_name=_("ID")
    )
    desc = models.TextField(_("Описание"), null=True, blank=True)
    price = MoneyField(max_digits=12, null=True, verbose_name="Вся сумма")
    lost_money = MoneyField(max_digits=12, null=True, verbose_name="Полученная сумма")
    discount = models.FloatField(default=0, verbose_name="Скидка")

    status = models.CharField(
        max_length=32,
        choices=OrderStatus.choices,
        default=OrderStatus.CREATED,
        verbose_name="Статус",
        db_index=True,
    )
    client = models.ForeignKey("client.Client", models.CASCADE, null=True, verbose_name="Клиент")
    metering = models.OneToOneField(
        "metering.Metering", models.CASCADE, blank=True, null=True, verbose_name="Замеры"
    )

    reception_date = models.DateField(verbose_name="Дата получение")
    end_date = models.DateField(verbose_name="Дата сдачи", null=True, blank=True)

    address = models.CharField(max_length=255, verbose_name="Адрес")
    address_link = models.URLField(
        max_length=1000, blank=True, null=True, verbose_name="Ссылка на яндекс карты"
    )
    lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    lon = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)

    design_type = models.ForeignKey(
        "design.DesignType", models.CASCADE, null=True, verbose_name="Дизайн"
    )
    # PROTECT: a factory that still has orders must not be deletable out from under
    # them. Back-filled to DEFAULT_FACTORY_NAME for pre-existing rows (migration 0023).
    factory = models.ForeignKey(Factory, models.PROTECT, verbose_name="Завод")
    folder = FilerFolderField(
        on_delete=models.SET_NULL, related_name="order_folder", null=True, blank=True
    )

    history = HistoricalRecords(excluded_fields=["price", "lost_money"])
    objects = OrderManager()

    class Meta:
        verbose_name = "Заказ"
        verbose_name_plural = "Заказы"

        permissions = [
            (ORDER_CHANGE_STATUS_PERMISSION, "Order change status"),
            (ORDER_REVERSE_STATUS_PERMISSION, "Order reverse status"),
            (ORDER_VIEW_PRICE_PERMISSION, "Order price view"),
        ]

    def client_phone(self):
        return self.client.phone if self.client else None

    def __str__(self):
        return str(self.client)

    @property
    def total_price(self):
        return self.price * (1 - self.discount / 100)

    @property
    def other_money(self):
        """Ostatks — how much of the order is still unpaid.

        Delegates to the one implementation in order/admin_display.py, which returns
        "-" instead of raising when price/lost_money is missing or the two are in
        different currencies."""
        from .admin_display import order_money_left_display

        return order_money_left_display(self)

    def change_status(self, status):
        self.set_status(status)
        self.after_status_change(status)

    def set_status(self, status):
        """Only the status write (no SMS, no hooks): for callers that hold the row lock
        and run `after_status_change` once the transaction block is left."""
        self.status = status
        self.save(update_fields=["status"])

    def after_status_change(self, status):
        """The side effects of a status change: the SMS and the section hooks."""
        self.send_sms()
        if status == OrderStatus.ASSEMBLY:
            from .assembly.services import on_order_assembly

            on_order_assembly(self)
        if status == OrderStatus.DETAILING:
            from .detailing.services import on_order_detailing

            on_order_detailing(self)

    def send_sms(self):
        from .services import send_order_status_sms

        send_order_status_sms(self)

    def _guard_cancel_transition(self, update_fields) -> None:
        """An order enters «Отменён» only through order.services.cancel_order (flag
        `_cancelling`) and leaves it only through restore_order (flag `_restoring`): no
        other save (admin form, a stale instance in some service) may change it."""
        if update_fields is not None and "status" not in update_fields:
            return
        cancelling = getattr(self, "_cancelling", False)
        restoring = getattr(self, "_restoring", False)
        if self._state.adding:
            current = None
        else:
            current = Order.objects.filter(pk=self.pk).values_list("status", flat=True).first()
        if current == self.status:
            return
        if self.status == OrderStatus.CANCELLED and not cancelling:
            raise ServiceError("Buyurtmani faqat «Bekor qilish» tugmasi bilan bekor qilasiz")
        if current == OrderStatus.CANCELLED and not restoring:
            raise ServiceError("Buyurtma bekor qilingan — avval tiklang")

    def save(self, *args, **kwargs):
        resolve_order_status_on_save(self)
        self._guard_cancel_transition(kwargs.get("update_fields"))
        if self.pk is None and not self.order_number:
            # Auto-number = last assigned order_number + 1, not the pk (pk can have
            # gaps from deleted orders). Manual entry is blocked on the add form
            # (order_number isn't in OrderAdmin's add_fieldsets); editable afterwards
            # from the change form.
            last_number = Order.objects.aggregate(models.Max("order_number"))["order_number__max"]
            self.order_number = (last_number or 0) + 1
        super().save(*args, **kwargs)


class OrderCancellation(models.Model):
    """«Bekor qilish» of an order (owner only): why, from which status, and the client's
    prepayment that went back. The numbers are a snapshot taken before the refund was
    booked (so'm). A row with restored_at set is history; at most one is open per order."""

    order = models.ForeignKey(Order, models.CASCADE, related_name="cancellations")
    from_status = models.CharField(max_length=32)
    reason = models.TextField()
    cancelled_at = models.DateTimeField(auto_now_add=True)
    cancelled_by = models.ForeignKey(
        "oauth.User", models.SET_NULL, null=True, blank=True, related_name="+"
    )
    paid_uzs = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    spent_uzs = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    suggested_refund = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    # what really went back to the client, so'm (0 = nothing returned)
    refund_amount = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    refund_currency = models.CharField(max_length=3, default="UZS")
    refund_orig = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    refund_operation = models.ForeignKey(
        "accounting.Operation", models.SET_NULL, null=True, blank=True, related_name="+"
    )
    restored_at = models.DateTimeField(null=True, blank=True)
    restored_by = models.ForeignKey(
        "oauth.User", models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        ordering = ["-cancelled_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["order"],
                condition=models.Q(restored_at__isnull=True),
                name="uniq_open_order_cancellation",
            )
        ]

    def __str__(self):
        return f"#{self.order_id} bekor qilingan"


@receiver(post_save, sender=Order)
def replace_order_folders(sender: Type[Order], instance: Order, created, **kwargs):
    from metering.constants import MeteringStatus

    if instance.metering is None:
        return
    # A metering may have no design (none was assigned, or an old order made in the
    # admin): saving such an order must not fail.
    design = getattr(instance.metering, "design", None)
    if design is not None:
        design.confirm = True
        design.save(update_fields=["confirm"])
    if not created:
        return
    folder = create_folder(instance, "Заказ")
    instance.metering.folder.name = "Замеры"
    instance.metering.folder.parent = folder
    instance.metering.folder.save()
    instance.metering.status = MeteringStatus.sold_out
    instance.metering.save(update_fields=["status"])
    Folder.objects.filter(parent=instance.metering.folder).update(parent=folder)
