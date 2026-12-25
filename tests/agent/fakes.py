"""Fakes for the TMS, writeback, guard and models. The Store is the real SQLite one."""

from datetime import datetime, timedelta, timezone

from app.contracts import (
    IST, NdrEvent, OutboxStatus, PincodeInfo, Shipment, WritebackResult,
)

PHONE = "9000000001"


class FakeClock:
    def __init__(self, at=datetime(2026, 12, 25, 10, 0, tzinfo=IST)):
        self.at = at.astimezone(timezone.utc)

    def now(self):
        return self.at

    def set_ist(self, day, hour):
        self.at = datetime(2026, 12, day, hour, tzinfo=IST).astimezone(timezone.utc)


def ndr(awb="AWB1", reason="CUSTOMER_NOT_REACHABLE", phone=PHONE, brand="Wakefit"):
    return NdrEvent(
        ndr_id="NDR-" + awb, awb=awb, brand=brand, reason_code=reason,
        attempted_at=datetime(2026, 12, 24, tzinfo=timezone.utc), payment_mode="COD",
        customer={"name": "Test Person", "phone": phone},
        address={"line1": "1 Test Street", "city": "Testville", "pincode": "400001"})


class FakeTms:
    def __init__(self):
        self.ndrs = {"AWB1": ndr()}
        self.status, self.opted_out, self.calls, self.error = "NDR", False, [], None
        self.unserviceable, self.pin_error, self.pins = {"999999"}, None, []

    def check_pincode(self, pincode, **kw):
        self.pins.append(pincode)
        if self.pin_error:
            raise self.pin_error
        ok = pincode not in self.unserviceable
        return PincodeInfo(pincode=pincode, valid=True, serviceable=ok)

    def for_tenant(self, tenant_id):
        self.tenant_id = tenant_id
        return self

    def find_ndr(self, awb, **kw):
        self.calls.append(("find_ndr", self.tenant_id))
        if self.error:
            raise self.error
        return self.ndrs.get(awb)

    def get_shipment(self, awb, **kw):
        self.calls.append(("get_shipment", self.tenant_id))
        return Shipment(awb=awb, status=self.status, payment_mode="COD",
                        address=self.ndrs[awb].address, opted_out=self.opted_out)


class FakeWriteback:
    def __init__(self):
        self.intents = []
        self.status, self.error_code, self.raises = OutboxStatus.CONFIRMED, None, None

    def submit(self, intent, *, deadline):
        self.intents.append(intent)
        if self.raises:
            raise self.raises
        return WritebackResult(status=self.status, entry_id="e1", error_code=self.error_code)


class Guard:
    def violations(self, text):
        return []


class NoRedactor:
    def redact(self, *a):
        raise AssertionError("no model path in this step")


class NoLlm:
    def classify(self, *a, **kw):
        raise AssertionError("no LLM call in this step")


def deadline(clock):
    from app.contracts import Deadline

    return Deadline(at=clock.now() + timedelta(seconds=60))
