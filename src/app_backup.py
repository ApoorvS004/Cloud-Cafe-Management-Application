
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from typing import Any, Literal
import uuid

import boto3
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

STAFF_PIN = os.environ.get("STAFF_PIN", "1234")

JWT_SECRET = os.environ.get(
    "JWT_SECRET",
    "change-me-in-production"
)

JWT_ALGORITHM = "HS256"

JWT_EXPIRE_HOURS = int(
    os.environ.get("JWT_EXPIRE_HOURS", "12")
)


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
    "NEW",
    "PREPARING",
    "READY",
    "COMPLETED",
    "CANCELLED"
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
        "status": "NEW",
        "created_at": created_at
    }

    if body.notes:
        item["notes"] = body.notes.strip()

    try:
        orders_table.put_item(
            Item=item
        )

    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"DynamoDB put_item failed: {exc}"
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

    except Exception as exc:

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"DynamoDB scan failed: {exc}"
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

    updated_at = datetime.now(
        timezone.utc
    ).isoformat()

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

            ConditionExpression=(
                "attribute_exists(order_id)"
            ),

            ReturnValues="ALL_NEW"
        )

    except orders_table.meta.client.exceptions.ConditionalCheckFailedException:

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    except Exception as exc:

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"DynamoDB update_item failed: {exc}"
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