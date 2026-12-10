
// Payment Success after paying with (Stripe,Paypal and Mpesa daraja api)
import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useAuth } from "../../../contexts/AuthContext";
import { useCart } from "../../../contexts/CartContext";
import { useTranslation } from "react-i18next";
import { toast } from "react-toastify";
import "react-toastify/dist/ReactToastify.css";
import config from "../../../config";

type PaymentStatusResponse = {
  success?: boolean;
  paid?: boolean;
  failed?: boolean;
  status?: string;
  error?: string;
  message?: string;
  order_id?: string;
};

const POLLING_INTERVAL = 3000;
const MAX_POLLING_TIME = 180000;

const PaymentSuccess = (): React.JSX.Element => {
  const { authFetch } = useAuth();
  const { loadCart } = useCart();
  const { t } = useTranslation();
  const [searchParams] = useSearchParams();

  const paypalOrderId = searchParams.get("token");
  const paymentMethod = searchParams.get("method");
  const reference = searchParams.get("reference");

  const [processing, setProcessing] = useState(true);
  const [paymentSuccess, setPaymentSuccess] = useState(false);
  const [paymentFailed, setPaymentFailed] = useState(false);
  const [verificationPending, setVerificationPending] = useState(false);

  useEffect(() => {
    let cancelled = false;

    const sleep = (milliseconds: number): Promise<void> =>
      new Promise((resolve) => {
        window.setTimeout(resolve, milliseconds);
      });

    const handlePayment = async (): Promise<void> => {
      setProcessing(true);
      setPaymentSuccess(false);
      setPaymentFailed(false);
      setVerificationPending(false);

      try {
        // ---------------- PAYPAL ----------------
        if (paypalOrderId) {
          const response = await authFetch(
            `${config.API_BASE_URL}/checkout/paypal-capture/`,
            {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
              },
              body: JSON.stringify({
                paypal_order_id: paypalOrderId,
              }),
            }
          );

          const data = await response.json();

          if (!response.ok || !data.success) {
            throw new Error(
              data.error ||
                t("paymentSuccess.errors.paypalPaymentFailed")
            );
          }

          if (cancelled) return;

          await loadCart();

          if (cancelled) return;

          setPaymentSuccess(true);
          return;
        }

        // ---------------- M-PESA ----------------
        if (paymentMethod === "mpesa") {
          if (!reference) {
            throw new Error(
              t(
                "paymentSuccess.errors.mobilePaymentCompletionFailed"
              )
            );
          }

          const verificationUrl =
            `${config.API_BASE_URL}/checkout/verify-mpesa-session/` +
            `${encodeURIComponent(reference)}/`;

          const startTime = Date.now();

          let confirmed = false;
          let definitivelyFailed = false;
          let consecutiveErrors = 0;

          while (
            !cancelled &&
            Date.now() - startTime < MAX_POLLING_TIME
          ) {
            try {
              const response = await authFetch(
                verificationUrl,
                {
                  method: "GET",
                }
              );

              let data: PaymentStatusResponse;

              try {
                data = await response.json();
              } catch {
                throw new Error(
                  "Invalid response from payment verification endpoint."
                );
              }

              if (cancelled) return;

              if (!response.ok) {
                throw new Error(
                  data.error ||
                    data.message ||
                    `Payment verification returned HTTP ${response.status}.`
                );
              }

              consecutiveErrors = 0;

              if (data.paid === true) {
                confirmed = true;
                break;
              }

              if (data.failed === true) {
                definitivelyFailed = true;
                break;
              }

              console.info("MPESA payment pending:", {
                status: data.status,
                reference,
              });
            } catch (error) {
              consecutiveErrors++;

              console.warn(
                "M-PESA verification temporarily unavailable:",
                error
              );

              if (consecutiveErrors >= 5) {
                console.warn(
                  "Multiple consecutive verification failures. Continuing to wait for payment confirmation."
                );
              }
            }

            if (cancelled) return;

            await sleep(POLLING_INTERVAL);
          }

          if (cancelled) return;

          if (confirmed) {
            await loadCart();

            if (cancelled) return;

            setPaymentSuccess(true);
            return;
          }

          if (definitivelyFailed) {
            setPaymentFailed(true);

            toast.error(
              t(
                "paymentSuccess.errors.mobilePaymentCompletionFailed"
              )
            );

            return;
          }

          setVerificationPending(true);
          return;
        }

        // ---------------- OTHER PAYMENT METHODS ----------------
        await loadCart();

        if (cancelled) return;

        setPaymentSuccess(true);
      } catch (error) {
        if (cancelled) return;

        console.error(
          "Payment completion error:",
          error
        );

        setPaymentFailed(true);

        toast.error(
          error instanceof Error
            ? error.message
            : t(
                "paymentSuccess.errors.paymentCompletionFailed"
              )
        );
      } finally {
        if (!cancelled) {
          setProcessing(false);
        }
      }
    };

    void handlePayment();

    return () => {
      cancelled = true;
    };
  }, [
    authFetch,
    loadCart,
    paypalOrderId,
    paymentMethod,
    reference,
    t,
  ]);

  // ---------------- PROCESSING ----------------
  if (processing) {
    return (
      <div className="mt-[50px] flex min-h-[70vh] items-center justify-center p-5">
        <div className="w-full max-w-[500px] rounded-xl bg-white p-8 text-center shadow-[0_4px_12px_rgba(0,0,0,0.1)]">
          <h1 className="mb-3 text-3xl font-bold">
            {t("paymentSuccess.completingPayment")}
          </h1>

          <p className="leading-relaxed text-gray-500">
            {t("paymentSuccess.confirmingPayment")}
          </p>
        </div>
      </div>
    );
  }

  // ---------------- PAYMENT CONFIRMATION PENDING ----------------
  if (verificationPending) {
    return (
      <div className="mt-[50px] flex min-h-[70vh] items-center justify-center p-5">
        <div className="w-full max-w-[500px] rounded-xl bg-white p-8 text-center shadow-[0_4px_12px_rgba(0,0,0,0.1)]">
          <h1 className="mb-3 text-2xl font-bold">
            Payment Confirmation Pending
          </h1>

          <p className="mb-6 leading-relaxed text-gray-500">
            Your M-PESA payment confirmation is taking longer
            than expected. Do not make another payment. Your
            cart has not been cleared. Please check your orders
            for the latest payment status.
          </p>

          <Link
            to="/orders"
            className="inline-block rounded-md bg-blue-600 px-6 py-3 font-bold text-white transition-colors hover:bg-blue-700"
          >
            View My Orders
          </Link>
        </div>
      </div>
    );
  }

  // ---------------- PAYMENT FAILED ----------------
  if (paymentFailed || !paymentSuccess) {
    return (
      <div className="mt-[50px] flex min-h-[70vh] items-center justify-center p-5">
        <div className="w-full max-w-[500px] rounded-xl bg-white p-8 text-center shadow-[0_4px_12px_rgba(0,0,0,0.1)]">
          <h1 className="mb-3 text-3xl font-bold">
            {t("paymentSuccess.paymentFailedTitle")}
          </h1>

          <p className="mb-6 leading-relaxed text-gray-500">
            {t("paymentSuccess.paymentFailedDescription")}
          </p>

          <Link
            to="/orders"
            className="inline-block rounded-md bg-blue-600 px-6 py-3 font-bold text-white transition-colors hover:bg-blue-700"
          >
            View My Orders
          </Link>
        </div>
      </div>
    );
  }

  // ---------------- PAYMENT SUCCESSFUL ----------------
  return (
    <div className="mt-[50px] flex min-h-[70vh] items-center justify-center p-5">
      <div className="w-full max-w-[500px] rounded-xl bg-white p-8 text-center shadow-[0_4px_12px_rgba(0,0,0,0.1)]">
        <h1 className="mb-3 text-3xl font-bold">
          {t("paymentSuccess.paymentSuccessfulTitle")}
        </h1>

        <p className="mb-6 leading-relaxed text-gray-500">
          {t("paymentSuccess.paymentSuccessfulDescription")}
        </p>

        <Link
          to="/"
          className="inline-block rounded-md bg-blue-600 px-6 py-3 font-bold text-white transition-colors hover:bg-blue-700"
        >
          {t("paymentSuccess.continueShopping")}
        </Link>
      </div>
    </div>
  );
};

export default PaymentSuccess;
