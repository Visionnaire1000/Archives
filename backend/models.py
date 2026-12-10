
# ------------------------------ ORDERS MODEL -----------------------------------------
class Orders(models.Model):

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )

    user = models.ForeignKey(
        Users,
        on_delete=models.CASCADE,
        related_name="orders"
    )

    address = models.ForeignKey(
        Address,
        on_delete=models.PROTECT,
        related_name="orders",
    )

    status = models.CharField(
        max_length=50,
        default="pending"
    )

    paid = models.BooleanField(
        default=False
    )

    payment_method = models.CharField(
        max_length=20,
        null=True,
        blank=True,
    )

    payment_reference = models.CharField(
        max_length=255,
        null=True,
        blank=True,
    )

    mpesa_receipt_number = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        unique=True,
    )

    # ---------------------- M-PESA REVERSAL TRACKING ----------------------
    mpesa_reversal_conversation_id = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        unique=True,
    )

    mpesa_reversal_originator_conversation_id = models.CharField(
        max_length=100,
        null=True,
        blank=True,
    )

    mpesa_reversal_status = models.CharField(
        max_length=20,
        default="not_requested",
    )

    mpesa_reversal_result_code = models.CharField(
        max_length=20,
        null=True,
        blank=True,
    )

    mpesa_reversal_result_description = models.TextField(
        null=True,
        blank=True,
    )

    mpesa_reversal_requested_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    mpesa_reversal_completed_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    created_at = models.DateTimeField(
        default=timezone.now
    )

    total_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00")
    )

    paypal_exchange_rate = models.DecimalField(
        max_digits=12,
        decimal_places=6,
        null=True,
        blank=True,
    )

    paypal_total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )

    shipped_at = models.DateTimeField(
        null=True,
        blank=True
    )

    delivered_at = models.DateTimeField(
        null=True,
        blank=True
    )

    class Meta:
        db_table = "orders"

    def calculate_total(self):

        self.total_price = sum(
            (
                item.subtotal
                if item.subtotal is not None
                else Decimal("0.00")
            )
            for item in self.order_items.all()
        ).quantize(
            Decimal("0.01")
        )

        self.save(
            update_fields=[
                "total_price"
            ]
        )

        return self.total_price

    def __str__(self):

        return f"Order {self.id}"

