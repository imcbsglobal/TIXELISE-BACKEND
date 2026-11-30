"""
Transactional sale creation and ticket issuance (MD §11).

Order of operations:
  validate assignment -> validate selling window -> validate categories/prices
  -> idempotency check -> BEGIN TX -> lock TicketSequence -> allocate numbers
  -> create Sale + SaleItems + Tickets + IdempotencyRecord -> audit -> COMMIT
"""
import hashlib
import json
import secrets
from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone

from apps.agents.models import Agent
from apps.assignments.models import StaffEventAssignment
from apps.audit.services import record_audit
from apps.catalog.models import EventPrice, TicketCategory
from apps.core.exceptions import (
    AssignmentRequired,
    BadRequest,
    CategoryNotAllowed,
    EventNotSellable,
    IdempotencyConflict,
    NotFound,
    PriceUnavailable,
    SalesWindowClosed,
)
from apps.events.models import Event
from apps.staff.models import StaffProfile
from apps.taxation.services import apply_tax_to_line, resolve_tax_for_event
from apps.ticketing.models import Ticket, TicketSequence

from .models import IdempotencyRecord, Sale, SaleBatch, SaleItem

IDEMPOTENCY_TTL_DAYS = 7


def _is_transient(exc) -> bool:
    if isinstance(exc, IntegrityError):
        return True
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def request_fingerprint(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _load_event(tenant_id, event_id) -> Event:
    try:
        event = Event.objects.get(pk=event_id, tenant_id=tenant_id)
    except Event.DoesNotExist:
        raise NotFound("Event not found.")
    return event


def _check_assignment(tenant_id, staff, event, categories):
    assignment = (
        StaffEventAssignment.objects.filter(
            tenant_id=tenant_id, staff=staff, event=event
        )
        .order_by("-created_at")
        .first()
    )
    if assignment is None or not assignment.is_usable_at():
        raise AssignmentRequired()

    if assignment.restrict_categories:
        allowed_ids = set(assignment.allowed_categories.values_list("id", flat=True))
        for category in categories:
            if category.id not in allowed_ids:
                raise CategoryNotAllowed()
    return assignment


def _load_categories(tenant, items_data):
    """Load category objects and validate quantity/duplicates/active state."""
    categories = []
    seen = set()
    for item in items_data:
        category_id = item["category_id"]
        quantity = item["quantity"]

        if quantity < 1 or quantity > 100:
            raise BadRequest(
                detail="Quantity must be between 1 and 100.",
                code="INVALID_QUANTITY",
            )
        if category_id in seen:
            raise BadRequest(
                detail="Duplicate category in request.",
                code="DUPLICATE_CATEGORY",
            )
        seen.add(category_id)

        try:
            category = TicketCategory.objects.get(pk=category_id, tenant=tenant)
        except TicketCategory.DoesNotExist:
            raise NotFound("Ticket category not found.")
        if category.status != TicketCategory.Status.ACTIVE:
            raise CategoryNotAllowed("This ticket category is inactive.")
        categories.append(category)
    return categories


def _resolve_prices(tenant, event, categories, quantities):
    """Server-side unit prices; raises PriceUnavailable when missing."""
    priced = []
    for category, quantity in zip(categories, quantities):
        try:
            price = EventPrice.objects.get(
                tenant=tenant, event=event, category=category,
                status=EventPrice.Status.ACTIVE,
            )
        except EventPrice.DoesNotExist:
            raise PriceUnavailable()
        if not price.is_currently_effective():
            raise PriceUnavailable("This price is not currently effective.")
        priced.append((category, quantity, price.amount))
    return priced


def _check_idempotency(tenant, actor, idempotency_key, fingerprint):
    existing = IdempotencyRecord.objects.filter(
        tenant=tenant, actor=actor, idempotency_key=idempotency_key
    ).first()
    if existing is not None:
        if existing.request_hash != fingerprint:
            raise IdempotencyConflict()
        if existing.sale_id is None:
            raise IdempotencyConflict("Original request did not complete.")
        return existing
    return None


def _allocate_sequence(tenant, event, count) -> list[int]:
    """Atomically allocate `count` sequence numbers for (tenant, event)."""
    sequence, _ = TicketSequence.objects.get_or_create(
        tenant=tenant, event=event, defaults={"last_number": 0}
    )
    locked = TicketSequence.objects.select_for_update().get(pk=sequence.pk)
    start = locked.last_number + 1
    locked.last_number += count
    locked.save(update_fields=["last_number", "updated_at"])
    return list(range(start, start + count))


def build_ticket_code(tenant, staff, event, issued_at, sequence_number) -> str:
    timestamp = issued_at.strftime("%Y%m%dT%H%M%SZ")
    return (
        f"{tenant.code}-{staff.staff_code}-{event.code}-"
        f"{timestamp}-{sequence_number:06d}"
    )


def _create_sale_records(
    *,
    tenant,
    user,
    staff,
    agent,
    event,
    lines,
    tax,
    now,
    source,
    batch=None,
    idempotency_key=None,
    request_hash=None,
):
    total_tickets = sum(quantity for _, quantity, _, _, _ in lines)
    gross_total = sum((line[3] for line in lines), Decimal("0.00"))
    tax_total = sum((line[4] for line in lines), Decimal("0.00"))
    sequence_numbers = _allocate_sequence(tenant, event, total_tickets)
    prefix = "M" if source == Sale.Source.MANUAL else "S"

    sale = Sale.objects.create(
        tenant=tenant,
        event=event,
        staff=staff,
        agent=agent,
        batch=batch,
        sale_reference=f"{tenant.code}-{prefix}-{secrets.token_hex(4).upper()}",
        gross_total=gross_total,
        tax_total=tax_total,
        refund_total=Decimal("0.00"),
        currency=tenant.currency,
        created_by=user,
        status=Sale.Status.COMPLETED,
        source=source,
    )

    tickets = []
    seq_iter = iter(sequence_numbers)
    for category, quantity, unit_price, line_total, tax_amount in lines:
        SaleItem.objects.create(
            sale=sale,
            category=category,
            quantity=quantity,
            unit_price_snapshot=unit_price,
            line_total=line_total,
            tax_rate_snapshot=tax.rate if tax else Decimal("0.00"),
            tax_code=tax.code if tax else "",
            tax_name=tax.name if tax else "",
            tax_amount=tax_amount,
            hsn_code=tax.hsn_code if tax else "",
        )
        for _ in range(quantity):
            seq = next(seq_iter)
            code = build_ticket_code(tenant, staff, event, now, seq)
            tickets.append(
                Ticket.objects.create(
                    tenant=tenant,
                    ticket_code=code,
                    event=event,
                    staff=staff,
                    sale=sale,
                    category=category,
                    sequence_number=seq,
                    status=Ticket.Status.ISSUED,
                )
            )

    if idempotency_key is not None:
        IdempotencyRecord.objects.create(
            tenant=tenant,
            actor=user,
            idempotency_key=idempotency_key,
            request_hash=request_hash or "",
            sale=sale,
            status=IdempotencyRecord.Status.COMPLETED,
            expires_at=now + timedelta(days=IDEMPOTENCY_TTL_DAYS),
        )

    return sale, tickets


def create_sale(*, tenant, user, staff, event_id, items_data, idempotency_key):
    """
    Full sale creation. Returns {"sale": Sale, "tickets": [...],
    "replayed": bool}. Raises TixeliseAPIException subclasses on any
    validation failure.
    """
    if not idempotency_key or len(idempotency_key) > 128:
        raise BadRequest(
            detail="A valid Idempotency-Key header (max 128 chars) is required.",
            code="IDEMPOTENCY_KEY_REQUIRED",
        )

    event = _load_event(tenant.id, event_id)

    if event.status != Event.Status.ACTIVE:
        raise EventNotSellable(f"Event is {event.status}.")
    if not event.is_within_sales_window():
        raise SalesWindowClosed()

    if items_data is None or len(items_data) == 0:
        raise BadRequest(detail="At least one item is required.", code="EMPTY_SALE")

    # MD §11.1 order: assignment -> selling window -> category/price.
    categories = _load_categories(tenant, items_data)
    _check_assignment(tenant.id, staff, event, categories)
    quantities = [item["quantity"] for item in items_data]
    priced_items = _resolve_prices(tenant, event, categories, quantities)

    fingerprint = request_fingerprint(
        {"event": event.id, "items": items_data}
    )

    replay = _check_idempotency(tenant, user, idempotency_key, fingerprint)
    if replay is not None:
        sale = replay.sale
        return {
            "sale": sale,
            "tickets": list(sale.tickets.select_related("category", "event", "staff")),
            "replayed": True,
        }

    # Tax is resolved once, from the event's own setting or the locally stored
    # company setting - never from the central master - so committing a sale
    # cannot depend on a third party.
    tax = resolve_tax_for_event(event, tenant)
    lines = [
        (
            category,
            quantity,
            unit_price,
            *apply_tax_to_line(unit_price=unit_price, quantity=quantity, tax=tax),
        )
        for category, quantity, unit_price in priced_items
    ]
    now = timezone.now()

    max_attempts = 6
    for attempt in range(max_attempts):
        try:
            with transaction.atomic():
                sale, tickets = _create_sale_records(
                    tenant=tenant,
                    user=user,
                    staff=staff,
                    agent=None,
                    event=event,
                    lines=lines,
                    tax=tax,
                    now=now,
                    source=Sale.Source.POS,
                    idempotency_key=idempotency_key,
                    request_hash=fingerprint,
                )

                record_audit(
                    actor=user,
                    tenant=tenant,
                    action="sale.created",
                    target_type="sale",
                    target_id=sale.id,
                    metadata={
                        "sale_reference": sale.sale_reference,
                        "event": event.code,
                        "staff": staff.staff_code,
                        "tickets": len(tickets),
                        "gross_total": str(sale.gross_total),
                        "tax_total": str(sale.tax_total),
                    },
                )

                return {"sale": sale, "tickets": tickets, "replayed": False}
        except (IntegrityError, OperationalError) as exc:
            # Concurrent request won the unique-scope race, or SQLite briefly
            # held the write lock — both are safe to retry; unique constraints
            # prevent duplicate issuance. SQLite can also return "locked"
            # immediately on read->write upgrades (busy handler skipped), so
            # back off exponentially and retry the whole transaction.
            if not _is_transient(exc):
                raise
            if attempt == max_attempts - 1:
                break
            import time

            time.sleep(0.05 * (2**attempt))
            continue

    raise BadRequest(
        detail="Could not complete the sale due to a conflict. Please retry.",
        code="SALE_CONFLICT",
    )



def _load_manual_staff(tenant, staff_id) -> StaffProfile:
    try:
        staff = StaffProfile.objects.get(pk=staff_id, tenant_id=tenant.id)
    except StaffProfile.DoesNotExist:
        raise NotFound("Staff member not found.")
    if staff.status != StaffProfile.Status.ACTIVE:
        raise BadRequest(detail="This staff member is inactive.", code="STAFF_INACTIVE")
    return staff


def _load_agent(tenant, agent_id) -> Agent:
    try:
        agent = Agent.objects.get(pk=agent_id, tenant_id=tenant.id)
    except Agent.DoesNotExist:
        raise NotFound("Agent not found.")
    if agent.status != Agent.Status.ACTIVE:
        raise BadRequest(detail="This agent is inactive.", code="AGENT_INACTIVE")
    return agent


def _unique_admin_staff_code(tenant) -> str:
    """A tenant-unique staff code for the admin holder, based on ``ADMIN``."""
    base = "ADMIN"
    taken = set(
        StaffProfile.objects.filter(tenant=tenant).values_list("staff_code", flat=True)
    )
    if base not in taken:
        return base
    suffix = 2
    while f"{base}{suffix}" in taken:
        suffix += 1
    return f"{base}{suffix}"


def get_admin_holder(tenant, user) -> StaffProfile:
    """The StaffProfile that owns tickets an admin issues as themselves.

    Created lazily on first use. It is a ticket owner only: no POS membership is
    added and the admin keeps the ``tenant_admin`` role, so the profile is
    marked ``is_admin_holder`` and hidden from staff management. Reuses an
    existing profile for the same user when one is present.
    """
    profile = StaffProfile.objects.filter(tenant=tenant, user=user).first()
    if profile is not None:
        return profile
    display_name = user.get_full_name().strip() or user.username
    try:
        return StaffProfile.objects.create(
            tenant=tenant,
            user=user,
            staff_code=_unique_admin_staff_code(tenant),
            display_name=display_name,
            email=user.email or "",
            status=StaffProfile.Status.ACTIVE,
            is_admin_holder=True,
            created_by=user,
        )
    except IntegrityError:
        # A concurrent request created it first (unique tenant + user).
        return StaffProfile.objects.get(tenant=tenant, user=user)


def _manual_assignment(tenant, staff, event):
    assignment = (
        StaffEventAssignment.objects.filter(
            tenant_id=tenant.id, staff=staff, event=event
        )
        .order_by("-created_at")
        .first()
    )
    if assignment is None or assignment.status != StaffEventAssignment.Status.ACTIVE:
        raise BadRequest(
            detail="This staff member is not assigned to the event.",
            code="STAFF_NOT_ASSIGNED",
        )
    return assignment


def issue_manual_tickets(
    *, tenant, user, staff_id=None, agent_id=None, event_id, items_data, idempotency_key
):
    """
    Manual tickets issued by an admin, charged exactly like a POS sale.

    The opening price is resolved server-side and tax is applied per line, so
    the sale stores a real ``gross_total``/``tax_total`` and the tickets count
    as revenue and transactions in every report. It is tagged source=manual
    only so the Manual Tickets history can list these entries separately.
    Sequence numbers come from the shared per-event counter, so manual codes
    interleave with POS codes and never collide.

    ``staff_id`` is optional: when it is ``None`` the tickets belong to the
    issuing admin, via a lazily created holder profile, and no event assignment
    is required. When a staff id is supplied the existing rules apply unchanged
    -- the staff member must be active and assigned to the event.
    """
    if not idempotency_key or len(idempotency_key) > 128:
        raise BadRequest(
            detail="A valid Idempotency-Key header (max 128 chars) is required.",
            code="IDEMPOTENCY_KEY_REQUIRED",
        )

    event = _load_event(tenant.id, event_id)
    if event.status != Event.Status.ACTIVE:
        raise EventNotSellable(f"Event is {event.status}.")
    if items_data is None or len(items_data) == 0:
        raise BadRequest(detail="At least one item is required.", code="EMPTY_SALE")

    agent = _load_agent(tenant, agent_id) if agent_id is not None else None
    categories = _load_categories(tenant, items_data)

    if staff_id is None:
        # The admin issues as themselves: no assignment is required and every
        # active category is allowed.
        staff = get_admin_holder(tenant, user)
    else:
        staff = _load_manual_staff(tenant, staff_id)
        assignment = _manual_assignment(tenant, staff, event)
        if assignment.restrict_categories:
            allowed_ids = set(
                assignment.allowed_categories.values_list("id", flat=True)
            )
            for category in categories:
                if category.id not in allowed_ids:
                    raise CategoryNotAllowed(
                        "This ticket category is not allowed for this staff member."
                    )

    quantities = [item["quantity"] for item in items_data]
    priced_items = _resolve_prices(tenant, event, categories, quantities)

    fingerprint = request_fingerprint(
        {
            "event": event.id,
            "staff": staff.id,
            "agent": agent.id if agent else None,
            "items": items_data,
            "source": Sale.Source.MANUAL,
        }
    )

    replay = _check_idempotency(tenant, user, idempotency_key, fingerprint)
    if replay is not None:
        sale = replay.sale
        return {
            "sale": sale,
            "tickets": list(sale.tickets.select_related("category", "event", "staff")),
            "replayed": True,
        }

    tax = resolve_tax_for_event(event, tenant)
    lines = [
        (
            category,
            quantity,
            unit_price,
            *apply_tax_to_line(unit_price=unit_price, quantity=quantity, tax=tax),
        )
        for category, quantity, unit_price in priced_items
    ]
    now = timezone.now()

    max_attempts = 6
    for attempt in range(max_attempts):
        try:
            with transaction.atomic():
                sale, tickets = _create_sale_records(
                    tenant=tenant,
                    user=user,
                    staff=staff,
                    agent=agent,
                    event=event,
                    lines=lines,
                    tax=tax,
                    now=now,
                    source=Sale.Source.MANUAL,
                    idempotency_key=idempotency_key,
                    request_hash=fingerprint,
                )

                record_audit(
                    actor=user,
                    tenant=tenant,
                    action="tickets.manual_issued",
                    target_type="sale",
                    target_id=sale.id,
                    metadata={
                        "sale_reference": sale.sale_reference,
                        "event": event.code,
                        "staff": staff.staff_code,
                        "tickets": len(tickets),
                        "gross_total": str(sale.gross_total),
                        "tax_total": str(sale.tax_total),
                        "categories": [c.code for c, _, _ in priced_items],
                        "codes": [t.ticket_code for t in tickets],
                    },
                )

                return {"sale": sale, "tickets": tickets, "replayed": False}
        except (IntegrityError, OperationalError) as exc:
            if not _is_transient(exc):
                raise
            if attempt == max_attempts - 1:
                break
            import time

            time.sleep(0.05 * (2**attempt))
            continue

    raise BadRequest(
        detail="Could not issue the tickets due to a conflict. Please retry.",
        code="SALE_CONFLICT",
    )


MAX_BATCH_EVENTS = 10
MAX_BATCH_TICKETS = 500


def _check_batch_idempotency(tenant, actor, idempotency_key, fingerprint):
    existing = SaleBatch.objects.filter(
        tenant=tenant, actor=actor, idempotency_key=idempotency_key
    ).first()
    if existing is None:
        return None
    if existing.request_hash != fingerprint:
        raise IdempotencyConflict()
    return existing


def _prepare_batch_group(*, tenant, user, group, source):
    event = _load_event(tenant.id, group["event"])
    if event.status != Event.Status.ACTIVE:
        raise EventNotSellable(f"Event is {event.status}.")
    if source == Sale.Source.POS and not event.is_within_sales_window():
        raise SalesWindowClosed()

    items_data = group["items_data"]
    if not items_data:
        raise BadRequest(detail="At least one item is required.", code="EMPTY_SALE")

    staff = group.get("staff")
    agent = group.get("agent")
    if source == Sale.Source.MANUAL:
        agent = _load_agent(tenant, group["agent_id"]) if group.get("agent_id") is not None else None

    categories = _load_categories(tenant, items_data)

    if source == Sale.Source.POS:
        _check_assignment(tenant.id, staff, event, categories)
    elif group.get("staff_id") is None:
        staff = get_admin_holder(tenant, user)
    else:
        staff = _load_manual_staff(tenant, group["staff_id"])
        assignment = _manual_assignment(tenant, staff, event)
        if assignment.restrict_categories:
            allowed_ids = set(
                assignment.allowed_categories.values_list("id", flat=True)
            )
            for category in categories:
                if category.id not in allowed_ids:
                    raise CategoryNotAllowed(
                        "This ticket category is not allowed for this staff member."
                    )

    quantities = [item["quantity"] for item in items_data]
    priced_items = _resolve_prices(tenant, event, categories, quantities)
    tax = resolve_tax_for_event(event, tenant)
    lines = [
        (
            category,
            quantity,
            unit_price,
            *apply_tax_to_line(unit_price=unit_price, quantity=quantity, tax=tax),
        )
        for category, quantity, unit_price in priced_items
    ]
    return {
        "event": event,
        "staff": staff,
        "agent": agent,
        "items_data": items_data,
        "priced_items": priced_items,
        "lines": lines,
        "tax": tax,
    }


def _batch_fingerprint(source, prepared):
    rows = []
    for group in sorted(prepared, key=lambda item: item["event"].id):
        rows.append(
            {
                "event": group["event"].id,
                "staff": group["staff"].id,
                "agent": group["agent"].id if group["agent"] else None,
                "items": group["items_data"],
            }
        )
    return request_fingerprint({"source": source, "sales": rows})


def _batch_result(batch, replayed):
    sales = list(
        batch.sales.select_related("event", "staff", "agent", "created_by")
        .prefetch_related(
            "items__category",
            "tickets__event",
            "tickets__staff",
            "tickets__category",
        )
    )
    tickets = [ticket for sale in sales for ticket in sale.tickets.all()]
    return {"batch": batch, "sales": sales, "tickets": tickets, "replayed": replayed}


def create_batch_sales(*, tenant, user, source, groups, idempotency_key):
    if not idempotency_key or len(idempotency_key) > 128:
        raise BadRequest(
            detail="A valid Idempotency-Key header (max 128 chars) is required.",
            code="IDEMPOTENCY_KEY_REQUIRED",
        )
    if not groups:
        raise BadRequest(detail="At least one sale is required.", code="EMPTY_SALE")
    if len(groups) > MAX_BATCH_EVENTS:
        raise BadRequest(
            detail=f"A batch may contain at most {MAX_BATCH_EVENTS} events.",
            code="BATCH_TOO_LARGE",
        )

    event_ids = [group["event"] for group in groups]
    if len(set(event_ids)) != len(event_ids):
        raise BadRequest(
            detail="An event can only appear once in a batch.",
            code="DUPLICATE_EVENT",
        )

    total_requested = sum(
        item["quantity"] for group in groups for item in group["items_data"]
    )
    if total_requested > MAX_BATCH_TICKETS:
        raise BadRequest(
            detail=f"A batch may contain at most {MAX_BATCH_TICKETS} tickets.",
            code="BATCH_TOO_LARGE",
        )

    prepared = [
        _prepare_batch_group(tenant=tenant, user=user, group=group, source=source)
        for group in groups
    ]
    prepared.sort(key=lambda group: group["event"].id)
    fingerprint = _batch_fingerprint(source, prepared)
    now = timezone.now()
    max_attempts = 6

    for attempt in range(max_attempts):
        replay = _check_batch_idempotency(tenant, user, idempotency_key, fingerprint)
        if replay is not None:
            return _batch_result(replay, True)

        try:
            with transaction.atomic():
                batch = SaleBatch.objects.create(
                    tenant=tenant,
                    reference=f"{tenant.code}-B-{secrets.token_hex(4).upper()}",
                    source=source,
                    actor=user,
                    idempotency_key=idempotency_key,
                    request_hash=fingerprint,
                    status=SaleBatch.Status.COMPLETED,
                )
                sales = []
                tickets = []
                for group in prepared:
                    sale, sale_tickets = _create_sale_records(
                        tenant=tenant,
                        user=user,
                        staff=group["staff"],
                        agent=group["agent"],
                        event=group["event"],
                        lines=group["lines"],
                        tax=group["tax"],
                        now=now,
                        source=source,
                        batch=batch,
                    )
                    sales.append(sale)
                    tickets.extend(sale_tickets)

                    metadata = {
                        "sale_reference": sale.sale_reference,
                        "batch_reference": batch.reference,
                        "event": group["event"].code,
                        "staff": group["staff"].staff_code,
                        "tickets": len(sale_tickets),
                        "gross_total": str(sale.gross_total),
                        "tax_total": str(sale.tax_total),
                    }
                    if source == Sale.Source.MANUAL:
                        metadata["categories"] = [
                            category.code for category, _, _ in group["priced_items"]
                        ]
                        metadata["codes"] = [ticket.ticket_code for ticket in sale_tickets]
                    record_audit(
                        actor=user,
                        tenant=tenant,
                        action=(
                            "tickets.manual_issued"
                            if source == Sale.Source.MANUAL
                            else "sale.created"
                        ),
                        target_type="sale",
                        target_id=sale.id,
                        metadata=metadata,
                    )

                record_audit(
                    actor=user,
                    tenant=tenant,
                    action="sale_batch.created",
                    target_type="sale_batch",
                    target_id=batch.id,
                    metadata={
                        "batch_reference": batch.reference,
                        "source": source,
                        "events": [group["event"].code for group in prepared],
                        "sales": len(sales),
                        "tickets": len(tickets),
                    },
                )
                return _batch_result(batch, False)
        except (IntegrityError, OperationalError) as exc:
            if not _is_transient(exc):
                raise
            if attempt == max_attempts - 1:
                break
            import time

            time.sleep(0.05 * (2**attempt))
            continue

    raise BadRequest(
        detail="Could not complete the batch due to a conflict. Please retry.",
        code="SALE_CONFLICT",
    )
