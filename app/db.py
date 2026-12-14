from typing import Literal

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.config import settings


def connect() -> psycopg.Connection:
    return psycopg.connect(settings.database_url, autocommit=True, row_factory=dict_row)


def start_event(gmail_message_id: str) -> dict:
    """Claim a message or report the status of an existing event."""
    with connect() as conn:
        event = conn.execute(
            """
            insert into events (gmail_message_id) values (%s)
            on conflict (gmail_message_id) do update
              set attempts = events.attempts + 1, status = 'processing', error = null
              where events.status = 'failed'
            returning id, attempts, status
            """,
            (gmail_message_id,),
        ).fetchone()
        if event is not None:
            return {**event, "claimed": True}

        existing = conn.execute(
            "select id, attempts, status from events where gmail_message_id = %s",
            (gmail_message_id,),
        ).fetchone()
        if existing is None:
            raise RuntimeError(f"Could not retrieve event for Gmail message {gmail_message_id}")
        return {**existing, "claimed": False}


def finish_event(event_id: int, status: str, result: dict) -> None:
    with connect() as conn:
        conn.execute(
            "update events set status = %s, result = %s, processed_at = now() where id = %s",
            (status, Jsonb(result), event_id),
        )


def fail_event(event_id: int, error: str) -> None:
    with connect() as conn:
        conn.execute(
            "update events set status = 'failed', error = %s where id = %s",
            (error, event_id),
        )


def upsert_ticket(gmail_thread_id: str, customer_email: str, subject: str) -> int:
    with connect() as conn:
        row = conn.execute(
            """
            insert into tickets (gmail_thread_id, customer_email, subject)
            values (%s, %s, %s)
            on conflict (gmail_thread_id) do update set updated_at = now()
            returning id
            """,
            (gmail_thread_id, customer_email, subject),
        ).fetchone()
        return row["id"]


def update_ticket(
    ticket_id: int, status: str, category: str | None = None, proposed_action: str | None = None
) -> None:
    with connect() as conn:
        conn.execute(
            """
            update tickets
            set status = %s, category = coalesce(%s, category),
                proposed_action = %s, updated_at = now()
            where id = %s
            """,
            (status, category, proposed_action, ticket_id),
        )


def save_message(
    ticket_id: int, gmail_message_id: str, direction: str, from_address: str, body: str
) -> None:
    with connect() as conn:
        conn.execute(
            """
            insert into messages (ticket_id, gmail_message_id, direction, from_address, body)
            values (%s, %s, %s, %s, %s)
            on conflict (gmail_message_id) do nothing
            """,
            (ticket_id, gmail_message_id, direction, from_address, body),
        )


def list_sections() -> list[str]:
    with connect() as conn:
        rows = conn.execute("select distinct section from knowledge_base order by section").fetchall()
        return [row["section"] for row in rows]


def get_section(section: str) -> list[dict]:
    with connect() as conn:
        return conn.execute(
            "select title, content from knowledge_base where section = %s order by id",
            (section,),
        ).fetchall()


def get_product_by_sku(sku: str) -> dict | None:
    with connect() as conn:
        return conn.execute(
            """
            select id, sku, name, category, brand, model, description, specifications,
                   size, material, retail_price_npr, wholesale_price_npr,
                   warranty_information, is_active, created_at, updated_at
            from public.products
            where sku = %s and is_active
            """,
            (sku,),
        ).fetchone()


def search_active_products(query: str, limit: int = 20) -> list[dict]:
    search_term = query.strip()
    if not search_term:
        raise ValueError("A product search term is required")
    if limit <= 0:
        raise ValueError("Product search limit must be positive")

    category_term = search_term.lower().replace(" ", "-")
    with connect() as conn:
        return conn.execute(
            """
            select id, sku, name, category, brand, model,
                   retail_price_npr, wholesale_price_npr
            from public.products
            where is_active
              and (name ilike %s or category ilike %s)
            order by name, id
            limit %s
            """,
            (f"%{search_term}%", f"%{category_term}%", limit),
        ).fetchall()


def get_product_specifications(product_id: int) -> dict | None:
    with connect() as conn:
        return conn.execute(
            """
            select specifications, size, material
            from public.products
            where id = %s and is_active
            """,
            (product_id,),
        ).fetchone()


def get_inventory(product_id: int) -> dict | None:
    with connect() as conn:
        return conn.execute(
            """
            select inventory.product_id, inventory.stock_quantity,
                   inventory.reserved_quantity, inventory.available_quantity
            from public.inventory as inventory
            join public.products as product on product.id = inventory.product_id
            where inventory.product_id = %s and product.is_active
            """,
            (product_id,),
        ).fetchone()


def get_applicable_pricing_rule(
    product_id: int,
    customer_type: Literal["retail", "wholesale"],
    quantity: int,
) -> dict | None:
    with connect() as conn:
        rule = conn.execute(
            """
            select *
            from public.get_applicable_pricing_rule(%s, %s, %s)
            """,
            (product_id, customer_type, quantity),
        ).fetchone()
    if rule is not None and rule.get("requires_human_approval"):
        return None
    return rule


def find_customer(email: str | None = None, phone: str | None = None) -> dict | None:
    normalized_email = email.strip() if email and email.strip() else None
    normalized_phone = phone.strip() if phone and phone.strip() else None
    if normalized_email is None and normalized_phone is None:
        raise ValueError("An email address or phone number is required")

    with connect() as conn:
        customers = conn.execute(
            """
            select id, customer_type, customer_kind, name, organization_name, email, phone
            from public.customers
            where (%s::text is not null and lower(email) = lower(%s::text))
               or (%s::text is not null and phone = %s::text)
            limit 2
            """,
            (normalized_email, normalized_email, normalized_phone, normalized_phone),
        ).fetchall()

    if len(customers) > 1:
        raise ValueError("Customer contact details match multiple customers")
    return customers[0] if customers else None


def create_customer(
    customer_type: Literal["retail", "wholesale"],
    customer_kind: str,
    name: str,
    organization_name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
) -> int:
    normalized_name = name.strip()
    if not normalized_name:
        raise ValueError("A customer name is required")

    with connect() as conn:
        row = conn.execute(
            """
            insert into public.customers (
                customer_type, customer_kind, name, organization_name, email, phone
            )
            values (%s, %s, %s, %s, %s, %s)
            returning id
            """,
            (
                customer_type,
                customer_kind,
                normalized_name,
                (organization_name.strip() or None) if organization_name else None,
                (email.strip() or None) if email else None,
                (phone.strip() or None) if phone else None,
            ),
        ).fetchone()
        return row["id"]


def create_order(customer_id: int, items: list[tuple[int, int]]) -> int:
    if not items:
        raise ValueError("An order must contain at least one item")
    if any(product_id <= 0 or quantity <= 0 for product_id, quantity in items):
        raise ValueError("Product IDs and quantities must be positive")
    if len({product_id for product_id, _ in items}) != len(items):
        raise ValueError("An order cannot contain duplicate product lines")

    with connect() as conn:
        with conn.transaction():
            customer = conn.execute(
                "select customer_type from public.customers where id = %s",
                (customer_id,),
            ).fetchone()
            if customer is None:
                raise ValueError("Customer does not exist")

            order = conn.execute(
                "insert into public.orders (customer_id) values (%s) returning id",
                (customer_id,),
            ).fetchone()
            order_id = order["id"]
            customer_type = customer["customer_type"]

            for product_id, quantity in items:
                price = conn.execute(
                    """
                    select case
                             when rule.unit_price_npr is not null
                               then rule.unit_price_npr
                             when rule.discount_percent is not null
                               then round(
                                 (case when %s = 'retail'
                                       then product.retail_price_npr
                                       else product.wholesale_price_npr
                                  end) * (100 - rule.discount_percent) / 100,
                                 2
                               )
                           end as unit_price_npr
                    from public.get_applicable_pricing_rule(%s, %s, %s) as rule
                    join public.products as product on product.id = rule.product_id
                    where product.is_active
                      and not rule.requires_human_approval
                    """,
                    (customer_type, product_id, customer_type, quantity),
                ).fetchone()
                if price is None or price["unit_price_npr"] is None:
                    raise ValueError(
                        f"No automatic price is available for product {product_id}"
                    )

                conn.execute(
                    """
                    insert into public.order_items (
                        order_id, product_id, quantity, unit_price_npr
                    )
                    values (%s, %s, %s, %s)
                    """,
                    (order_id, product_id, quantity, price["unit_price_npr"]),
                )

    return order_id


def get_order(order_id: int) -> dict | None:
    with connect() as conn:
        return conn.execute(
            """
            select id, customer_id, status, payment_status, total_amount_npr,
                   created_at, updated_at
            from public.orders
            where id = %s
            """,
            (order_id,),
        ).fetchone()


def get_order_items(order_id: int) -> list[dict]:
    with connect() as conn:
        return conn.execute(
            """
            select id, order_id, product_id, quantity, reserved_quantity,
                   unit_price_npr, line_total_npr, created_at
            from public.order_items
            where order_id = %s
            order by id
            """,
            (order_id,),
        ).fetchall()


def get_customer_order_history(customer_id: int, limit: int = 50) -> list[dict]:
    if limit <= 0:
        raise ValueError("Order history limit must be positive")
    with connect() as conn:
        return conn.execute(
            """
            select id, customer_id, status, payment_status, total_amount_npr,
                   created_at, updated_at
            from public.orders
            where customer_id = %s
            order by created_at desc, id desc
            limit %s
            """,
            (customer_id, limit),
        ).fetchall()
