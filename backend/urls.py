from app.views.checkout.mpesaViews import (
    CreateMpesaSessionView,
    VerifyMpesaSessionView,
    MpesaCallbackView,
    MpesaReversalResultView,
    MpesaReversalTimeoutView,
)

from app.views.checkout.airtelViews import (
    CreateAirtelSessionView,
    VerifyAirtelSessionView,
    AirtelCallbackView,
)


# ---------------------- MPESA CHECKOUT -------------------------------------
    path(
        "checkout/create-mpesa-session/",
        CreateMpesaSessionView.as_view(),
        name="create-mpesa-session",
    ),

    path(
        "checkout/verify-mpesa-session/<str:reference>/",
        VerifyMpesaSessionView.as_view(),
        name="verify-mpesa-session",
    ),

    path(
        "checkout/mpesa-callback/",
        MpesaCallbackView.as_view(),
        name="mpesa-callback",
    ),

    path(
        "checkout/mpesa-reversal-result/",
        MpesaReversalResultView.as_view(),
        name="mpesa-reversal-result",
    ),

    path(
        "checkout/mpesa-reversal-timeout/",
        MpesaReversalTimeoutView.as_view(),
        name="mpesa-reversal-timeout",
    ),

    # ---------------------- AIRTEL MONEY CHECKOUT -------------------------------------
    path(
        "checkout/create-airtel-session/",
        CreateAirtelSessionView.as_view(),
        name="create_airtel_session",
    ),

    path(
        "checkout/verify-airtel-session/<str:reference>/",
        VerifyAirtelSessionView.as_view(),
        name="verify_airtel_session",
    ),

    path(
        "checkout/airtel-callback/",
        AirtelCallbackView.as_view(),
        name="airtel_callback",
    ),