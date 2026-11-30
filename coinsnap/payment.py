from django.utils.translation import gettext_lazy as _
from django.http import HttpRequest
from django import forms
from django.template.loader import get_template
from django.utils.html import strip_tags
import requests
import json
import logging
import secrets
import string
from decimal import Decimal
from coinsnap import store_webhooks
from pretix.base.forms import SecretKeySettingsField
from pretix.base.payment import BasePaymentProvider, PaymentException
from pretix.base.models import OrderPayment
from pretix.helpers.urls import build_absolute_uri as build_global_uri
from pretix.multidomain.urlreverse import build_absolute_uri as build_event_uri

logger = logging.getLogger(__name__)


def _text(value):
    """Plain string for metadata; '' for None. Translated pretix strings give the current language."""
    return "" if value is None else str(value).strip()


def _money(value):
    return str(Decimal(value).quantize(Decimal("0.01")))


def _set(data, key, value):
    """Adds a key only when it has a value, so no empty strings or nulls are sent."""
    if isinstance(value, str):
        value = value.strip()
    if value not in (None, "", [], {}):
        data[key] = value


def _plugin_version():
    try:
        from coinsnap.apps import PluginApp

        return PluginApp.PretixPluginMeta.version
    except Exception:
        return ""


def invoice_metadata(order, payment):
    """Everything about the order Coinsnap can show the merchant. The plugin has no customer-data setting,
    so buyer data is always sent. orderId is the top-level field (the webhook matches on it), not set here."""
    event = order.event
    meta = {}
    _set(meta, "orderNumber", order.code)
    try:
        _set(meta, "orderUrl", build_global_uri(
            "control:event.order",
            kwargs={"organizer": event.organizer.slug, "event": event.slug, "code": order.code},
        ))
    except Exception:
        pass
    _set(meta, "platform", "pretix")
    _set(meta, "pluginVersion", _plugin_version())
    _set(meta, "eventName", _text(event.name))
    _set(meta, "eventSlug", event.slug)
    _set(meta, "organizerName", _text(event.organizer.name))
    _set(meta, "organizerSlug", event.organizer.slug)
    if event.date_from:
        _set(meta, "eventDate", event.date_from.isoformat())
    _set(meta, "paymentId", payment.full_id)
    _set(meta, "orderTotal", _money(order.total))
    _set(meta, "language", order.locale)

    positions = list(order.positions.select_related("item", "variation", "subevent").order_by("positionid"))
    fees = list(order.fees.all())

    # Buyer: the invoice address if one was entered, else the first attendee name; the order email.
    try:
        address = order.invoice_address
    except Exception:
        address = None
    attendee_names = [_text(p.attendee_name) for p in positions if _text(p.attendee_name)]
    name = _text(getattr(address, "name", "")) if address else ""
    customer_name = name or (attendee_names[0] if attendee_names else "") or (_text(address.company) if address else "")
    _set(meta, "customerName", customer_name)
    _set(meta, "buyerName", customer_name)
    _set(meta, "buyerEmail", order.email)
    _set(meta, "buyerPhone", _text(getattr(order, "phone", None)))
    if address:
        _set(meta, "buyerCompany", _text(address.company))
        street = [line.strip() for line in _text(address.street).splitlines() if line.strip()]
        _set(meta, "buyerAddress1", street[0] if street else "")
        _set(meta, "buyerAddress2", ", ".join(street[1:]))
        _set(meta, "buyerZip", _text(address.zipcode))
        _set(meta, "buyerCity", _text(address.city))
        _set(meta, "buyerState", _text(getattr(address, "state", "")))
        _set(meta, "buyerCountry", _text(getattr(address.country, "code", address.country)))
        _set(meta, "buyerVatId", _text(getattr(address, "vat_id", "")))

    # Line items: positions with the same product, variation and price grouped.
    line_items, index = [], {}
    position_list = []
    for p in positions:
        item_name = _text(p.item.name) if p.item else ""
        variation = _text(p.variation.value) if p.variation else ""
        label = f"{item_name} - {variation}" if variation else item_name
        key = (p.item_id, p.variation_id, str(p.price), p.subevent_id)
        if key not in index:
            entry = {"name": label, "quantity": 0, "price": _money(p.price), "total": "0.00"}
            _set(entry, "productId", str(p.item_id) if p.item_id else "")
            _set(entry, "variationId", str(p.variation_id) if p.variation_id else "")
            if p.subevent:
                _set(entry, "subevent", _text(p.subevent.name))
            index[key] = entry
            line_items.append(entry)
        entry = index[key]
        entry["quantity"] += 1
        entry["total"] = _money(Decimal(entry["total"]) + p.price)

        position = {"positionId": p.positionid, "item": label, "price": _money(p.price)}
        _set(position, "attendeeName", _text(p.attendee_name))
        _set(position, "attendeeEmail", _text(p.attendee_email))
        if p.addon_to_id:
            _set(position, "addonTo", getattr(p.addon_to, "positionid", None))
        if p.subevent:
            _set(position, "subevent", _text(p.subevent.name))
            if p.subevent.date_from:
                _set(position, "subeventDate", p.subevent.date_from.isoformat())
        position_list.append(position)
    for f in fees:
        line_items.append({"name": _text(f.get_fee_type_display()) or _text(f.fee_type), "quantity": 1,
                           "price": _money(f.value), "total": _money(f.value), "feeType": _text(f.fee_type)})
    _set(meta, "lineItems", line_items)
    _set(meta, "positions", position_list)
    tax = sum((p.tax_value or Decimal("0")) for p in positions) + sum((f.tax_value or Decimal("0")) for f in fees)
    if tax:
        _set(meta, "taxTotal", _money(tax))

    summary = ", ".join(f"{e['quantity']}x {e['name']}" for e in line_items if "feeType" not in e)
    desc = f"{_text(event.name)}: {summary}" if summary else _text(event.name)
    _set(meta, "itemDesc", desc if len(desc) <= 250 else desc[:247] + "...")
    return meta


def _no_webhooks_yet(response):
    """Coinsnap answers a store without webhooks with 400 {"message": "No webhooks found."}: an empty list, not an error."""
    if response.status_code != 400:
        return False
    try:
        answer = response.json()
    except ValueError:
        return False
    return isinstance(answer, dict) and answer.get("message") == "No webhooks found."


def _refusal(error):
    """For the log: the HTTP status and the API's own reason, e.g. "status 403: This store has reached its webhook limit".

    One line of plain text, at most 200 characters; never a key, a secret or a request body."""
    response = getattr(error, "response", None)
    if response is None:
        return "status None"
    try:
        answer = response.json()
    except ValueError:
        answer = None
    reason = answer.get("message") if isinstance(answer, dict) else None
    reason = " ".join(strip_tags(reason).split())[:200] if isinstance(reason, str) else ""
    return f"status {response.status_code}" + (f": {reason}" if reason else "")


class CoinsnapPayment(BasePaymentProvider):
    identifier = "coinsnap"
    verbose_name = _("Bitcoin-Lightning payment")
    BASE_API_URL = "https://app.coinsnap.io/api/v1/stores"
    COINSNAP_SETTINGS = ["store_id", "api_key"]
    WEBHOOK_EVENTS = ["New", "Expired", "Settled", "Processing"]

    @property
    def settings_form_fields(self):
        fields = super().settings_form_fields
        fields["store_id"] = forms.CharField(
            label="Store Id",
            required=True,
            widget=forms.TextInput(attrs={"placeholder": "Enter store_id"}),
        )
        # Shown redacted; submitting the form unchanged keeps the stored key.
        fields["api_key"] = SecretKeySettingsField(label="Api Key", required=True)
        return fields

    
    def settings_form_clean(self, cleaned_data):
        """
        Validate that store ID and API do exist.
        """

        cleaned_data = super().settings_form_clean(cleaned_data)

        store_id = cleaned_data.get("payment_coinsnap_store_id") or ""
        api_key = cleaned_data.get("payment_coinsnap_api_key") or ""
        if len(store_id) <= 0:
            raise forms.ValidationError("Store ID must not be empty!")
        if len(api_key) <= 0:
            raise forms.ValidationError("API Key must not be empty!")
        
        return cleaned_data

    def is_available(self) -> bool:
        return True

    def payment_is_valid_session(self, request):
        return True

    def create_coinsnap_invoice(self, total, currency, redirect, orderID, metadata=None, buyer_email=None):
        """Creates the invoice and returns the API's answer (id and checkoutLink)."""
        store_id, api_key = self.settings.get("store_id"), self.settings.get("api_key")
        if not currency or not store_id or not api_key:
            raise PaymentException(_("The payment could not be started. Please try again later."))

        payload = {
            "amount": str(Decimal(total).quantize(Decimal("0.01"))),
            "currency": currency,
            "orderId": orderID,
            "redirectUrl": redirect,
            "redirectAutomatically": True,
        }
        if buyer_email:
            payload["buyerEmail"] = buyer_email
        if metadata:
            # orderId stays the top-level value: the webhook matches the invoice's orderId to the order.
            payload["metadata"] = {**metadata, "orderId": orderID}
        try:
            response = requests.post(
                f"{self.BASE_API_URL}/{store_id}/invoices",
                json=payload,
                headers={"x-api-key": api_key},
                timeout=30,
            )
            response.raise_for_status()
            data = response.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error(f"Coinsnap: invoice creation failed for order {orderID} ({_refusal(e)})")
            raise PaymentException(_("The payment could not be started. Please try again later."))
        if not data.get("id") or not data.get("checkoutLink"):
            logger.error(f"Coinsnap: invoice creation for order {orderID} returned no invoice")
            raise PaymentException(_("The payment could not be started. Please try again later."))
        return data

    def checkout_prepare(self, request, cart):
        """
        Prepare checkout by checking webhook.
        """
        # Starts the one-day window for payments made before this version (see views._candidates_for).
        store_webhooks.upgraded_at()
        self.register_coinsnap_webhook()
        return True

    def payment_form_render(self, request) -> str:
        """
        Render payment form template.
        """
        template = get_template("coinsnap/checkout_payment_form.html")
        # No settings in the context: they hold the API key.
        ctx = {"request": request, "event": self.event}
        return template.render(ctx)

    def checkout_confirm_render(self, request) -> str:
        """
        Render checkout confirmation template.
        """
        template = get_template("coinsnap/checkout_payment_confirm.html")
        ctx = {
            "request": request,
            "event": self.event,
        }
        return template.render(ctx)

    def webhook_url(self):
        # From the configured site URL, never from the request's Host header.
        return build_global_uri("plugins:coinsnap:coinsnap_webhook")

    def webhook_connected(self):
        """True when this store's webhook and its secret are stored. Stored state only, no API call."""
        stored = store_webhooks.get(self.settings.get("store_id"))
        return bool(stored.get("webhook_id") and stored.get("secret"))

    def register_coinsnap_webhook(self):
        """Makes sure this event's store has our webhook and we hold its secret (one per store, shared by its events)."""
        store_id, api_key = self.settings.get("store_id"), self.settings.get("api_key")
        if not store_id or not api_key:
            return False
        headers = {"x-api-key": api_key, "Content-Type": "application/json"}
        base = f"{self.BASE_API_URL}/{store_id}/webhooks"
        url = self.webhook_url()
        gone = False
        try:
            stored = store_webhooks.get(store_id)
            webhook_id = stored.get("webhook_id")
            if webhook_id and stored.get("secret"):
                response = requests.get(f"{base}/{webhook_id}", headers=headers, timeout=15)
                if response.status_code == 200 and response.json().get("url") == url:
                    return True
                if response.status_code not in (400, 404):
                    # An outage is not a missing webhook; replacing it now would break a working secret.
                    return False
                gone = True

            # Webhooks of ours whose secret we no longer hold (older versions kept one secret for all stores).
            existing = requests.get(base, headers=headers, timeout=15)
            if not _no_webhooks_yet(existing):
                existing.raise_for_status()
                for hook in existing.json() or []:
                    if hook.get("url") == url and hook.get("id"):
                        requests.delete(f"{base}/{hook['id']}", headers=headers, timeout=15)

            secret = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
            response = requests.post(
                base,
                json={"url": url, "events": self.WEBHOOK_EVENTS, "secret": secret},
                headers=headers,
                timeout=15,
            )
            response.raise_for_status()
            store_webhooks.save(store_id, secret, response.json().get("id"))
            logger.info("Coinsnap: webhook registered")
            return True
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error(f"Coinsnap: webhook could not be registered ({_refusal(e)})")
            if gone:
                # The API no longer has the stored webhook, so its record must not count as connected.
                store_webhooks.forget(store_id)
            return False

    def execute_payment(self, request: HttpRequest, payment: OrderPayment):
        """
        Execute payment by creating a Coinsnap invoice and returning checkout link.

        Returns:
            str: Coinsnap checkout link
        """
        # From the event's configured domain, not the request's Host header. The order page only shows the status.
        redirect_url = build_event_uri(
            self.event,
            "presale:event.order",
            kwargs={"order": payment.order.code, "secret": payment.order.secret},
        )

        # Without the webhook pretix is never told about the payment, so no invoice is created. A stored webhook is
        # enough (no API call); with none stored, one attempt is made to connect it.
        if not self.webhook_connected() and not self.register_coinsnap_webhook():
            logger.error(f"Coinsnap: payment for order {payment.order.full_code} not started: the webhook is not connected")
            raise PaymentException(_("The payment could not be started. Please try again later."))

        store_webhooks.upgraded_at()
        try:
            metadata = invoice_metadata(payment.order, payment)
        except Exception as e:
            # Extra order details must never stop the payment; the webhook only needs orderId.
            # Only the error type is logged: the message could contain buyer data.
            logger.error(f"Coinsnap: order details for order {payment.order.full_code} could not be read ({type(e).__name__})")
            metadata = {"orderNumber": payment.order.code}
        invoice = self.create_coinsnap_invoice(
            payment.amount,
            self.event.currency,
            redirect=redirect_url,
            orderID=payment.order.full_code,
            metadata=metadata,
            buyer_email=payment.order.email or None,
        )

        # The webhook finds the payment by these invoice ids; no other invoice can confirm it. Every invoice is kept:
        # reopening the payment link creates a new one, and the customer may still pay an earlier one.
        try:
            info = json.loads(payment.info or "{}")
        except ValueError:
            info = {}
        if not isinstance(info, dict):
            info = {}
        records = store_webhooks.invoice_records(info)
        records.append({"id": invoice["id"], "amount": str(payment.amount), "currency": self.event.currency})
        payment.info = json.dumps({
            'invoiceId': invoice['id'],
            'invoices': records,
            'amount': str(payment.amount),
            'currency': self.event.currency,
            'redirect': redirect_url,
            'orderID': payment.order.full_code
        })

        payment.save(update_fields=["info"])
        return invoice['checkoutLink']
