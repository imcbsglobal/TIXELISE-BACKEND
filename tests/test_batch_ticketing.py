from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from apps.assignments.models import StaffEventAssignment
from apps.catalog.models import EventPrice
from apps.events.models import Event
from apps.sales.models import IdempotencyRecord, Sale, SaleBatch, SaleItem
from apps.ticketing.models import Ticket, TicketSequence

from .base import APITestBase

MANUAL_BATCH_URL = "/api/v1/admin/tickets/manual-batch/"
POS_BATCH_URL = "/api/v1/pos/sales/batch/"


class BatchTicketingTests(APITestBase):
    def setUp(self):
        super().setUp()
        now = timezone.now()
        self.event_c = Event.objects.create(
            tenant=self.tenant_a,
            code="EV005",
            name="Second Event",
            start_at=now,
            end_at=now + timedelta(days=1),
            sales_start_at=now - timedelta(hours=1),
            sales_end_at=now + timedelta(days=1),
            status=Event.Status.ACTIVE,
            created_by=self.admin_a_user,
        )
        EventPrice.objects.create(
            tenant=self.tenant_a,
            event=self.event_c,
            category=self.cat_a_adult,
            amount=Decimal("299.00"),
            currency="INR",
        )
        StaffEventAssignment.objects.create(
            tenant=self.tenant_a,
            staff=self.staff_a,
            event=self.event_c,
            created_by=self.admin_a_user,
        )

    def post_manual(self, payload, key="batch-key"):
        return self.client.post(
            MANUAL_BATCH_URL, payload, format="json", headers={"Idempotency-Key": key}
        )

    def post_pos(self, payload, key="pos-batch-key"):
        return self.client.post(
            POS_BATCH_URL, payload, format="json", headers={"Idempotency-Key": key}
        )

    def two_event_payload(self):
        return {
            "sales": [
                {
                    "event": self.event_a.id,
                    "items": [{"category": self.cat_a_adult.id, "quantity": 2}],
                },
                {
                    "event": self.event_c.id,
                    "items": [{"category": self.cat_a_adult.id, "quantity": 1}],
                },
            ]
        }

    def sequence_value(self, event):
        sequence = TicketSequence.objects.filter(
            tenant=self.tenant_a, event=event
        ).first()
        return sequence.last_number if sequence else 0

    def test_manual_batch_creates_one_sale_per_event(self):
        self.login_admin_a()
        response = self.post_manual(self.two_event_payload())

        self.assertEqual(response.status_code, 201, response.content)
        data = response.data
        self.assertTrue(data["batch_reference"].startswith("AAAA-B-"))
        self.assertFalse(data["replayed"])
        self.assertEqual(len(data["sales"]), 2)
        self.assertEqual(
            sum(len(sale["tickets"]) for sale in data["sales"]), 3
        )
        self.assertTrue(
            all(sale["source"] == "manual" for sale in data["sales"])
        )

        batch = SaleBatch.objects.get(reference=data["batch_reference"])
        self.assertEqual(batch.source, SaleBatch.Source.MANUAL)
        self.assertEqual(batch.actor, self.admin_a_user)
        self.assertEqual(batch.sales.count(), 2)
        self.assertEqual(
            Sale.objects.filter(tenant=self.tenant_a, batch=batch).count(), 2
        )
        self.assertEqual(Ticket.objects.filter(tenant=self.tenant_a).count(), 3)
        self.assertEqual(IdempotencyRecord.objects.filter(tenant=self.tenant_a).count(), 0)

    def test_batch_rolls_back_every_event_when_one_group_fails(self):
        before_a = self.sequence_value(self.event_a)
        before_c = self.sequence_value(self.event_c)
        self.login_admin_a()

        response = self.post_manual(
            {
                "sales": [
                    {
                        "event": self.event_a.id,
                        "items": [{"category": self.cat_a_adult.id, "quantity": 2}],
                    },
                    {
                        "event": self.event_c.id,
                        "items": [{"category": self.cat_a_child.id, "quantity": 1}],
                    },
                ]
            }
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.data["error"]["code"], "PRICE_UNAVAILABLE")
        self.assertEqual(Sale.objects.filter(tenant=self.tenant_a).count(), 0)
        self.assertEqual(SaleItem.objects.count(), 0)
        self.assertEqual(Ticket.objects.filter(tenant=self.tenant_a).count(), 0)
        self.assertEqual(SaleBatch.objects.filter(tenant=self.tenant_a).count(), 0)
        self.assertEqual(self.sequence_value(self.event_a), before_a)
        self.assertEqual(self.sequence_value(self.event_c), before_c)

    def test_batch_replay_returns_original_sales_without_new_tickets(self):
        self.login_admin_a()
        payload = self.two_event_payload()

        first = self.post_manual(payload, key="replay-key")
        replay = self.post_manual(payload, key="replay-key")

        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data["replayed"])
        self.assertEqual(
            first.data["batch_reference"], replay.data["batch_reference"]
        )
        self.assertEqual(
            [sale["id"] for sale in first.data["sales"]],
            [sale["id"] for sale in replay.data["sales"]],
        )
        self.assertEqual(SaleBatch.objects.filter(tenant=self.tenant_a).count(), 1)
        self.assertEqual(Ticket.objects.filter(tenant=self.tenant_a).count(), 3)

    def test_same_key_with_different_payload_conflicts(self):
        self.login_admin_a()
        first = self.post_manual(self.two_event_payload(), key="conflict-key")

        changed = self.two_event_payload()
        changed["sales"][0]["items"][0]["quantity"] = 3
        replay = self.post_manual(changed, key="conflict-key")

        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(replay.status_code, 409, replay.content)
        self.assertEqual(replay.data["error"]["code"], "IDEMPOTENCY_CONFLICT")
        self.assertEqual(SaleBatch.objects.filter(tenant=self.tenant_a).count(), 1)

    def test_duplicate_event_in_batch_rejected(self):
        self.login_admin_a()
        response = self.post_manual(
            {
                "sales": [
                    {
                        "event": self.event_a.id,
                        "items": [{"category": self.cat_a_adult.id, "quantity": 1}],
                    },
                    {
                        "event": self.event_a.id,
                        "items": [{"category": self.cat_a_child.id, "quantity": 1}],
                    },
                ]
            }
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.data["error"]["code"], "DUPLICATE_EVENT")

    def test_manual_batch_keeps_current_no_sales_window_behavior(self):
        Event.objects.filter(pk=self.event_c.pk).update(
            sales_end_at=timezone.now() - timedelta(minutes=1)
        )
        self.login_admin_a()

        response = self.post_manual(self.two_event_payload())

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Sale.objects.filter(tenant=self.tenant_a).count(), 2)

    def test_pos_batch_creates_sales_with_token_staff(self):
        self.login_staff_a()
        response = self.post_pos(self.two_event_payload())

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(response.data["sales"]), 2)
        self.assertTrue(all(sale["source"] == "pos" for sale in response.data["sales"]))
        self.assertTrue(
            all(sale["staff"] == self.staff_a.id for sale in response.data["sales"])
        )
        batch = SaleBatch.objects.get(reference=response.data["batch_reference"])
        self.assertEqual(batch.source, SaleBatch.Source.POS)
        self.assertEqual(Ticket.objects.filter(tenant=self.tenant_a).count(), 3)

    def test_pos_batch_rejects_unassigned_event(self):
        StaffEventAssignment.objects.filter(
            tenant=self.tenant_a, event=self.event_c
        ).delete()
        self.login_staff_a()

        response = self.post_pos(self.two_event_payload())

        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.data["error"]["code"], "ASSIGNMENT_REQUIRED")
        self.assertEqual(Sale.objects.filter(tenant=self.tenant_a).count(), 0)
        self.assertEqual(SaleBatch.objects.filter(tenant=self.tenant_a).count(), 0)

    def test_pos_batch_rejects_closed_sales_window(self):
        Event.objects.filter(pk=self.event_c.pk).update(
            sales_end_at=timezone.now() - timedelta(minutes=1)
        )
        self.login_staff_a()

        response = self.post_pos(self.two_event_payload())

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.data["error"]["code"], "SALES_WINDOW_CLOSED")
        self.assertEqual(Sale.objects.filter(tenant=self.tenant_a).count(), 0)

    def test_admin_can_list_and_retrieve_batches(self):
        self.login_admin_a()
        created = self.post_manual(self.two_event_payload())
        self.assertEqual(created.status_code, 201, created.content)
        reference = created.data["batch_reference"]

        listing = self.client.get("/api/v1/admin/batches/")
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual(listing.data["count"], 1)
        row = listing.data["results"][0]
        self.assertEqual(row["reference"], reference)
        self.assertEqual(row["source"], "manual")
        self.assertEqual(row["sales_count"], 2)
        self.assertEqual(row["ticket_count"], 3)

        batch_id = row["id"]
        detail = self.client.get(f"/api/v1/admin/batches/{batch_id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.data["reference"], reference)
        self.assertEqual(len(detail.data["sales"]), 2)
        tickets = [ticket for sale in detail.data["sales"] for ticket in sale["tickets"]]
        self.assertEqual(len(tickets), 3)
        self.assertTrue(all("ticket_code" in ticket for ticket in tickets))

    def test_batch_list_is_tenant_scoped(self):
        self.login_admin_a()
        created = self.post_manual(self.two_event_payload())
        self.assertEqual(created.status_code, 201, created.content)

        self.login_admin_b()
        listing = self.client.get("/api/v1/admin/batches/")
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual(listing.data["count"], 0)
