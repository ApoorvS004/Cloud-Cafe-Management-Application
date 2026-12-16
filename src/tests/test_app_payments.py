import os
import unittest
from copy import deepcopy

os.environ.setdefault("STAFF_PIN", "test-pin")
os.environ.setdefault("JWT_SECRET", "test-secret-that-is-long-enough-for-tests")

import app
from botocore.exceptions import ClientError


class FakeTable:
    """Small DynamoDB table double for exercising the route functions."""

    def __init__(self):
        self.items = {}
        self.update_calls = []
        self.last_payment_id = None

    def put_item(self, Item):
        self.items[Item["order_id"]] = deepcopy(Item)
        return {}

    def get_item(self, Key):
        item = self.items.get(Key["order_id"])
        return {"Item": deepcopy(item)} if item else {}

    def update_item(self, Key, **kwargs):
        self.update_calls.append(kwargs)
        order = self.items.get(Key["order_id"])
        if not order:
            self._conditional_failure()

        values = kwargs["ExpressionAttributeValues"]
        expression = kwargs["UpdateExpression"]

        if ":method" in values:  # Payment initiation
            if not (
                order.get("status") == "PENDING_PAYMENT"
                and order.get("payment_status") == "PENDING"
                and not order.get("payment_id")
            ):
                self._conditional_failure()
            order["payment_id"] = values[":payment_id"]
            order["payment_method"] = values[":method"]
            self.last_payment_id = values[":payment_id"]
        elif "payment_status = :payment_status" in expression:
            if not (
                order.get("payment_status") == "PENDING"
                and order.get("payment_id") == self.last_payment_id
                and order.get("status") == "PENDING_PAYMENT"
            ):
                self._conditional_failure()
            order["payment_status"] = values[":payment_status"]
            order["status"] = values[":order_status"]
            order["updated_at"] = values[":updated_at"]
            if ":paid_at" in values:
                order["paid_at"] = values[":paid_at"]
        else:  # Staff order status update
            next_status = values[":st"]
            current_status = order.get("status")
            if current_status not in app.ORDER_TRANSITIONS or next_status not in app.ORDER_TRANSITIONS[current_status]:
                self._conditional_failure()
            if next_status in {"PREPARING", "READY", "COMPLETED"} and order.get("payment_status") != "PAID":
                self._conditional_failure()
            order["status"] = next_status
            order["updated_at"] = values[":ua"]

        if kwargs.get("ReturnValues") == "ALL_NEW":
            return {"Attributes": deepcopy(order)}
        return {}

    @staticmethod
    def _conditional_failure():
        raise ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "condition failed"}},
            "UpdateItem",
        )


class PaymentLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        self.original_table = app.orders_table
        self.original_env = app.APP_ENV
        app.orders_table = self.table
        app.APP_ENV = "development"

    def tearDown(self):
        app.orders_table = self.original_table
        app.APP_ENV = self.original_env

    def create_order(self):
        result = app.create_order(app.CreateOrderRequest(
            table_number="12", item_id="LATTE", quantity=2
        ))
        return result["order"]

    def test_order_starts_pending_payment(self):
        order = self.create_order()
        self.assertEqual(order["status"], "PENDING_PAYMENT")
        self.assertEqual(order["payment_status"], "PENDING")

    def test_initiation_uses_stored_amount_and_persists_reference(self):
        order = self.create_order()
        self.table.items[order["order_id"]]["total_price"] = 777
        result = app.create_payment(app.CreatePaymentRequest(
            order_id=order["order_id"], amount=1
        ))
        self.assertEqual(result["amount"], 777)
        self.assertTrue(result["payment_id"].startswith("DUMMY-"))
        stored = self.table.items[order["order_id"]]
        self.assertEqual(stored["payment_id"], result["payment_id"])
        self.assertEqual(stored["payment_method"], "DUMMY")

    def test_initiation_rejects_missing_order(self):
        with self.assertRaises(app.HTTPException) as raised:
            app.create_payment(app.CreatePaymentRequest(order_id="missing"))
        self.assertEqual(raised.exception.status_code, 404)

    def test_successful_simulation_marks_paid_and_new(self):
        order = self.create_order()
        payment = app.create_payment(app.CreatePaymentRequest(order_id=order["order_id"]))
        result = app.simulate_payment(app.SimulatePaymentRequest(
            order_id=order["order_id"], payment_id=payment["payment_id"], outcome="SUCCESS"
        ))
        stored = self.table.items[order["order_id"]]
        self.assertEqual(result["payment_status"], "PAID")
        self.assertEqual(result["order_status"], "NEW")
        self.assertIn("paid_at", stored)
        self.assertIn("updated_at", stored)

    def test_failed_simulation_marks_failed_without_paid_at(self):
        order = self.create_order()
        payment = app.create_payment(app.CreatePaymentRequest(order_id=order["order_id"]))
        result = app.simulate_payment(app.SimulatePaymentRequest(
            order_id=order["order_id"], payment_id=payment["payment_id"], outcome="FAILURE"
        ))
        stored = self.table.items[order["order_id"]]
        self.assertEqual(result["payment_status"], "FAILED")
        self.assertEqual(result["order_status"], "PAYMENT_FAILED")
        self.assertNotIn("paid_at", stored)
        self.assertIn("updated_at", stored)

    def test_simulation_rejects_invalid_reference_and_duplicate_processing(self):
        order = self.create_order()
        payment = app.create_payment(app.CreatePaymentRequest(order_id=order["order_id"]))
        with self.assertRaises(app.HTTPException) as raised:
            app.simulate_payment(app.SimulatePaymentRequest(
                order_id=order["order_id"], payment_id="DUMMY-wrong", outcome="SUCCESS"
            ))
        self.assertEqual(raised.exception.status_code, 400)
        body = app.SimulatePaymentRequest(
            order_id=order["order_id"], payment_id=payment["payment_id"], outcome="SUCCESS"
        )
        app.simulate_payment(body)
        with self.assertRaises(app.HTTPException) as raised:
            app.simulate_payment(body)
        self.assertEqual(raised.exception.status_code, 409)

    def test_simulation_is_disabled_in_production(self):
        app.APP_ENV = "production"
        with self.assertRaises(app.HTTPException) as raised:
            app.simulate_payment(app.SimulatePaymentRequest(
                order_id="anything", payment_id="anything", outcome="SUCCESS"
            ))
        self.assertEqual(raised.exception.status_code, 403)

    def test_staff_cannot_start_preparation_for_unpaid_order(self):
        order = self.create_order()
        with self.assertRaises(app.HTTPException) as raised:
            app.update_order_status(
                order["order_id"], app.UpdateStatusRequest(status="PREPARING"), _staff={}
            )
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.table.items[order["order_id"]]["status"], "PENDING_PAYMENT")

    def test_staff_can_start_preparation_after_payment(self):
        order = self.create_order()
        payment = app.create_payment(app.CreatePaymentRequest(order_id=order["order_id"]))
        app.simulate_payment(app.SimulatePaymentRequest(
            order_id=order["order_id"], payment_id=payment["payment_id"], outcome="SUCCESS"
        ))
        result = app.update_order_status(
            order["order_id"], app.UpdateStatusRequest(status="PREPARING"), _staff={}
        )
        self.assertEqual(result["order"]["status"], "PREPARING")


if __name__ == "__main__":
    unittest.main()
