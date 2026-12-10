import base64
import hashlib
import logging
import re
import time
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


# --------------------------- M-PESA HELPERS ---------------------------
def get_mpesa_base_url():
    base_url = getattr(settings, "MPESA_BASE_URL", "")

    if not base_url:
        raise ValueError("M-PESA base URL is not configured")

    base_url = str(base_url).strip().rstrip("/")
    parsed_url = urlsplit(base_url)

    allowed_hosts = {
        "sandbox.safaricom.co.ke",
        "api.safaricom.co.ke",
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
            "Invalid M-PESA base URL. Use either "
            "https://sandbox.safaricom.co.ke or "
            "https://api.safaricom.co.ke"
        )

    return base_url


def log_mpesa_request_destination(label, url):
    parsed_url = urlsplit(url)

    logger.info(
        "%s: host=%s path=%s",
        label,
        parsed_url.hostname,
        parsed_url.path,
    )


def get_mpesa_access_token(force_refresh=False):
    """
    Obtain and cache a Daraja OAuth access token.

    If force_refresh=True, discard the cached token and request a new one.
    """

    base_url = get_mpesa_base_url()

    consumer_key = str(
        getattr(settings, "MPESA_CONSUMER_KEY", "") or ""
    ).strip()

    consumer_secret = str(
        getattr(settings, "MPESA_CONSUMER_SECRET", "") or ""
    ).strip()

    if not consumer_key or not consumer_secret:
        raise ValueError(
            "M-PESA consumer key or consumer secret is missing."
        )

    cache_key = (
        "mpesa_access_token_"
        + hashlib.sha256(
            f"{base_url}:{consumer_key}".encode("utf-8")
        ).hexdigest()
    )

    if force_refresh:
        cache.delete(cache_key)
    else:
        cached_token = cache.get(cache_key)

        if cached_token:
            return cached_token

    credentials = base64.b64encode(
        f"{consumer_key}:{consumer_secret}".encode("utf-8")
    ).decode("utf-8")

    oauth_url = (
        f"{base_url}/oauth/v1/generate"
        "?grant_type=client_credentials"
    )

    headers = {
        "Authorization": f"Basic {credentials}",
        "Accept": "application/json",
    }

    try:
        response = requests.get(
            oauth_url,
            headers=headers,
            timeout=30,
        )

        logger.info(
            "M-PESA OAUTH HTTP STATUS: %s",
            response.status_code,
        )

        if not response.ok:
            logger.error(
                "M-PESA OAUTH ERROR: %s",
                response.text[:2000],
            )

            raise ValueError(
                "Unable to obtain M-PESA access token. "
                f"Safaricom returned HTTP {response.status_code}."
            )

        try:
            response_data = response.json()
        except ValueError as exc:
            raise ValueError(
                "Safaricom returned an invalid OAuth response."
            ) from exc

        access_token = response_data.get("access_token")

        if not access_token:
            logger.error(
                "M-PESA OAUTH RESPONSE MISSING TOKEN: %s",
                response_data,
            )

            raise ValueError(
                "Safaricom did not return an access token."
            )

        try:
            expires_in = int(response_data.get("expires_in", 3600))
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

        return access_token

    except requests.RequestException as exc:
        logger.exception(
            "M-PESA OAUTH REQUEST FAILED."
        )

        raise ValueError(
            "Could not connect to Safaricom OAuth."
        ) from exc


def get_mpesa_headers(force_refresh=False):
    """
    Generate headers for authenticated Daraja API requests.
    """

    access_token = get_mpesa_access_token(
        force_refresh=force_refresh
    )

    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def get_mpesa_timestamp():
    return timezone.localtime().strftime("%Y%m%d%H%M%S")


def normalize_phone(phone):
    if not phone:
        raise ValueError("Phone number is required")

    phone = re.sub(r"[\s\-()]", "", str(phone).strip())

    if phone.startswith("+254"):
        phone = phone[1:]
    elif phone.startswith("0"):
        phone = f"254{phone[1:]}"
    elif not phone.startswith("254"):
        raise ValueError("Enter a valid Kenyan phone number")

    if not re.fullmatch(r"254[17]\d{8}", phone):
        raise ValueError("Enter a valid Kenyan phone number")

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


def calculate_mpesa_expected_amount(order):
    total_price = calculate_order_total(order)

    if total_price <= Decimal("0.00"):
        return 0

    return int(
        total_price.quantize(
            Decimal("1"),
            rounding=ROUND_HALF_UP,
        )
    )


def generate_mpesa_password(timestamp):
    shortcode = getattr(settings, "MPESA_SHORTCODE", None)
    passkey = getattr(settings, "MPESA_PASSKEY", None)

    if not shortcode or not passkey:
        raise ValueError(
            "M-PESA shortcode and passkey must be configured"
        )

    return base64.b64encode(
        f"{shortcode}{passkey}{timestamp}".encode("utf-8")
    ).decode("utf-8")


def clear_user_cart(user):
    deleted_count, _ = CartItems.objects.filter(user=user).delete()

    logger.info(
        "M-PESA cart clear: user=%s deleted_items=%s",
        user.id,
        deleted_count,
    )


# --------------------------- PAYMENT STATE HELPERS ---------------------------
def mpesa_failure_cache_key(reference):
    reference_hash = hashlib.sha256(
        str(reference).encode("utf-8")
    ).hexdigest()

    return f"mpesa_payment_failed_{reference_hash}"


def mark_order_as_paid(
    order_id,
    payment_reference=None,
    mpesa_receipt_number=None,
):
    with transaction.atomic():
        order = (
            Orders.objects
            .select_for_update()
            .select_related("user")
            .prefetch_related("order_items")
            .get(pk=order_id)
        )

        if (
            order.payment_reference
            and payment_reference
            and order.payment_reference != payment_reference
        ):
            raise ValueError("Payment reference does not match order")

        if order.paid:
            logger.info(
                "M-PESA order %s was already marked as paid",
                order.id,
            )

            if payment_reference:
                cache.delete(
                    mpesa_failure_cache_key(payment_reference)
                )

            return order

        total_price = calculate_order_total(order)

        if total_price <= Decimal("0.00"):
            raise ValueError("Order total must be greater than zero")

        order.total_price = total_price
        order.paid = True

        update_fields = ["total_price", "paid"]

        if payment_reference:
            order.payment_reference = payment_reference
            update_fields.append("payment_reference")

        if mpesa_receipt_number:
            order.mpesa_receipt_number = mpesa_receipt_number
            update_fields.append("mpesa_receipt_number")

        order.save(update_fields=update_fields)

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

        if payment_reference:
            cache.delete(
                mpesa_failure_cache_key(payment_reference)
            )

        logger.info(
            "M-PESA ORDER PAYMENT SUCCESS: order=%s reference=%s receipt=%s total=%s",
            order.id,
            payment_reference,
            mpesa_receipt_number,
            total_price,
        )

        return order


def mark_order_as_failed(order_id, payment_reference):
    order = Orders.objects.get(pk=order_id)

    if order.paid:
        logger.info(
            "Ignoring failed callback for already-paid order %s",
            order_id,
        )
        return order

    cache.set(
        mpesa_failure_cache_key(payment_reference),
        {
            "failed": True,
            "order_id": str(order_id),
        },
        timeout=86400,
    )

    logger.info(
        "M-PESA payment attempt failed: order=%s reference=%s",
        order_id,
        payment_reference,
    )

    return order


# --------------------------- STK PUSH INITIATION ---------------------------
def create_mpesa_stk_push(order, phone):
    shortcode = str(
        getattr(settings, "MPESA_SHORTCODE", "")
    ).strip()

    callback_url = str(
        getattr(settings, "MPESA_CALLBACK_URL", "")
    ).strip()

    if not shortcode or not callback_url:
        raise ValueError(
            "M-PESA shortcode and callback URL must be configured"
        )

    if not callback_url.startswith("https://"):
        raise ValueError("M-PESA callback URL must use HTTPS")

    timestamp = get_mpesa_timestamp()
    password = generate_mpesa_password(timestamp)
    amount = calculate_mpesa_expected_amount(order)

    if amount <= 0:
        raise ValueError("Order total must be greater than zero")

    transaction_type = getattr(
        settings,
        "MPESA_TRANSACTION_TYPE",
        "CustomerPayBillOnline",
    )

    payload = {
        "BusinessShortCode": shortcode,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": transaction_type,
        "Amount": amount,
        "PartyA": phone,
        "PartyB": shortcode,
        "PhoneNumber": phone,
        "CallBackURL": callback_url,
        "AccountReference": "TORQUETITAN",
        "TransactionDesc": f"Order {str(order.id)[:20]}",
    }

    stk_url = (
        f"{get_mpesa_base_url()}"
        "/mpesa/stkpush/v1/processrequest"
    )

    log_mpesa_request_destination(
        "M-PESA STK PUSH REQUEST DESTINATION",
        stk_url,
    )

    try:
        headers = get_mpesa_headers()

        response = requests.post(
            stk_url,
            json=payload,
            headers=headers,
            timeout=30,
        )

        logger.info(
            "M-PESA STK PUSH HTTP RESPONSE: host=%s status=%s",
            urlsplit(response.url).hostname,
            response.status_code,
        )

        try:
            response_data = response.json()
        except ValueError:
            response_data = {}

        logger.info(
            "M-PESA STK PUSH FULL RESPONSE: order=%s status=%s body=%s",
            order.id,
            response.status_code,
            response.text[:2000],
        )

    except requests.RequestException as exc:
        logger.exception(
            "M-PESA STK Push request failed for order %s",
            order.id,
        )

        raise ValueError(
            "Unable to confirm the M-PESA payment request. "
            "Check the order status before retrying."
        ) from exc

    if not isinstance(response_data, dict):
        response_data = {}

    if not response.ok:
        error_message = (
            response_data.get("errorMessage")
            or response_data.get("ResponseDescription")
            or response.text[:1000]
            or f"HTTP {response.status_code}"
        )

        raise ValueError(
            f"M-PESA STK HTTP {response.status_code}: {error_message}"
        )

    if (
        str(response_data.get("ResponseCode", "")) != "0"
        or not response_data.get("CheckoutRequestID")
    ):
        error_message = (
            response_data.get("ResponseDescription")
            or response_data.get("errorMessage")
            or response.text[:1000]
            or "M-PESA did not accept the STK Push request"
        )

        raise ValueError(
            f"M-PESA STK rejected: {error_message}"
        )

    checkout_request_id = response_data["CheckoutRequestID"]

    logger.info(
        "M-PESA STK Push accepted: order=%s reference=%s",
        order.id,
        checkout_request_id,
    )

    return {
        "checkout_request_id": checkout_request_id,
        "merchant_request_id": response_data.get("MerchantRequestID"),
        "customer_message": response_data.get("CustomerMessage"),
        "response_description": response_data.get(
            "ResponseDescription"
        ),
        "amount": amount,
    }


# --------------------------- CALLBACK HELPERS ---------------------------
def get_callback_metadata(callback_items):
    metadata = {}

    for item in callback_items or []:
        if not isinstance(item, dict):
            continue

        name = item.get("Name")

        if name:
            metadata[name] = item.get("Value")

    return metadata


def mpesa_callback_response():
    return Response(
        {
            "ResultCode": 0,
            "ResultDesc": "Callback received",
        },
        status=status.HTTP_200_OK,
    )


def find_mpesa_order_for_callback(checkout_request_id):
    for attempt in range(20):
        try:
            return (
                Orders.objects
                .select_related("user")
                .prefetch_related("order_items")
                .get(
                    payment_reference=checkout_request_id,
                    payment_method="mpesa",
                )
            )
        except Orders.DoesNotExist:
            if attempt < 19:
                time.sleep(0.5)

    return None


# --------------------------- M-PESA REVERSAL ---------------------------
def initiate_mpesa_reversal(order):
    initiator = str(
        getattr(settings, "MPESA_INITIATOR_NAME", "") or ""
    ).strip()

    security_credential = str(
        getattr(settings, "MPESA_SECURITY_CREDENTIAL", "") or ""
    ).strip()

    result_url = str(
        getattr(settings, "MPESA_REVERSAL_RESULT_URL", "") or ""
    ).strip()

    timeout_url = str(
        getattr(settings, "MPESA_REVERSAL_TIMEOUT_URL", "") or ""
    ).strip()

    shortcode = str(
        getattr(settings, "MPESA_SHORTCODE", "") or ""
    ).strip()

    if not all([
        initiator,
        security_credential,
        result_url,
        timeout_url,
        shortcode,
    ]):
        raise ValueError(
            "M-PESA reversal settings are incomplete"
        )

    if not result_url.startswith("https://"):
        raise ValueError(
            "M-PESA reversal result URL must use HTTPS"
        )

    if not timeout_url.startswith("https://"):
        raise ValueError(
            "M-PESA reversal timeout URL must use HTTPS"
        )

    with transaction.atomic():
        locked_order = (
            Orders.objects
            .select_for_update()
            .get(pk=order.pk)
        )

        if locked_order.payment_method != "mpesa":
            raise ValueError(
                "This order was not paid using M-PESA"
            )

        if not locked_order.paid:
            raise ValueError(
                "Cannot reverse an unpaid order"
            )

        if locked_order.status != "pending":
            raise ValueError(
                "Only pending orders can be cancelled"
            )

        if not locked_order.mpesa_receipt_number:
            raise ValueError(
                "M-PESA receipt number is missing"
            )

        if locked_order.mpesa_reversal_status in {
            "pending",
            "completed",
            "timeout",
        }:
            raise ValueError(
                "An M-PESA reversal has already been requested "
                "or is awaiting confirmation"
            )

        amount = calculate_mpesa_expected_amount(
            locked_order
        )

        if amount <= 0:
            raise ValueError(
                "Invalid M-PESA reversal amount"
            )

        locked_order.mpesa_reversal_status = "pending"
        locked_order.mpesa_reversal_requested_at = timezone.now()
        locked_order.mpesa_reversal_result_code = ""
        locked_order.mpesa_reversal_result_description = ""

        locked_order.save(
            update_fields=[
                "mpesa_reversal_status",
                "mpesa_reversal_requested_at",
                "mpesa_reversal_result_code",
                "mpesa_reversal_result_description",
            ]
        )

        receipt_number = locked_order.mpesa_receipt_number
        order_id = locked_order.pk

    payload = {
        "Initiator": initiator,
        "SecurityCredential": security_credential,
        "CommandID": "TransactionReversal",
        "TransactionID": receipt_number,
        "Amount": amount,
        "ReceiverParty": shortcode,
        "RecieverIdentifierType": str(
            getattr(
                settings,
                "MPESA_RECEIVER_IDENTIFIER_TYPE",
                "4",
            )
        ),
        "ResultURL": result_url,
        "QueueTimeOutURL": timeout_url,
        "Remarks": f"Order cancellation {str(order_id)[:20]}",
        "Occasion": "Buyer cancellation",
    }

    reversal_url = (
        f"{get_mpesa_base_url()}/mpesa/reversal/v1/request"
    )

    log_mpesa_request_destination(
        "M-PESA REVERSAL REQUEST DESTINATION",
        reversal_url,
    )

    response = None
    response_data = {}

    try:
        for attempt in range(2):
            headers = get_mpesa_headers(
                force_refresh=(attempt == 1)
            )

            response = requests.post(
                reversal_url,
                json=payload,
                headers=headers,
                timeout=30,
            )

            try:
                response_data = response.json()
            except ValueError:
                response_data = {
                    "raw_response": response.text[:2000]
                }

            logger.warning(
                "M-PESA REVERSAL HTTP STATUS: "
                "order=%s attempt=%s status=%s",
                order_id,
                attempt + 1,
                response.status_code,
            )

            logger.warning(
                "M-PESA REVERSAL SAFARICOM RESPONSE: "
                "order=%s attempt=%s body=%s",
                order_id,
                attempt + 1,
                response.text[:2000],
            )

            error_code = str(
                response_data.get("errorCode", "")
            ).strip()

            error_message = str(
                response_data.get("errorMessage", "")
            ).lower()

            raw_response = str(
                response_data.get("raw_response", "")
            ).lower()

            invalid_token = (
                response.status_code == 401
                or error_code in {
                    "404.001.03",
                    "401.001",
                }
                or "invalid access token" in error_message
                or "invalid access token" in raw_response
            )

            if invalid_token and attempt == 0:
                logger.warning(
                    "M-PESA reversal authorization rejected. "
                    "Refreshing token and retrying: order=%s",
                    order_id,
                )
                continue

            if invalid_token:
                raise ValueError(
                    "Safaricom rejected the refreshed M-PESA "
                    "access token. "
                    f"HTTP {response.status_code}: "
                    f"{response.text[:1000]}"
                )

            break

        if response is None:
            raise ValueError(
                "No response received from Safaricom."
            )

    except requests.RequestException as exc:
        logger.exception(
            "M-PESA reversal connection failed: order=%s",
            order_id,
        )

        Orders.objects.filter(
            pk=order_id,
            mpesa_reversal_status="pending",
        ).update(
            mpesa_reversal_status="timeout",
            mpesa_reversal_result_description=(
                "Connection error. Reversal outcome is unknown."
            ),
        )

        raise ValueError(
            "M-PESA reversal outcome is unknown. "
            "Check the reversal status before retrying."
        ) from exc

    except Exception as exc:
        logger.exception(
            "M-PESA reversal request failed: order=%s",
            order_id,
        )

        Orders.objects.filter(
            pk=order_id,
            mpesa_reversal_status="pending",
        ).update(
            mpesa_reversal_status="failed",
            mpesa_reversal_result_description=str(exc)[:1000],
        )

        raise

    if not response.ok:
        error_description = (
            response_data.get("errorMessage")
            or response_data.get("ResponseDescription")
            or response.text[:1000]
        )

        Orders.objects.filter(
            pk=order_id,
            mpesa_reversal_status="pending",
        ).update(
            mpesa_reversal_status="failed",
            mpesa_reversal_result_description=error_description,
        )

        raise ValueError(error_description)

    if str(response_data.get("ResponseCode", "")).strip() != "0":
        error_description = (
            response_data.get("ResponseDescription")
            or "M-PESA rejected the reversal request"
        )

        Orders.objects.filter(
            pk=order_id,
            mpesa_reversal_status="pending",
        ).update(
            mpesa_reversal_status="failed",
            mpesa_reversal_result_description=error_description,
        )

        raise ValueError(error_description)

    conversation_id = response_data.get("ConversationID")
    originator_id = response_data.get(
        "OriginatorConversationID"
    )

    if not conversation_id:
        logger.error(
            "M-PESA reversal accepted without ConversationID: order=%s",
            order_id,
        )

        raise ValueError(
            "M-PESA accepted the request but did not return "
            "a ConversationID. Check reversal status."
        )

    Orders.objects.filter(
        pk=order_id,
        mpesa_reversal_status="pending",
    ).update(
        mpesa_reversal_conversation_id=conversation_id,
        mpesa_reversal_originator_conversation_id=originator_id,
        mpesa_reversal_result_description=(
            response_data.get("ResponseDescription", "")
        ),
    )

    logger.info(
        "M-PESA reversal request accepted: order=%s conversation_id=%s",
        order_id,
        conversation_id,
    )

    return {
        "success": True,
        "status": "pending",
        "conversation_id": conversation_id,
        "originator_conversation_id": originator_id,
        "message": (
            "M-PESA reversal request accepted. "
            "Waiting for Safaricom confirmation."
        ),
    }


def find_mpesa_reversal_order(callback_data):
    result = callback_data.get("Result", {})

    if not isinstance(result, dict):
        return None

    conversation_id = result.get("ConversationID")
    originator_id = result.get(
        "OriginatorConversationID"
    )

    queryset = Orders.objects.filter(
        payment_method="mpesa"
    )

    if conversation_id:
        order = queryset.filter(
            mpesa_reversal_conversation_id=conversation_id
        ).first()

        if order:
            return order

    if originator_id:
        order = queryset.filter(
            mpesa_reversal_originator_conversation_id=originator_id
        ).first()

        if order:
            return order

    return None


def process_mpesa_reversal_result(callback_data):
    if not isinstance(callback_data, dict):
        logger.error("Invalid M-PESA reversal callback")
        return False

    result = callback_data.get("Result")

    if not isinstance(result, dict):
        logger.error(
            "M-PESA reversal callback missing Result: %s",
            callback_data,
        )
        return False

    raw_result_code = result.get("ResultCode")

    if raw_result_code is None:
        logger.error(
            "M-PESA reversal callback missing ResultCode: %s",
            result,
        )
        return False

    result_code = str(raw_result_code).strip()

    result_description = str(
        result.get("ResultDesc", "")
    )

    logger.warning(
        "M-PESA REVERSAL RESULT: code=%s description=%s",
        result_code,
        result_description,
    )

    order = find_mpesa_reversal_order(callback_data)

    if not order:
        logger.error(
            "M-PESA reversal callback order not found: "
            "conversation=%s originator=%s",
            result.get("ConversationID"),
            result.get("OriginatorConversationID"),
        )
        return False

    with transaction.atomic():
        locked_order = (
            Orders.objects
            .select_for_update()
            .select_related("user")
            .get(pk=order.pk)
        )

        if locked_order.mpesa_reversal_status == "completed":
            return True

        locked_order.mpesa_reversal_result_code = result_code
        locked_order.mpesa_reversal_result_description = (
            result_description
        )

        if result_code == "0":
            locked_order.mpesa_reversal_status = "completed"
            locked_order.mpesa_reversal_completed_at = timezone.now()
            locked_order.status = "cancelled"

            locked_order.save(
                update_fields=[
                    "mpesa_reversal_result_code",
                    "mpesa_reversal_result_description",
                    "mpesa_reversal_status",
                    "mpesa_reversal_completed_at",
                    "status",
                ]
            )

            customer_email = locked_order.user.email
            order_id_value = str(locked_order.id)
            total_price = float(locked_order.total_price)
            payment_method = locked_order.payment_method

            transaction.on_commit(
                lambda: send_order_cancellation_email_task.delay(
                    customer_email,
                    order_id_value,
                    total_price,
                    payment_method,
                ),
                robust=True,
            )

            logger.info(
                "M-PESA REVERSAL COMPLETED: order=%s",
                locked_order.id,
            )

        else:
            locked_order.mpesa_reversal_status = "failed"

            locked_order.save(
                update_fields=[
                    "mpesa_reversal_result_code",
                    "mpesa_reversal_result_description",
                    "mpesa_reversal_status",
                ]
            )

            logger.warning(
                "M-PESA REVERSAL REJECTED: order=%s "
                "code=%s description=%s",
                locked_order.id,
                result_code,
                result_description,
            )

    return True


class MpesaReversalResultView(APIView):

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        callback_data = request.data or {}

        try:
            processed = process_mpesa_reversal_result(
                callback_data
            )

            if not processed:
                return Response(
                    {
                        "ResultCode": 1,
                        "ResultDesc": "Reversal order not found",
                    },
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        except Exception:
            logger.exception(
                "M-PESA reversal result processing failed"
            )

            return Response(
                {
                    "ResultCode": 1,
                    "ResultDesc": "Unable to process reversal result",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                "ResultCode": 0,
                "ResultDesc": "Reversal result received",
            },
            status=status.HTTP_200_OK,
        )


class MpesaReversalTimeoutView(APIView):

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        callback_data = request.data or {}

        result = callback_data.get("Result", {})

        if not isinstance(result, dict):
            result = {}

        order = find_mpesa_reversal_order(
            callback_data
        )

        if order:
            Orders.objects.filter(
                pk=order.pk,
            ).exclude(
                mpesa_reversal_status="completed"
            ).update(
                mpesa_reversal_status="timeout",
                mpesa_reversal_result_description=(
                    result.get("ResultDesc")
                    or "M-PESA reversal timed out; outcome is unknown"
                ),
            )

            logger.warning(
                "M-PESA REVERSAL TIMEOUT: order=%s",
                order.id,
            )

        else:
            logger.error(
                "M-PESA reversal timeout order not found: %s",
                callback_data,
            )

        return Response(
            {
                "ResultCode": 0,
                "ResultDesc": "Timeout notification received",
            },
            status=status.HTTP_200_OK,
        )


# --------------------------- CREATE M-PESA CHECKOUT ---------------------------
class CreateMpesaSessionView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request):
        data = request.data or {}
        current_user = request.user

        items = data.get("items", [])
        mobile_money_phone = data.get("phone_number")

        if not isinstance(items, list) or not items:
            return Response(
                {"error": "Cart is empty or invalid"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            phone = normalize_phone(mobile_money_phone)
        except ValueError as exc:
            return Response(
                {"error": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            address = Address.objects.get(user=current_user)
        except Address.DoesNotExist:
            return Response(
                {"error": "Customer address not found"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                order = Orders.objects.create(
                    user=current_user,
                    address=address,
                    paid=False,
                    payment_method="mpesa",
                    status="pending",
                    total_price=Decimal("0.00"),
                )

                for item in items:
                    if not isinstance(item, dict):
                        raise ValueError(
                            "Each item must be an object"
                        )

                    sparepart_id = item.get("sparepart_id")

                    if not sparepart_id:
                        raise ValueError("Missing sparepart_id")

                    try:
                        sparepart = SpareParts.objects.get(
                            pk=sparepart_id
                        )
                    except SpareParts.DoesNotExist as exc:
                        raise ValueError(
                            f"Spare part {sparepart_id} was not found"
                        ) from exc

                    try:
                        quantity = int(item.get("quantity", 1))
                    except (ValueError, TypeError) as exc:
                        raise ValueError(
                            "Quantity must be an integer"
                        ) from exc

                    if quantity <= 0:
                        raise ValueError(
                            "Quantity must be positive"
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
                            "Invalid spare part price"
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

                order.total_price = calculate_order_total(order)

                if order.total_price <= Decimal("0.00"):
                    raise ValueError(
                        "Order total must be greater than zero"
                    )

                order.save(update_fields=["total_price"])

        except ValueError as exc:
            return Response(
                {"error": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except Exception:
            logger.exception("M-PESA order creation failed")

            return Response(
                {"error": "Failed to create M-PESA order"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        try:
            payment_data = create_mpesa_stk_push(order, phone)

            checkout_request_id = payment_data["checkout_request_id"]

            order.payment_reference = checkout_request_id
            order.save(update_fields=["payment_reference"])

        except ValueError as exc:
            logger.exception(
                "M-PESA STK Push error for order %s: %s",
                order.id,
                exc,
            )

            return Response(
                {
                    "success": False,
                    "order_id": str(order.id),
                    "status": order.status,
                    "error": str(exc),
                    "message": (
                        "The payment request could not be confirmed. "
                        "Check the order status before creating another payment."
                    ),
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        except Exception:
            logger.exception(
                "Unexpected M-PESA error for order %s",
                order.id,
            )

            return Response(
                {
                    "success": False,
                    "order_id": str(order.id),
                    "status": order.status,
                    "error": "Unable to initiate M-PESA payment",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                "success": True,
                "order_id": str(order.id),
                "reference": checkout_request_id,
                "status": "pending",
                "payment_method": "mpesa",
                "message": (
                    payment_data.get("customer_message")
                    or (
                        "Check your phone and enter your "
                        "M-PESA PIN to complete payment."
                    )
                ),
            },
            status=status.HTTP_200_OK,
        )


# --------------------------- VERIFY M-PESA PAYMENT ---------------------------
class VerifyMpesaSessionView(APIView):

    permission_classes = [IsAuthenticated]

    def get(self, request, reference):
        if not reference:
            return Response(
                {"error": "Missing payment reference"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            order = Orders.objects.get(
                payment_reference=reference,
                user=request.user,
                payment_method="mpesa",
            )
        except Orders.DoesNotExist:
            return Response(
                {"error": "Payment order not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if order.paid:
            cache.delete(mpesa_failure_cache_key(reference))

            return Response(
                {
                    "success": True,
                    "paid": True,
                    "failed": False,
                    "status": order.status,
                    "order_id": str(order.id),
                    "reference": reference,
                    "payment_method": "mpesa",
                    "message": "Payment completed successfully",
                },
                status=status.HTTP_200_OK,
            )

        failure_data = cache.get(
            mpesa_failure_cache_key(reference)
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
                    "payment_method": "mpesa",
                    "message": "M-PESA payment was not completed",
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
                "payment_method": "mpesa",
                "message": (
                    "Waiting for M-PESA payment confirmation. "
                    "Complete the payment on your phone."
                ),
            },
            status=status.HTTP_200_OK,
        )


# --------------------------- M-PESA PAYMENT CALLBACK ---------------------------
class MpesaCallbackView(APIView):

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        callback_data = request.data or {}

        if not isinstance(callback_data, dict):
            logger.error(
                "M-PESA callback received invalid request data"
            )
            return mpesa_callback_response()

        body = callback_data.get("Body", {})

        if not isinstance(body, dict):
            logger.error("M-PESA callback has an invalid Body")
            return mpesa_callback_response()

        stk_callback = body.get("stkCallback", {})

        if not isinstance(stk_callback, dict) or not stk_callback:
            logger.error(
                "M-PESA callback received without stkCallback"
            )
            return mpesa_callback_response()

        checkout_request_id = stk_callback.get("CheckoutRequestID")
        result_code = stk_callback.get("ResultCode")
        result_description = stk_callback.get("ResultDesc")

        logger.info(
            "M-PESA CALLBACK RECEIVED: reference=%s result_code=%s description=%s",
            checkout_request_id,
            result_code,
            result_description,
        )

        if not checkout_request_id:
            logger.error(
                "M-PESA callback missing CheckoutRequestID"
            )
            return mpesa_callback_response()

        try:
            result_code = int(result_code)
        except (ValueError, TypeError):
            logger.error(
                "M-PESA callback has invalid ResultCode: reference=%s value=%s",
                checkout_request_id,
                result_code,
            )
            return mpesa_callback_response()

        order = find_mpesa_order_for_callback(
            checkout_request_id
        )

        if order is None:
            logger.error(
                "M-PESA CALLBACK ORDER NOT FOUND AFTER WAIT: reference=%s",
                checkout_request_id,
            )

            return Response(
                {
                    "ResultCode": 1,
                    "ResultDesc": "Order not found for this payment reference",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        if order.paid:
            logger.info(
                "M-PESA duplicate callback for already-paid order %s",
                order.id,
            )
            return mpesa_callback_response()

        if result_code != 0:
            logger.warning(
                "M-PESA PAYMENT FAILED: order=%s reference=%s "
                "result_code=%s description=%s",
                order.id,
                checkout_request_id,
                result_code,
                result_description,
            )

            try:
                mark_order_as_failed(
                    order.id,
                    checkout_request_id,
                )
            except Exception:
                logger.exception(
                    "Unable to record failed M-PESA payment: order=%s",
                    order.id,
                )

                return Response(
                    {
                        "ResultCode": 1,
                        "ResultDesc": "Unable to update failed payment",
                    },
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

            return mpesa_callback_response()

        callback_metadata = stk_callback.get(
            "CallbackMetadata",
            {},
        )

        if not isinstance(callback_metadata, dict):
            logger.error(
                "M-PESA callback metadata is invalid: order=%s",
                order.id,
            )
            return mpesa_callback_response()

        metadata = get_callback_metadata(
            callback_metadata.get("Item", [])
        )

        callback_amount = metadata.get("Amount")
        callback_receipt = metadata.get("MpesaReceiptNumber")
        callback_phone = metadata.get("PhoneNumber")

        logger.info(
            "M-PESA CALLBACK METADATA: order=%s amount=%s "
            "receipt=%s phone_present=%s",
            order.id,
            callback_amount,
            callback_receipt,
            bool(callback_phone),
        )

        if (
            callback_amount is None
            or not callback_receipt
            or callback_phone is None
        ):
            logger.error(
                "M-PESA SUCCESS CALLBACK MISSING REQUIRED METADATA: order=%s",
                order.id,
            )
            return mpesa_callback_response()

        try:
            callback_amount = Decimal(str(callback_amount))

            expected_amount = Decimal(
                str(calculate_mpesa_expected_amount(order))
            )

            normalized_callback_phone = normalize_phone(
                callback_phone
            )

        except (ValueError, TypeError, ArithmeticError):
            logger.exception(
                "M-PESA CALLBACK METADATA VALIDATION FAILED: order=%s",
                order.id,
            )
            return mpesa_callback_response()

        if callback_amount != expected_amount:
            logger.error(
                "M-PESA AMOUNT MISMATCH: order=%s expected=%s received=%s",
                order.id,
                expected_amount,
                callback_amount,
            )
            return mpesa_callback_response()

        logger.info(
            "M-PESA CALLBACK VALIDATION PASSED: order=%s amount=%s phone_suffix=%s",
            order.id,
            callback_amount,
            normalized_callback_phone[-4:],
        )

        try:
            mark_order_as_paid(
                order.id,
                payment_reference=checkout_request_id,
                mpesa_receipt_number=str(callback_receipt),
            )

        except Exception:
            logger.exception(
                "M-PESA ORDER PAYMENT UPDATE FAILED: order=%s reference=%s",
                order.id,
                checkout_request_id,
            )

            return Response(
                {
                    "ResultCode": 1,
                    "ResultDesc": "Payment processing failed",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        logger.info(
            "M-PESA PAYMENT COMPLETED: order=%s reference=%s receipt=%s",
            order.id,
            checkout_request_id,
            callback_receipt,
        )

        return mpesa_callback_response()
