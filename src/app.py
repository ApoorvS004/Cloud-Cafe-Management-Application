
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from typing import Any, Literal
import uuid

import boto3
from botocore.exceptions import ClientError
from boto3.dynamodb.conditions import Attr
from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
import jwt
from mangum import Mangum
from pydantic import BaseModel, Field


# ============================================================
# CONFIGURATION
# ============================================================

TABLE_NAME = os.environ.get(
    "ORDERS_TABLE",
    os.environ.get("TABLE_NAME", "VenueOrdersMVP")
)

AWS_REGION = os.environ.get(
    "AWS_REGION",
    os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
)

STAFF_PIN = os.environ.get("STAFF_PIN")
JWT_SECRET = os.environ.get("JWT_SECRET")

JWT_ALGORITHM = "HS256"

JWT_EXPIRE_HOURS = int(
    os.environ.get("JWT_EXPIRE_HOURS", "12")
)

APP_ENV = os.environ.get("APP_ENV", "production")


# ============================================================
# MENU
# ============================================================

MENU_ITEMS: dict[str, dict[str, Any]] = {
    "ESPRESSO": {
        "name": "Espresso",
        "price": 180
    },
    "LATTE": {
        "name": "Caffe Latte",
        "price": 240
    },
    "COLD_BREW": {
        "name": "Cold Brew",
        "price": 260
    },
    "NACHOS": {
        "name": "Loaded Nachos",
        "price": 320
    },
    "MARGHERITA": {
        "name": "Margherita Pizza",
        "price": 450
    }
}

ALLOWED_STATUSES = {
    "PENDING_PAYMENT",
    "PAYMENT_FAILED",
    "NEW",
    "PREPARING",
    "READY",
    "COMPLETED",
    "CANCELLED"
}

ORDER_TRANSITIONS = {
    "PENDING_PAYMENT": {"CANCELLED"},
    "PAYMENT_FAILED": {"CANCELLED"},
    "NEW": {"PREPARING", "CANCELLED"},
    "PREPARING": {"READY", "CANCELLED"},
    "READY": {"COMPLETED", "CANCELLED"},
    "COMPLETED": set(),
    "CANCELLED": set(),
}


# ============================================================
# AWS DYNAMODB CONNECTION
# ============================================================

dynamodb = boto3.resource(
    "dynamodb",
    region_name=AWS_REGION
)

orders_table = dynamodb.Table(TABLE_NAME)


# ============================================================
# FASTAPI APPLICATION
# ============================================================

app = FastAPI(
    title="QR Venue Ordering MVP",
    version="0.1.0"
)


# ============================================================
# REQUEST MODELS
# ============================================================

class LoginRequest(BaseModel):
    pin: str = Field(..., min_length=1)


class CreateOrderRequest(BaseModel):
    table_number: str = Field(..., min_length=1)
    item_id: str = Field(..., min_length=1)
    quantity: int = Field(..., ge=1, le=50)
    notes: str | None = None


class UpdateStatusRequest(BaseModel):
    status: Literal[
        "NEW",
        "PREPARING",
        "READY",
        "COMPLETED",
        "CANCELLED"
    ]


class CreatePaymentRequest(BaseModel):
    order_id: str = Field(..., min_length=1)


class SimulatePaymentRequest(BaseModel):
    order_id: str = Field(..., min_length=1)
    payment_id: str = Field(..., min_length=1)
    outcome: Literal[
        "SUCCESS",
        "FAILURE"
    ]


# ============================================================
# HELPER: NORMALIZE DYNAMODB DECIMAL VALUES
# ============================================================

def _normalize_value(value: Any) -> Any:

    if isinstance(value, Decimal):
        return (
            int(value)
            if value % 1 == 0
            else float(value)
        )

    if isinstance(value, list):
        return [
            _normalize_value(item)
            for item in value
        ]

    if isinstance(value, dict):
        return {
            key: _normalize_value(val)
            for key, val in value.items()
        }

    return value


# ============================================================
# HELPER: CREATE JWT TOKEN
# ============================================================

def _create_staff_token() -> str:

    if not JWT_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Staff authentication is not configured"
        )

    now = datetime.now(timezone.utc)

    payload = {
        "sub": "venue_staff",
        "role": "staff",
        "iat": int(now.timestamp()),
        "exp": int(
            (now + timedelta(hours=JWT_EXPIRE_HOURS)).timestamp()
        )
    }

    return jwt.encode(
        payload,
        JWT_SECRET,
        algorithm=JWT_ALGORITHM
    )


# ============================================================
# HELPER: VERIFY STAFF AUTHENTICATION
# ============================================================

def verify_staff_token(
    authorization: str | None = Header(default=None)
) -> dict[str, Any]:

    if (
        not authorization
        or not authorization.startswith("Bearer ")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Bearer token"
        )

    if not JWT_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Staff authentication is not configured"
        )

    token = authorization.split(" ", 1)[1].strip()

    try:
        payload = jwt.decode(
            token,
            JWT_SECRET,
            algorithms=[JWT_ALGORITHM]
        )

        return payload

    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token expired"
        )

    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token"
        )


# ============================================================
# ROUTE 1: HEALTH CHECK
# ============================================================

@app.get("/health")
def health() -> dict[str, str]:

    return {
        "status": "ok",
        "table": TABLE_NAME
    }


# ============================================================
# ROUTE 2: GET MENU
# ============================================================

@app.get("/menu")
def get_menu() -> dict[str, Any]:

    return {
        "items": MENU_ITEMS
    }


# ============================================================
# ROUTE 3: STAFF LOGIN
# ============================================================

@app.post("/auth/login")
def staff_login(
    body: LoginRequest
) -> dict[str, Any]:

    if not STAFF_PIN or not JWT_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Staff authentication is not configured"
        )

    if body.pin != STAFF_PIN:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid PIN"
        )

    token = _create_staff_token()

    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in_hours": JWT_EXPIRE_HOURS
    }


# ============================================================
# PAYMENT PROVIDER BOUNDARY
# ============================================================

class DummyPaymentProvider:
    """Creates references only; this provider never contacts a payment network."""

    @staticmethod
    def create_reference() -> str:
        return f"DUMMY-{uuid.uuid4()}"

    @staticmethod
    def simulate_outcome(outcome: Literal["SUCCESS", "FAILURE"]) -> bool:
        return outcome == "SUCCESS"


payment_provider = DummyPaymentProvider()


def _apply_payment_result(
    order_id: str,
    payment_id: str,
    succeeded: bool
) -> dict[str, Any]:
    """Apply a verified provider result using the shared order lifecycle."""

    now = datetime.now(timezone.utc).isoformat()
    payment_status = "PAID" if succeeded else "FAILED"
    order_status = "NEW" if succeeded else "PAYMENT_FAILED"
    update_expression = (
        "SET payment_status = :payment_status, "
        "#status = :order_status, updated_at = :updated_at"
    )
    values = {
        ":payment_status": payment_status,
        ":order_status": order_status,
        ":updated_at": now,
    }
    if succeeded:
        update_expression += ", paid_at = :paid_at"
        values[":paid_at"] = now

    try:
        response = orders_table.update_item(
            Key={"order_id": order_id},
            UpdateExpression=update_expression,
            ConditionExpression=(
                Attr("payment_status").eq("PENDING")
                & Attr("payment_id").eq(payment_id)
                & Attr("status").eq("PENDING_PAYMENT")
            ),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW"
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Payment has already been processed or order state changed"
            )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not update payment status"
        )

    return _normalize_value(response["Attributes"])


# ============================================================
# ROUTE 5: CREATE PAYMENT
# ============================================================

@app.post("/payments/create")
def create_payment(
    body: CreatePaymentRequest
) -> dict[str, Any]:

    # 1. Retrieve the order from DynamoDB
    response = orders_table.get_item(
        Key={"order_id": body.order_id}
    )

    order = response.get("Item")

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    # 2. Ensure the order is awaiting payment
    if (
        order.get("status") != "PENDING_PAYMENT"
        or order.get("payment_status") != "PENDING"
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order is not awaiting payment"
        )

    # 3. Return an existing pending payment if one exists
    if order.get("payment_id"):
        return {
            "order_id": body.order_id,
            "payment_id": order["payment_id"],
            "amount": _normalize_value(order["total_price"]),
            "payment_status": order["payment_status"],
            "payment_method": order.get("payment_method")
        }

    # 4. Generate a dummy payment reference
    payment_id = payment_provider.create_reference()

    # 5. Store the payment reference in DynamoDB
    try:
        orders_table.update_item(
            Key={"order_id": body.order_id},
            UpdateExpression=(
                "SET payment_id = :payment_id, "
                "payment_method = :method"
            ),
            ConditionExpression=(
                Attr("status").eq("PENDING_PAYMENT")
                & Attr("payment_status").eq("PENDING")
                & (
                    Attr("payment_id").not_exists()
                    | Attr("payment_id").eq(None)
                )
            ),
            ExpressionAttributeValues={
                ":payment_id": payment_id,
                ":method": "DUMMY"
            }
        )

    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Could not initiate payment"
            )
        # Concurrent initiation may have created a reference; return that same
        # pending payment so client retries remain safe and idempotent.
        latest = orders_table.get_item(Key={"order_id": body.order_id}).get("Item")
        if (
            latest
            and latest.get("status") == "PENDING_PAYMENT"
            and latest.get("payment_status") == "PENDING"
            and latest.get("payment_id")
        ):
            return {
                "order_id": body.order_id,
                "payment_id": latest["payment_id"],
                "amount": _normalize_value(latest["total_price"]),
                "payment_status": latest["payment_status"],
                "payment_method": latest.get("payment_method")
            }
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order is not awaiting payment"
        )

    # 6. Return payment details
    return {
        "order_id": body.order_id,
        "payment_id": payment_id,
        "amount": _normalize_value(order["total_price"]),
        "payment_status": "PENDING",
        "payment_method": "DUMMY"
    }


# ============================================================
# ROUTE 6: SIMULATE PAYMENT (DEVELOPMENT ONLY)
# ============================================================

@app.post("/payments/simulate")
def simulate_payment(
    body: SimulatePaymentRequest
) -> dict[str, Any]:

    # 1. Disable simulation outside development
    if APP_ENV != "development":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Payment simulation is disabled"
        )

    # 2. Retrieve the order
    response = orders_table.get_item(
        Key={"order_id": body.order_id}
    )

    order = response.get("Item")

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    # 3. Verify the payment reference
    if order.get("payment_id") != body.payment_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment reference"
        )

    if order.get("payment_status") != "PENDING":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Payment has already been processed"
        )

    # 4. The dummy provider simulates a provider result; the shared lifecycle
    # function applies that result with conditional updates.
    succeeded = payment_provider.simulate_outcome(body.outcome)
    updated_order = _apply_payment_result(body.order_id, body.payment_id, succeeded)

    return {
        "message": "Payment simulation completed",
        "order_id": body.order_id,
        "payment_id": body.payment_id,
        "payment_status": updated_order["payment_status"],
        "order_status": updated_order["status"]
    }

# ============================================================
# ROUTE 4: CREATE ORDER
# ============================================================

@app.post(
    "/orders",
    status_code=status.HTTP_201_CREATED
)
def create_order(
    body: CreateOrderRequest
) -> dict[str, Any]:

    item_key = body.item_id.strip().upper()

    if item_key not in MENU_ITEMS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unknown item_id '{body.item_id}'. "
                f"Valid IDs: {list(MENU_ITEMS.keys())}"
            )
        )

    menu_entry = MENU_ITEMS[item_key]

    order_id = str(uuid.uuid4())

    created_at = datetime.now(
        timezone.utc
    ).isoformat()

    unit_price = menu_entry["price"]

    item = {
        "order_id": order_id,
        "table_number": str(body.table_number).strip(),
        "item_id": item_key,
        "item_name": menu_entry["name"],
        "quantity": int(body.quantity),
        "unit_price": unit_price,
        "total_price": unit_price * int(body.quantity),
        "status": "PENDING_PAYMENT",
        "payment_status": "PENDING",
        "payment_method": None,
        "payment_id": None,
        "created_at": created_at
    }

    if body.notes:
        item["notes"] = body.notes.strip()

    try:
        orders_table.put_item(
            Item=item
        )

    except Exception:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not create order"
        )

    return {
        "order": _normalize_value(item)
    }


# ============================================================
# ROUTE 5: LIST ORDERS
# Supports multiple statuses and pagination
# ============================================================

@app.get("/orders")
def list_orders(
    status_filter: str = Query(
        default="NEW,PREPARING",
        alias="status"
    ),
    _staff: dict[str, Any] = Depends(verify_staff_token)
) -> dict[str, Any]:

    requested_statuses = [
        s.strip().upper()
        for s in status_filter.split(",")
        if s.strip()
    ]

    invalid_statuses = [
        s for s in requested_statuses
        if s not in ALLOWED_STATUSES
    ]

    if invalid_statuses:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid statuses: {invalid_statuses}"
        )

    collected: list[dict[str, Any]] = []

    seen_ids: set[str] = set()

    try:

        for st in requested_statuses:

            scan_kwargs = {
                "FilterExpression": Attr("status").eq(st)
            }

            while True:

                resp = orders_table.scan(
                    **scan_kwargs
                )

                for raw_item in resp.get("Items", []):

                    normalized = _normalize_value(
                        raw_item
                    )

                    order_id = normalized.get(
                        "order_id"
                    )

                    if order_id and order_id not in seen_ids:

                        seen_ids.add(order_id)

                        collected.append(normalized)

                    elif not order_id:

                        collected.append(normalized)

                last_key = resp.get(
                    "LastEvaluatedKey"
                )

                if not last_key:
                    break

                scan_kwargs["ExclusiveStartKey"] = last_key

    except Exception:

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not retrieve orders"
        )

    collected.sort(
        key=lambda x: str(
            x.get("created_at", "")
        )
    )

    return {
        "orders": collected
    }


# ============================================================
# ROUTE 6: UPDATE ORDER STATUS
# ============================================================

@app.patch("/orders/{order_id}/status")
def update_order_status(
    order_id: str,
    body: UpdateStatusRequest,
    _staff: dict[str, Any] = Depends(verify_staff_token)
) -> dict[str, Any]:

    next_status = body.status.upper()

    if next_status not in ALLOWED_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid status"
        )

    existing = orders_table.get_item(Key={"order_id": order_id}).get("Item")
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    current_status = existing.get("status")
    if next_status not in ORDER_TRANSITIONS.get(current_status, set()):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot move order from {current_status} to {next_status}"
        )

    updated_at = datetime.now(timezone.utc).isoformat()

    condition = Attr("status").eq(current_status)
    if next_status in {"PREPARING", "READY", "COMPLETED"}:
        # Only a paid order can enter or remain in kitchen workflow states.
        condition = condition & Attr("payment_status").eq("PAID")

    try:

        resp = orders_table.update_item(
            Key={
                "order_id": order_id
            },

            UpdateExpression=(
                "SET #st = :st, updated_at = :ua"
            ),

            ExpressionAttributeNames={
                "#st": "status"
            },

            ExpressionAttributeValues={
                ":st": next_status,
                ":ua": updated_at
            },

            ConditionExpression=condition,

            ReturnValues="ALL_NEW"
        )

    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Order state changed or order is not paid"
            )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not update order status"
        )

    return {
        "order": _normalize_value(
            resp.get("Attributes", {})
        )
    }


# ============================================================
# AWS LAMBDA HANDLER
# ============================================================

handler = Mangum(app, api_gateway_base_path="/prod")
