import hashlib
import logging
import re
import uuid
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlsplit

import requests

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework import status

from app.models import (
    Orders,
    OrderItems,
    SpareParts,
    Address,
    CartItems,
)

from utils.tasks import (
    send_order_confirmation_email_task,
    send_order_cancellation_email_task,
)


logger = logging.getLogger(__name__)


# --------------------------- AIRTEL CONFIGURATION ---------------------------
AIRTEL_COUNTRY = "KE"
AIRTEL_CURRENCY = "KES"

AIRTEL_TIMEOUT = 30


# --------------------------- AIRTEL HELPERS ---------------------------
def get_airtel_base_url():
    base_url = str(
        getattr(
            settings,
            "AIRTEL_BASE_URL",
            "",
        ) or ""
    ).strip().rstrip("/")

    if not base_url:
        raise ValueError(
            "Airtel Money base URL is not configured."
        )

    parsed_url = urlsplit(base_url)

    allowed_hosts = {
        "openapiuat.airtelkenya.com",
        "openapi.airtelkenya.com",
        "openapiuat.airtel.africa",
        "openapi.airtel.africa",
    }

    if (
        parsed_url.scheme != "https"
        or not parsed_url.hostname
        or parsed_url.hostname.lower() not in allowed_hosts
        or parsed_url.port is not None
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.path
        or parsed_url.query
        or parsed_url.fragment
    ):
        raise ValueError(
            "Invalid Airtel Money base URL. "
            "Use the official Airtel Kenya UAT or production host."
        )

    return base_url


def log_airtel_request_destination(label, url):
    parsed_url = urlsplit(url)

    logger.info(
        "%s: host=%s path=%s",
        label,
        parsed_url.hostname,
        parsed_url.path,
    )


def normalize_airtel_phone(phone):
    if not phone:
        raise ValueError(
            "Airtel Money phone number is required."
        )

    phone = re.sub(
        r"[\s\-()]",
        "",
        str(phone).strip(),
    )

    if phone.startswith("+254"):
        phone = phone[1:]

    elif phone.startswith("0"):
        phone = f"254{phone[1:]}"

    elif not phone.startswith("254"):
        phone = f"254{phone}"

    if not re.fullmatch(r"254[17]\d{8}", phone):
        raise ValueError(
            "Enter a valid Kenyan Airtel Money phone number."
        )

    return phone


def calculate_order_total(order):
    return sum(
        (
            item.subtotal
            if item.subtotal is not None
            else Decimal("0.00")
        )
        for item in order.order_items.all()
    ).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )


def calculate_airtel_expected_amount(order):
    total_price = calculate_order_total(order)

    if total_price <= Decimal("0.00"):
        return Decimal("0.00")

    return total_price.quantize(
        Decimal("1"),
        rounding=ROUND_HALF_UP,
    )


def clear_user_cart(user):
    deleted_count, _ = CartItems.objects.filter(
        user=user
    ).delete()

    logger.info(
        "AIRTEL CART CLEAR: user=%s deleted_items=%s",
        user.id,
        deleted_count,
    )


def airtel_failure_cache_key(reference):
    reference_hash = hashlib.sha256(
        str(reference).encode("utf-8")
    ).hexdigest()

    return f"airtel_payment_failed_{reference_hash}"


def airtel_payment_status_cache_key(reference):
    reference_hash = hashlib.sha256(
        str(reference).encode("utf-8")
    ).hexdigest()

    return f"airtel_payment_status_{reference_hash}"


# --------------------------- AIRTEL OAUTH ---------------------------
def get_airtel_access_token(force_refresh=False):
    """
    Obtain and cache an Airtel Money OAuth access token.

    Airtel uses its own authentication endpoint.
    This is separate from M-PESA Daraja OAuth.
    """

    base_url = get_airtel_base_url()

    client_id = str(
        getattr(
            settings,
            "AIRTEL_CLIENT_ID",
            "",
        ) or ""
    ).strip()

    client_secret = str(
        getattr(
            settings,
            "AIRTEL_CLIENT_SECRET",
            "",
        ) or ""
    ).strip()

    if not client_id or not client_secret:
        raise ValueError(
            "Airtel Money Client ID or Client Secret is missing."
        )

    cache_key = (
        "airtel_access_token_"
        + hashlib.sha256(
            f"{base_url}:{client_id}".encode("utf-8")
        ).hexdigest()
    )

    if force_refresh:
        cache.delete(cache_key)

    else:
        cached_token = cache.get(cache_key)

        if cached_token:
            return cached_token

    token_url = (
        f"{base_url}/auth/oauth2/token"
    )

    payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "client_credentials",
    }

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    log_airtel_request_destination(
        "AIRTEL OAUTH REQUEST DESTINATION",
        token_url,
    )

    try:
        response = requests.post(
            token_url,
            json=payload,
            headers=headers,
            timeout=AIRTEL_TIMEOUT,
        )

        logger.info(
            "AIRTEL OAUTH HTTP STATUS: %s",
            response.status_code,
        )

        if not response.ok:
            logger.error(
                "AIRTEL OAUTH ERROR: status=%s body=%s",
                response.status_code,
                response.text[:2000],
            )

            raise ValueError(
                "Unable to obtain Airtel Money access token. "
                f"Airtel returned HTTP {response.status_code}."
            )

        try:
            response_data = response.json()

        except ValueError as exc:
            raise ValueError(
                "Airtel returned an invalid OAuth response."
            ) from exc

        access_token = response_data.get(
            "access_token"
        )

        if not access_token:
            logger.error(
                "AIRTEL OAUTH RESPONSE MISSING TOKEN: %s",
                response_data,
            )

            raise ValueError(
                "Airtel did not return an access token."
            )

        try:
            expires_in = int(
                response_data.get(
                    "expires_in",
                    3600,
                )
            )

        except (TypeError, ValueError):
            expires_in = 3600

        cache_timeout = max(
            60,
            min(expires_in - 60, 3540),
        )

        cache.set(
            cache_key,
            access_token,
            timeout=cache_timeout,
        )

        logger.info(
            "AIRTEL OAUTH TOKEN OBTAINED: expires_in=%s",
            expires_in,
        )

        return access_token

    except requests.RequestException as exc:
        logger.exception(
            "AIRTEL OAUTH REQUEST FAILED."
        )

        raise ValueError(
            "Could not connect to Airtel Money OAuth."
        ) from exc


def get_airtel_headers(force_refresh=False):
    access_token = get_airtel_access_token(
        force_refresh=force_refresh
    )

    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Country": AIRTEL_COUNTRY,
        "X-Currency": AIRTEL_CURRENCY,
    }


# --------------------------- AIRTEL API REQUEST ---------------------------
def airtel_api_request(
    method,
    endpoint,
    payload=None,
    params=None,
):
    """
    Send an authenticated Airtel Money API request.

    Refreshes the OAuth token once if Airtel rejects authorization.
    """

    base_url = get_airtel_base_url()

    url = f"{base_url}{endpoint}"

    log_airtel_request_destination(
        "AIRTEL API REQUEST DESTINATION",
        url,
    )

    response = None

    for attempt in range(2):
        headers = get_airtel_headers(
            force_refresh=(attempt == 1)
        )

        try:
            response = requests.request(
                method=method.upper(),
                url=url,
                json=payload,
                params=params,
                headers=headers,
                timeout=AIRTEL_TIMEOUT,
            )

        except requests.RequestException as exc:
            logger.exception(
                "AIRTEL API CONNECTION FAILED: endpoint=%s",
                endpoint,
            )

            raise ValueError(
                "Unable to connect to Airtel Money."
            ) from exc

        logger.info(
            "AIRTEL API HTTP RESPONSE: method=%s "
            "endpoint=%s status=%s",
            method,
            endpoint,
            response.status_code,
        )

        if response.status_code == 401 and attempt == 0:
            logger.warning(
                "AIRTEL TOKEN REJECTED. Refreshing token."
            )
            continue

        break

    if response is None:
        raise ValueError(
            "No response received from Airtel Money."
        )

    try:
        response_data = response.json()

    except ValueError:
        response_data = {}

    logger.info(
        "AIRTEL API RESPONSE BODY: endpoint=%s body=%s",
        endpoint,
        response.text[:2000],
    )

    if not response.ok:
        error_message = (
            response_data.get("status", {}).get("message")
            if isinstance(response_data.get("status"), dict)
            else None
        )

        error_message = (
            error_message
            or response_data.get("message")
            or response.text[:1000]
            or f"HTTP {response.status_code}"
        )

        raise ValueError(
            f"Airtel Money HTTP {response.status_code}: "
            f"{error_message}"
        )

    if not isinstance(response_data, dict):
        raise ValueError(
            "Airtel returned an invalid API response."
        )

    return response_data


# --------------------------- AIRTEL RESPONSE HELPERS ---------------------------
def get_airtel_transaction_data(response_data):
    if not isinstance(response_data, dict):
        return {}

    data = response_data.get("data", {})

    if not isinstance(data, dict):
        return {}

    transaction_data = data.get(
        "transaction",
        {},
    )

    if isinstance(transaction_data, dict):
        return transaction_data

    return {}


def get_airtel_transaction_status(response_data):
    transaction_data = get_airtel_transaction_data(
        response_data
    )

    transaction_status = str(
        transaction_data.get("status", "")
    ).strip().upper()

    if transaction_status:
        return transaction_status

    status_data = response_data.get("status", {})

    if isinstance(status_data, dict):
        return str(
            status_data.get("response_code", "")
        ).strip().upper()

    return ""


def get_airtel_error_message(response_data):
    if not isinstance(response_data, dict):
        return "Airtel Money payment failed."

    status_data = response_data.get("status", {})

    if isinstance(status_data, dict):
        return (
            status_data.get("message")
            or status_data.get("result_code")
            or "Airtel Money payment failed."
        )

    return (
        response_data.get("message")
        or "Airtel Money payment failed."
    )


# --------------------------- AIRTEL COLLECTION ---------------------------
def create_airtel_payment(order, phone):
    """
    Initiate an Airtel Money collection request.

    The customer receives a payment authorization prompt.
    The merchant must never request or transmit the customer's PIN.
    """

    amount = calculate_airtel_expected_amount(order)

    if amount <= Decimal("0.00"):
        raise ValueError(
            "Order total must be greater than zero."
        )

    transaction_id = uuid.uuid4().hex

    reference = (
        f"TT{transaction_id[:24].upper()}"
    )

    payload = {
        "reference": reference,
        "subscriber": {
            "country": AIRTEL_COUNTRY,
            "currency": AIRTEL_CURRENCY,
            "msisdn": phone,
        },
        "transaction": {
            "amount": str(amount),
            "country": AIRTEL_COUNTRY,
            "currency": AIRTEL_CURRENCY,
            "id": reference,
            "type": "MerchantPayment",
        },
    }

    endpoint = "/merchant/v1/payments/"

    logger.info(
        "AIRTEL PAYMENT INITIATION: order=%s "
        "reference=%s amount=%s phone_suffix=%s",
        order.id,
        reference,
        amount,
        phone[-4:],
    )

    response_data = airtel_api_request(
        method="POST",
        endpoint=endpoint,
        payload=payload,
    )

    transaction_data = get_airtel_transaction_data(
        response_data
    )

    response_reference = (
        transaction_data.get("id")
        or reference
    )

    transaction_status = get_airtel_transaction_status(
        response_data
    )

    if transaction_status in {
        "TF",
        "FAILED",
        "FAILURE",
    }:
        raise ValueError(
            get_airtel_error_message(response_data)
        )

    logger.info(
        "AIRTEL PAYMENT REQUEST ACCEPTED: order=%s "
        "reference=%s transaction_status=%s",
        order.id,
        response_reference,
        transaction_status,
    )

    return {
        "reference": reference,
        "transaction_id": response_reference,
        "status": transaction_status or "PENDING",
        "message": (
            transaction_data.get("message")
            or "Airtel Money payment request initiated."
        ),
        "amount": str(amount),
    }


# --------------------------- AIRTEL TRANSACTION STATUS ---------------------------
def check_airtel_transaction_status(transaction_id):
    if not transaction_id:
        raise ValueError(
            "Airtel transaction ID is required."
        )

    endpoint = (
        "/standard/v1/payments/"
        f"{transaction_id}"
    )

    response_data = airtel_api_request(
        method="GET",
        endpoint=endpoint,
    )

    transaction_data = get_airtel_transaction_data(
        response_data
    )

    if not transaction_data:
        raise ValueError(
            "Airtel did not return transaction details."
        )

    return response_data


# --------------------------- PAYMENT STATE HELPERS ---------------------------
def mark_airtel_order_as_paid(
    order_id,
    payment_reference,
):
    with transaction.atomic():
        order = (
            Orders.objects
            .select_for_update()
            .select_related("user")
            .prefetch_related("order_items")
            .get(pk=order_id)
        )

        if order.payment_method != "airtel":
            raise ValueError(
                "This order was not created using Airtel Money."
            )

        if (
            order.payment_reference
            and order.payment_reference != payment_reference
        ):
            raise ValueError(
                "Airtel payment reference does not match order."
            )

        if order.paid:
            logger.info(
                "AIRTEL ORDER ALREADY PAID: order=%s",
                order.id,
            )

            cache.delete(
                airtel_failure_cache_key(payment_reference)
            )

            return order

        total_price = calculate_order_total(order)

        if total_price <= Decimal("0.00"):
            raise ValueError(
                "Order total must be greater than zero."
            )

        order.total_price = total_price
        order.paid = True

        update_fields = [
            "total_price",
            "paid",
        ]

        if payment_reference:
            order.payment_reference = payment_reference
            update_fields.append("payment_reference")

        order.save(
            update_fields=update_fields
        )

        clear_user_cart(order.user)

        customer_email = order.user.email
        order_id_value = str(order.id)
        payment_method = order.payment_method

        transaction.on_commit(
            lambda: send_order_confirmation_email_task.delay(
                customer_email,
                order_id_value,
                total_price,
                payment_method,
            ),
            robust=True,
        )

        cache.delete(
            airtel_failure_cache_key(payment_reference)
        )

        cache.set(
            airtel_payment_status_cache_key(payment_reference),
            "SUCCESS",
            timeout=86400,
        )

        logger.info(
            "AIRTEL ORDER PAYMENT SUCCESS: "
            "order=%s reference=%s total=%s",
            order.id,
            payment_reference,
            total_price,
        )

        return order


def mark_airtel_order_as_failed(
    order_id,
    payment_reference,
    error_message=None,
):
    order = Orders.objects.get(
        pk=order_id
    )

    if order.paid:
        logger.info(
            "Ignoring failed Airtel callback for "
            "already-paid order %s",
            order_id,
        )

        return order

    cache.set(
        airtel_failure_cache_key(payment_reference),
        {
            "failed": True,
            "order_id": str(order_id),
            "message": (
                error_message
                or "Airtel Money payment was not completed."
            ),
        },
        timeout=86400,
    )

    cache.set(
        airtel_payment_status_cache_key(payment_reference),
        "FAILED",
        timeout=86400,
    )

    logger.warning(
        "AIRTEL PAYMENT FAILED: order=%s reference=%s message=%s",
        order_id,
        payment_reference,
        error_message,
    )

    return order


def find_airtel_order_for_callback(transaction_id):
    if not transaction_id:
        return None

    return (
        Orders.objects
        .select_related("user")
        .prefetch_related("order_items")
        .filter(
            payment_reference=transaction_id,
            payment_method="airtel",
        )
        .first()
    )


# --------------------------- CALLBACK VALIDATION ---------------------------
def validate_airtel_callback_token(request):
    """
    Optionally validate a secret token included in the
    registered Airtel callback URL.

    Configure AIRTEL_CALLBACK_TOKEN in settings and register
    the callback URL with ?token=YOUR_SECRET.
    """

    expected_token = str(
        getattr(
            settings,
            "AIRTEL_CALLBACK_TOKEN",
            "",
        ) or ""
    ).strip()

    if not expected_token:
        logger.warning(
            "AIRTEL CALLBACK TOKEN NOT CONFIGURED. "
            "Use Airtel's portal callback authentication where available."
        )

        return True

    received_token = str(
        request.query_params.get("token", "")
    ).strip()

    return (
        bool(received_token)
        and hashlib.sha256(
            received_token.encode("utf-8")
        ).digest()
        == hashlib.sha256(
            expected_token.encode("utf-8")
        ).digest()
    )


def get_airtel_callback_transaction_id(callback_data):
    if not isinstance(callback_data, dict):
        return None

    transaction_data = callback_data.get(
        "transaction",
        {},
    )

    if isinstance(transaction_data, dict):
        transaction_id = transaction_data.get("id")

        if transaction_id:
            return str(transaction_id)

    data = callback_data.get("data", {})

    if isinstance(data, dict):
        transaction_data = data.get(
            "transaction",
            {},
        )

        if isinstance(transaction_data, dict):
            transaction_id = transaction_data.get("id")

            if transaction_id:
                return str(transaction_id)

    return (
        callback_data.get("transactionId")
        or callback_data.get("transaction_id")
    )


def airtel_callback_response():
    return Response(
        {
            "success": True,
            "message": "Airtel callback received.",
        },
        status=status.HTTP_200_OK,
    )


# --------------------------- PROCESS AIRTEL CALLBACK ---------------------------
def process_airtel_payment_callback(callback_data):
    if not isinstance(callback_data, dict):
        logger.error(
            "AIRTEL CALLBACK INVALID DATA"
        )

        return False

    transaction_id = get_airtel_callback_transaction_id(
        callback_data
    )

    if not transaction_id:
        logger.error(
            "AIRTEL CALLBACK MISSING TRANSACTION ID: %s",
            callback_data,
        )

        return False

    order = find_airtel_order_for_callback(
        transaction_id
    )

    if order is None:
        logger.error(
            "AIRTEL CALLBACK ORDER NOT FOUND: transaction=%s",
            transaction_id,
        )

        return False

    if order.paid:
        logger.info(
            "AIRTEL DUPLICATE CALLBACK: order=%s",
            order.id,
        )

        return True

    logger.info(
        "AIRTEL CALLBACK RECEIVED: order=%s transaction=%s",
        order.id,
        transaction_id,
    )

    try:
        response_data = check_airtel_transaction_status(
            transaction_id
        )

    except ValueError:
        logger.exception(
            "AIRTEL CALLBACK STATUS VERIFICATION FAILED: "
            "order=%s transaction=%s",
            order.id,
            transaction_id,
        )

        return False

    transaction_data = get_airtel_transaction_data(
        response_data
    )

    transaction_status = str(
        transaction_data.get("status", "")
    ).strip().upper()

    logger.info(
        "AIRTEL VERIFIED CALLBACK STATUS: "
        "order=%s transaction=%s status=%s",
        order.id,
        transaction_id,
        transaction_status,
    )

    if transaction_status == "TS":
        try:
            callback_amount = transaction_data.get(
                "amount"
            )

            if callback_amount is not None:
                received_amount = Decimal(
                    str(callback_amount)
                )

                expected_amount = calculate_airtel_expected_amount(
                    order
                )

                if received_amount != expected_amount:
                    logger.error(
                        "AIRTEL AMOUNT MISMATCH: "
                        "order=%s expected=%s received=%s",
                        order.id,
                        expected_amount,
                        received_amount,
                    )

                    return False

            mark_airtel_order_as_paid(
                order.id,
                payment_reference=transaction_id,
            )

            logger.info(
                "AIRTEL PAYMENT COMPLETED: order=%s transaction=%s",
                order.id,
                transaction_id,
            )

            return True

        except Exception:
            logger.exception(
                "AIRTEL PAYMENT UPDATE FAILED: "
                "order=%s transaction=%s",
                order.id,
                transaction_id,
            )

            return False

    if transaction_status == "TF":
        mark_airtel_order_as_failed(
            order.id,
            transaction_id,
            get_airtel_error_message(response_data),
        )

        return True

    logger.info(
        "AIRTEL PAYMENT STILL PENDING: "
        "order=%s transaction=%s status=%s",
        order.id,
        transaction_id,
        transaction_status,
    )

    return True


# --------------------------- AIRTEL CALLBACK VIEW ---------------------------
class AirtelCallbackView(APIView):

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        if not validate_airtel_callback_token(request):
            logger.warning(
                "AIRTEL CALLBACK REJECTED: invalid callback token"
            )

            return Response(
                {"error": "Unauthorized callback"},
                status=status.HTTP_403_FORBIDDEN,
            )

        callback_data = request.data or {}

        try:
            processed = process_airtel_payment_callback(
                callback_data
            )

            if not processed:
                return Response(
                    {
                        "success": False,
                        "message": "Unable to process Airtel callback.",
                    },
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        except Exception:
            logger.exception(
                "AIRTEL CALLBACK PROCESSING ERROR"
            )

            return Response(
                {
                    "success": False,
                    "message": "Airtel callback processing failed.",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return airtel_callback_response()


# --------------------------- CREATE AIRTEL CHECKOUT ---------------------------
class CreateAirtelSessionView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request):
        data = request.data or {}

        current_user = request.user

        items = data.get("items", [])

        mobile_money_phone = data.get(
            "phone_number"
        )

        if not isinstance(items, list) or not items:
            return Response(
                {
                    "error": "Cart is empty or invalid."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            phone = normalize_airtel_phone(
                mobile_money_phone
            )

        except ValueError as exc:
            return Response(
                {
                    "error": str(exc)
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            address = Address.objects.get(
                user=current_user
            )

        except Address.DoesNotExist:
            return Response(
                {
                    "error": "Customer address not found."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                order = Orders.objects.create(
                    user=current_user,
                    address=address,
                    paid=False,
                    payment_method="airtel",
                    status="pending",
                    total_price=Decimal("0.00"),
                )

                for item in items:
                    if not isinstance(item, dict):
                        raise ValueError(
                            "Each item must be an object."
                        )

                    sparepart_id = item.get(
                        "sparepart_id"
                    )

                    if not sparepart_id:
                        raise ValueError(
                            "Missing sparepart_id."
                        )

                    try:
                        sparepart = SpareParts.objects.get(
                            pk=sparepart_id
                        )

                    except SpareParts.DoesNotExist as exc:
                        raise ValueError(
                            f"Spare part {sparepart_id} was not found."
                        ) from exc

                    try:
                        quantity = int(
                            item.get("quantity", 1)
                        )

                    except (ValueError, TypeError) as exc:
                        raise ValueError(
                            "Quantity must be an integer."
                        ) from exc

                    if quantity <= 0:
                        raise ValueError(
                            "Quantity must be positive."
                        )

                    sparepart.calculate_discount()

                    unit_price = (
                        sparepart.marked_price
                        - sparepart.discount_amount
                    ).quantize(
                        Decimal("0.01"),
                        rounding=ROUND_HALF_UP,
                    )

                    if unit_price <= Decimal("0.00"):
                        raise ValueError(
                            "Invalid spare part price."
                        )

                    subtotal = (
                        unit_price * quantity
                    ).quantize(
                        Decimal("0.01"),
                        rounding=ROUND_HALF_UP,
                    )

                    OrderItems.objects.create(
                        order=order,
                        sparepart=sparepart,
                        quantity=quantity,
                        unit_price=unit_price,
                        subtotal=subtotal,
                    )

                order.total_price = calculate_order_total(
                    order
                )

                if order.total_price <= Decimal("0.00"):
                    raise ValueError(
                        "Order total must be greater than zero."
                    )

                order.save(
                    update_fields=["total_price"]
                )

        except ValueError as exc:
            return Response(
                {
                    "error": str(exc)
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        except Exception:
            logger.exception(
                "AIRTEL ORDER CREATION FAILED"
            )

            return Response(
                {
                    "error": "Failed to create Airtel Money order."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        try:
            payment_data = create_airtel_payment(
                order,
                phone,
            )

            transaction_id = payment_data[
                "transaction_id"
            ]

            order.payment_reference = transaction_id

            order.save(
                update_fields=["payment_reference"]
            )

            cache.set(
                airtel_payment_status_cache_key(
                    transaction_id
                ),
                "PENDING",
                timeout=86400,
            )

        except ValueError as exc:
            logger.exception(
                "AIRTEL PAYMENT INITIATION FAILED: order=%s",
                order.id,
            )

            return Response(
                {
                    "success": False,
                    "order_id": str(order.id),
                    "status": order.status,
                    "error": str(exc),
                    "message": (
                        "The Airtel Money payment request "
                        "could not be confirmed. "
                        "Check the payment status before retrying."
                    ),
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        except Exception:
            logger.exception(
                "UNEXPECTED AIRTEL PAYMENT ERROR: order=%s",
                order.id,
            )

            return Response(
                {
                    "success": False,
                    "order_id": str(order.id),
                    "status": order.status,
                    "error": "Unable to initiate Airtel Money payment.",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                "success": True,
                "order_id": str(order.id),
                "reference": transaction_id,
                "status": "pending",
                "payment_method": "airtel",
                "message": (
                    payment_data.get("message")
                    or (
                        "Check your Airtel Money phone "
                        "and authorize the payment."
                    )
                ),
            },
            status=status.HTTP_200_OK,
        )


# --------------------------- VERIFY AIRTEL PAYMENT ---------------------------
class VerifyAirtelSessionView(APIView):

    permission_classes = [IsAuthenticated]

    def get(self, request, reference):
        if not reference:
            return Response(
                {
                    "error": "Missing payment reference."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            order = Orders.objects.get(
                payment_reference=reference,
                user=request.user,
                payment_method="airtel",
            )

        except Orders.DoesNotExist:
            return Response(
                {
                    "error": "Airtel payment order not found."
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        if order.paid:
            cache.delete(
                airtel_failure_cache_key(reference)
            )

            return Response(
                {
                    "success": True,
                    "paid": True,
                    "failed": False,
                    "status": order.status,
                    "order_id": str(order.id),
                    "reference": reference,
                    "payment_method": "airtel",
                    "message": "Payment completed successfully.",
                },
                status=status.HTTP_200_OK,
            )

        failure_data = cache.get(
            airtel_failure_cache_key(reference)
        )

        if failure_data and failure_data.get("failed"):
            return Response(
                {
                    "success": False,
                    "paid": False,
                    "failed": True,
                    "status": order.status,
                    "order_id": str(order.id),
                    "reference": reference,
                    "payment_method": "airtel",
                    "message": (
                        failure_data.get("message")
                        or "Airtel Money payment was not completed."
                    ),
                },
                status=status.HTTP_200_OK,
            )

        try:
            response_data = check_airtel_transaction_status(
                reference
            )

            transaction_data = get_airtel_transaction_data(
                response_data
            )

            transaction_status = str(
                transaction_data.get("status", "")
            ).strip().upper()

        except ValueError:
            logger.exception(
                "AIRTEL PAYMENT VERIFICATION REQUEST FAILED: "
                "order=%s reference=%s",
                order.id,
                reference,
            )

            transaction_status = ""

        if transaction_status == "TS":
            callback_amount = transaction_data.get(
                "amount"
            )

            if callback_amount is not None:
                try:
                    received_amount = Decimal(
                        str(callback_amount)
                    )

                    expected_amount = calculate_airtel_expected_amount(
                        order
                    )

                    if received_amount != expected_amount:
                        logger.error(
                            "AIRTEL VERIFICATION AMOUNT MISMATCH: "
                            "order=%s expected=%s received=%s",
                            order.id,
                            expected_amount,
                            received_amount,
                        )

                        return Response(
                            {
                                "success": False,
                                "paid": False,
                                "failed": False,
                                "status": order.status,
                                "order_id": str(order.id),
                                "reference": reference,
                                "payment_method": "airtel",
                                "message": (
                                    "Payment amount verification failed."
                                ),
                            },
                            status=status.HTTP_200_OK,
                        )

                except (ValueError, TypeError, ArithmeticError):
                    logger.exception(
                        "AIRTEL VERIFICATION AMOUNT VALIDATION FAILED"
                    )

                    return Response(
                        {
                            "success": False,
                            "paid": False,
                            "failed": False,
                            "status": order.status,
                            "order_id": str(order.id),
                            "reference": reference,
                            "payment_method": "airtel",
                            "message": (
                                "Unable to validate payment amount."
                            ),
                        },
                        status=status.HTTP_200_OK,
                    )

            try:
                mark_airtel_order_as_paid(
                    order.id,
                    payment_reference=reference,
                )

            except Exception:
                logger.exception(
                    "AIRTEL VERIFICATION PAYMENT UPDATE FAILED: "
                    "order=%s",
                    order.id,
                )

                return Response(
                    {
                        "success": False,
                        "paid": False,
                        "failed": False,
                        "status": order.status,
                        "order_id": str(order.id),
                        "reference": reference,
                        "payment_method": "airtel",
                        "message": (
                            "Payment was received but order "
                            "confirmation is being processed."
                        ),
                    },
                    status=status.HTTP_200_OK,
                )

            return Response(
                {
                    "success": True,
                    "paid": True,
                    "failed": False,
                    "status": order.status,
                    "order_id": str(order.id),
                    "reference": reference,
                    "payment_method": "airtel",
                    "message": "Payment completed successfully.",
                },
                status=status.HTTP_200_OK,
            )

        if transaction_status == "TF":
            error_message = get_airtel_error_message(
                response_data
            )

            mark_airtel_order_as_failed(
                order.id,
                reference,
                error_message,
            )

            return Response(
                {
                    "success": False,
                    "paid": False,
                    "failed": True,
                    "status": order.status,
                    "order_id": str(order.id),
                    "reference": reference,
                    "payment_method": "airtel",
                    "message": error_message,
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                "success": False,
                "paid": False,
                "failed": False,
                "status": order.status,
                "order_id": str(order.id),
                "reference": reference,
                "payment_method": "airtel",
                "message": (
                    "Waiting for Airtel Money payment confirmation. "
                    "Complete the payment on your phone."
                ),
            },
            status=status.HTTP_200_OK,
        )
