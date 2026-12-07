import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from email.utils import parseaddr
from typing import Literal, get_args

from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, RunContext

from app import db
from app.ai.language import (
    detect_customer_language,
    language_matches,
    latest_customer_message,
)
from app.ai.model_factory import gemini_model
from app.ai.schemas import AgentReply, Section
from app.config import settings

logger = logging.getLogger(__name__)
_KNOWN_KNOWLEDGE_BASE_SECTIONS = frozenset(
    {"brand-and-tone", "escalation-rules", *(set(get_args(Section)) - {"other"})}
)
_CURRENCY_AMOUNT = re.compile(
    r"(?:\bNPR\b|\bRs\.?\b|रु\.?|₹|\$|€|£|¥|₩)\s*([\d,]+(?:\.\d+)?)"
    r"|\b([\d,]+(?:\.\d+)?)\s*(?:NPR|rupees?|रुपैयाँ|रुपये)\b",
    re.IGNORECASE,
)
_NON_NPR_CURRENCY = re.compile(r"[₹$€£¥₩]")
_AVAILABILITY_CLAIM = re.compile(
    r"\b(?:in stock|out of stock|available|unavailable)\b",
    re.IGNORECASE,
)
_INVENTORY_QUANTITY_CLAIM = re.compile(
    r"\b(?:only\s+(\d+)\s+left|only\s+(\d+)\s+(?:units?\s+)?in stock|"
    r"we (?:only )?have\s+(\d+)|stock of\s+(\d+)|"
    r"(\d+)\s+(?:units?\s+)?in stock|there are\s+(\d+)\s+(?:units?\s+)?in stock|"
    r"(\d+)\s+(?:units?\s+)?(?:are\s+)?available|"
    r"available quantity(?:\s+is|:)?\s*(\d+))\b",
    re.IGNORECASE,
)
_PRICE_CLAIM = re.compile(r"\b(?:price|cost|quote|total (?:price|cost))\b", re.IGNORECASE)
_ORDER_STATUS_CLAIM = re.compile(
    r"\b(?:pending|confirmed|processing|shipped|delivered|cancelled|"
    r"awaiting payment verification)\b",
    re.IGNORECASE,
)
_PAYMENT_VERIFICATION_CLAIM = re.compile(
    r"\b(?:payment (?:is )?(?:verified|received|confirmed)|"
    r"verified (?:your )?payment|payment status|you have paid)\b",
    re.IGNORECASE,
)
_SPECIAL_DISCOUNT_CLAIM = re.compile(
    r"\b\d+(?:\.\d+)?\s*%|\b(?:discount|coupon|promo code|price match)\b",
    re.IGNORECASE,
)
_CUSTOMER_HEADER = re.compile(r"(?m)^Customer \(([^)\n]+)\):")
_ORDER_CONFIRMATION = re.compile(r"\bCONFIRM ORDER\b", re.IGNORECASE)

INSTRUCTIONS = """
You are the customer support agent for a cricket equipment supplier. Answer the latest customer
message using the relevant knowledge section and the controlled catalogue tools.

Knowledge retrieval:
1. Read "brand-and-tone" and "escalation-rules".
2. Read only the section selected by the classifier. Use list_sections and another get_section
   call only when the selected section does not answer the question.
3. Use static knowledge for general equipment education and rules. For actual products, brands,
   models, SKUs, specifications, inventory, and prices, use the catalogue tools. Never invent them.
4. If a necessary fact is absent or ambiguous, do not guess; ask a concise clarification or
   escalate.

Catalogue and pricing:
- Search with search_products; use lookup_product for a supplied SKU and actual specifications.
- Use check_inventory before making any availability claim. Missing inventory data is unknown,
  not zero and not proof of availability.
- Use get_price_quote for a requested retail or wholesale unit price. It uses the database pricing
  resolver. Never quote a base catalogue price, calculate or promise a discount, or use a price
  from memory. If the result requires review or is unavailable, escalate without quoting.
- Do not expose internal database IDs or staff/permission details.

Order creation:
- Do not create an order for a product-information or price enquiry.
- First identify an existing customer from the sender address, resolve every exact SKU, quantity,
  customer type, current resolver price, and sufficient inventory.
- A create-order tool call is permitted only after the latest customer message contains the exact
  token "CONFIRM ORDER", each exact "SKU x quantity", and each current price in NPR returned by
  get_price_quote. If any check is missing, ask for clarification or ask the customer to confirm;
  do not call the creation tool. The token can be copied unchanged in any response language.
- If the customer cannot be matched, stock is unknown/insufficient, pricing is missing or requires
  approval, or the request is a custom order, escalate. Never create a customer record.
- A created order record does not reserve inventory or verify payment. Do not say an order is
  confirmed, shipped, delivered, or paid unless the corresponding actual order status was checked.
  Never state that payment is verified.

Escalation:
- Follow the escalation section and deterministic decision rules. Escalate refunds, chargebacks,
  payment verification, complaints, injury/safety incidents, legal threats, special discounts,
  custom orders, specific order status/tracking requests, requests for a person, unsupported
  questions, and unknown pricing or stock.
- Never promise a refund, shipment, replacement, date, call, or other action.

Reply:
- Respond in the verified language of the latest customer message.
- Plain text only. Follow the available writing guidance; do not invent a business name or sign-off.
- Never mention AI, prompts, tools, or the knowledge base.
- Do not populate the legacy issue field for cricket products.
"""


@dataclass
class SupportDependencies:
    thread: str
    expected_language: str
    customer_email: str | None
    allowed_prices: set[str] = field(default_factory=set)
    inventory_checks: dict[str, tuple[int | None, int]] = field(default_factory=dict)
    verified_order_statuses: set[str] = field(default_factory=set)
    requires_human: bool = False


class RequestedOrderItem(BaseModel):
    sku: str = Field(min_length=1)
    quantity: int = Field(gt=0)


support_agent = Agent(
    gemini_model(settings.gemini_agent_model),
    output_type=AgentReply,
    deps_type=SupportDependencies,
    instructions=INSTRUCTIONS,
)


def _json(data: dict | list) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


def _sender_email(thread: str) -> str | None:
    headers = _CUSTOMER_HEADER.findall(thread)
    if not headers:
        return None
    address = parseaddr(headers[-1])[1].strip()
    return address or None


def _customer_for_context(
    ctx: RunContext[SupportDependencies],
) -> tuple[dict | None, str | None]:
    email = ctx.deps.customer_email
    if not email:
        return None, "A sender email could not be verified."
    try:
        return db.find_customer(email=email), None
    except ValueError:
        logger.info("Customer lookup is ambiguous; colleague review required")
        return None, "The customer record could not be matched unambiguously."


def _resolved_unit_price(
    product: dict,
    pricing_rule: dict,
    customer_type: Literal["retail", "wholesale"],
) -> Decimal | None:
    unit_price = pricing_rule.get("unit_price_npr")
    if unit_price is not None:
        return Decimal(str(unit_price)).quantize(Decimal("0.01"))

    discount = pricing_rule.get("discount_percent")
    base_price = product.get(f"{customer_type}_price_npr")
    if discount is None or base_price is None:
        return None

    return (
        Decimal(str(base_price))
        * (Decimal(100) - Decimal(str(discount)))
        / Decimal(100)
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _normalized_amount(value: str) -> str:
    return format(Decimal(value.replace(",", "")).quantize(Decimal("0.01")), "f")


def _validate_customer_reply(ctx: RunContext[SupportDependencies], output: AgentReply) -> None:
    if output.action == "reply" and not output.reply.strip():
        raise ModelRetry("The reply is empty. Write the email, or set action to escalate.")
    if re.search(r"\b(AI|artificial intelligence|knowledge base)\b", output.reply, re.IGNORECASE):
        raise ModelRetry("Do not mention AI or the knowledge base in the reply.")
    if output.issue is not None:
        raise ModelRetry("Do not use the legacy issue field for cricket equipment.")

    if _PRICE_CLAIM.search(output.reply) and not _CURRENCY_AMOUNT.search(output.reply):
        raise ModelRetry("Do not make an unverified pricing claim.")
    if _NON_NPR_CURRENCY.search(output.reply):
        raise ModelRetry("Only verified NPR prices may be quoted.")

    for match in _CURRENCY_AMOUNT.finditer(output.reply):
        amount = next(value for value in match.groups() if value is not None)
        if "." in amount and len(amount.rsplit(".", 1)[1]) > 2:
            raise ModelRetry("Do not quote a price with unverified precision.")
        try:
            normalized = _normalized_amount(amount)
        except ArithmeticError:
            raise ModelRetry("Do not quote a price that was not verified by the pricing tool.")
        if normalized not in ctx.deps.allowed_prices:
            raise ModelRetry("A quoted price must match a verified database pricing result.")

    if _SPECIAL_DISCOUNT_CLAIM.search(output.reply):
        raise ModelRetry("Do not quote percentage discounts.")
    if _AVAILABILITY_CLAIM.search(output.reply):
        checks = list(ctx.deps.inventory_checks.values())
        if not checks or any(available is None for available, _ in checks):
            raise ModelRetry("Do not make an availability claim without verified inventory.")
        positive_availability = re.search(
            r"\bin stock\b|\bavailable\b",
            output.reply,
            re.IGNORECASE,
        ) and not re.search(r"\b(?:not available|unavailable)\b", output.reply, re.IGNORECASE)
        if positive_availability and any(
            available < requested for available, requested in checks
        ):
            raise ModelRetry("Do not claim availability when verified stock is insufficient.")
        if re.search(r"\b(?:not available|unavailable)\b", output.reply, re.IGNORECASE) and any(
            available >= requested for available, requested in checks
        ):
            raise ModelRetry("Do not claim unavailability when verified stock is sufficient.")
        if re.search(r"\bout of stock\b", output.reply, re.IGNORECASE) and any(
            available > 0 for available, _ in checks
        ):
            raise ModelRetry("Do not claim an item is out of stock when stock is recorded.")
    if matches := _INVENTORY_QUANTITY_CLAIM.search(output.reply):
        claimed_quantity = int(next(value for value in matches.groups() if value is not None))
        if claimed_quantity not in {
            available
            for available, _ in ctx.deps.inventory_checks.values()
            if available is not None
        }:
            raise ModelRetry("Do not state an inventory quantity that was not verified.")
    if _ORDER_STATUS_CLAIM.search(output.reply):
        claimed_statuses = {
            status.casefold()
            for status in re.findall(
                r"\b(?:pending|confirmed|processing|shipped|delivered|cancelled|"
                r"awaiting payment verification)\b",
                output.reply,
                re.IGNORECASE,
            )
        }
        verified_statuses = {status.casefold() for status in ctx.deps.verified_order_statuses}
        if not claimed_statuses or not claimed_statuses.issubset(verified_statuses):
            raise ModelRetry("Do not state an order status that was not checked.")
    if _PAYMENT_VERIFICATION_CLAIM.search(output.reply):
        raise ModelRetry("Payment status is not verified by this support agent.")
    if ctx.deps.requires_human and output.action != "escalate":
        raise ModelRetry("The available business data requires human review; escalate.")


@support_agent.tool_plain
def list_sections() -> list[str]:
    """List only current cricket knowledge and configured support-policy sections."""
    sections = [
        section for section in db.list_sections() if section in _KNOWN_KNOWLEDGE_BASE_SECTIONS
    ]
    logger.info("Knowledge-base sections listed: %s", len(sections))
    return sections


@support_agent.tool_plain
def get_section(section: str) -> str:
    """Retrieve entries for one approved knowledge section."""
    if section not in _KNOWN_KNOWLEDGE_BASE_SECTIONS:
        raise ModelRetry("That section is not available. Call list_sections for valid sections.")
    entries = db.get_section(section)
    if not entries:
        logger.info("Knowledge-base lookup returned no entries for an approved section")
        raise ModelRetry(f"There is no section '{section}'. Call list_sections to see the options.")
    logger.info("Knowledge-base section retrieved: %s", section)
    return "\n\n".join(f"## {entry['title']}\n{entry['content']}" for entry in entries)


@support_agent.tool
def search_products(ctx: RunContext[SupportDependencies], query: str) -> str:
    """Search active catalogue products by name or category, without exposing base prices."""
    if not query.strip():
        raise ModelRetry("Provide a product name or category to search.")
    rows = db.search_active_products(query)
    products = [
        {
            key: row.get(key)
            for key in ("sku", "name", "category", "brand", "model")
            if row.get(key) is not None
        }
        for row in rows
    ]
    return _json({"matches": products})


@support_agent.tool
def lookup_product(ctx: RunContext[SupportDependencies], sku: str) -> str:
    """Look up one active SKU and its actual catalogue specifications."""
    product = db.get_product_by_sku(sku.strip())
    if product is None:
        return _json({"found": False, "reason": "No active product matched that SKU."})

    specifications = db.get_product_specifications(product["id"])
    fields = (
        "sku",
        "name",
        "category",
        "brand",
        "model",
        "description",
        "warranty_information",
    )
    result = {key: product.get(key) for key in fields if product.get(key) is not None}
    result["specifications"] = specifications.get("specifications") if specifications else None
    result["size"] = specifications.get("size") if specifications else None
    result["material"] = specifications.get("material") if specifications else None
    return _json({"found": True, "product": result})


@support_agent.tool
def check_inventory(
    ctx: RunContext[SupportDependencies],
    sku: str,
    quantity: int = Field(default=1, gt=0),
) -> str:
    """Check live available inventory for an active SKU; missing data remains unknown."""
    product = db.get_product_by_sku(sku.strip())
    if product is None:
        return _json({"found": False, "reason": "No active product matched that SKU."})

    inventory = db.get_inventory(product["id"])
    if inventory is None or inventory.get("available_quantity") is None:
        ctx.deps.inventory_checks[sku.casefold()] = (None, quantity)
        ctx.deps.requires_human = True
        return _json({"found": True, "inventory_status": "unavailable"})

    available = int(inventory["available_quantity"])
    ctx.deps.inventory_checks[sku.casefold()] = (available, quantity)
    return _json(
        {
            "found": True,
            "available_quantity": available,
            "requested_quantity": quantity,
            "sufficient": available >= quantity,
        }
    )


@support_agent.tool
def get_price_quote(
    ctx: RunContext[SupportDependencies],
    sku: str,
    customer_type: Literal["retail", "wholesale"],
    quantity: int = Field(gt=0),
) -> str:
    """Quote only the unit price selected by the configured database pricing resolver."""
    product = db.get_product_by_sku(sku.strip())
    if product is None:
        return _json({"found": False, "reason": "No active product matched that SKU."})

    customer, lookup_error = _customer_for_context(ctx)
    if lookup_error:
        ctx.deps.requires_human = True
        return _json({"price_status": "requires_customer_review"})
    if customer is not None and customer["customer_type"] != customer_type:
        ctx.deps.requires_human = True
        return _json({"price_status": "customer_type_mismatch"})
    if customer is None and customer_type == "wholesale":
        ctx.deps.requires_human = True
        return _json({"price_status": "wholesale_eligibility_unverified"})

    rule = db.get_applicable_pricing_rule(product["id"], customer_type, quantity)
    if rule is None or rule.get("requires_human_approval"):
        ctx.deps.requires_human = True
        return _json({"price_status": "unavailable_or_requires_human_approval"})

    unit_price = _resolved_unit_price(product, rule, customer_type)
    if unit_price is None or unit_price < 0:
        ctx.deps.requires_human = True
        return _json({"price_status": "incomplete_pricing_data"})

    ctx.deps.allowed_prices.add(format(unit_price, ".2f"))
    return _json(
        {
            "price_status": "verified",
            "sku": product["sku"],
            "customer_type": customer_type,
            "quantity": quantity,
            "unit_price_npr": format(unit_price, ".2f"),
        }
    )


def _confirmation_matches(
    message: str,
    products: list[tuple[dict, int, Decimal]],
) -> bool:
    if not _ORDER_CONFIRMATION.search(message):
        return False
    for product, quantity, unit_price in products:
        sku = re.escape(product["sku"])
        quantity_pattern = re.compile(
            rf"\b{sku}\s*(?:x|×|qty\s*:?)\s*{quantity}\b",
            re.IGNORECASE,
        )
        if not quantity_pattern.search(message):
            return False
        quoted_price = f"NPR {unit_price:.2f}"
        if quoted_price.casefold() not in message.casefold():
            return False
    return True


@support_agent.tool
def place_order(
    ctx: RunContext[SupportDependencies],
    items: list[RequestedOrderItem],
) -> str:
    """Create an order only after verified customer, price, inventory, and explicit confirmation."""
    if not items:
        return _json({"order_status": "clarification_required"})
    if ctx.deps.requires_human:
        return _json({"order_status": "requires_human_review"})
    skus = [item.sku.strip() for item in items]
    if len({sku.casefold() for sku in skus}) != len(skus):
        return _json({"order_status": "clarification_required", "reason": "Duplicate SKU lines."})

    customer, lookup_error = _customer_for_context(ctx)
    if lookup_error or customer is None:
        ctx.deps.requires_human = True
        return _json({"order_status": "requires_customer_review"})

    products: list[tuple[dict, int, Decimal]] = []
    for item in items:
        sku = item.sku.strip()
        product = db.get_product_by_sku(sku)
        if product is None:
            ctx.deps.requires_human = True
            return _json({"order_status": "requires_product_review"})

        inventory = db.get_inventory(product["id"])
        available = inventory.get("available_quantity") if inventory else None
        ctx.deps.inventory_checks[sku.casefold()] = (
            int(available) if available is not None else None,
            item.quantity,
        )
        if available is None or int(available) < item.quantity:
            ctx.deps.requires_human = True
            return _json(
                {
                    "order_status": "requires_inventory_review",
                    "inventory_status": "unavailable"
                    if available is None
                    else "insufficient",
                }
            )

        rule = db.get_applicable_pricing_rule(
            product["id"], customer["customer_type"], item.quantity
        )
        if rule is None or rule.get("requires_human_approval"):
            ctx.deps.requires_human = True
            return _json({"order_status": "requires_pricing_review"})
        unit_price = _resolved_unit_price(product, rule, customer["customer_type"])
        if unit_price is None:
            ctx.deps.requires_human = True
            return _json({"order_status": "requires_pricing_review"})
        ctx.deps.allowed_prices.add(format(unit_price, ".2f"))
        products.append((product, item.quantity, unit_price))

    latest_message = latest_customer_message(ctx.deps.thread)
    if not _confirmation_matches(latest_message, products):
        return _json({"order_status": "explicit_confirmation_required"})

    order_id = db.create_order(
        customer["id"],
        [(product["id"], quantity) for product, quantity, _ in products],
    )
    order = db.get_order(order_id)
    order_items = db.get_order_items(order_id)
    expected_items = Counter(
        (product["id"], quantity) for product, quantity, _ in products
    )
    actual_items = Counter(
        (item["product_id"], item["quantity"]) for item in order_items
    )
    if order is None or not order.get("status") or actual_items != expected_items:
        ctx.deps.requires_human = True
        return _json({"order_status": "created_but_verification_incomplete"})

    status = str(order["status"])
    ctx.deps.verified_order_statuses.add(status)
    return _json(
        {
            "order_status": status,
            "items": [
                {
                    "sku": product["sku"],
                    "quantity": quantity,
                    "unit_price_npr": format(unit_price, ".2f"),
                }
                for product, quantity, unit_price in products
            ],
            "inventory_reserved": False,
            "payment_verified": False,
        }
    )


@support_agent.output_validator
def check_reply(
    ctx: RunContext[SupportDependencies],
    output: AgentReply,
) -> AgentReply:
    _validate_customer_reply(ctx, output)
    return output


def write_reply(thread: str, section: str, language: str | None = None) -> AgentReply:
    detected = detect_customer_language(thread) if language is None else None
    expected_language = language or (detected.code if detected else None)
    if expected_language is None or expected_language == "unknown":
        return AgentReply(
            action="escalate",
            reply="",
            reasoning="Customer language could not be identified reliably.",
            enough_information=False,
            promises_an_action=False,
        )

    prompt = (
        f"Verified customer-language code: {expected_language}. "
        "Write the entire customer-facing response in this language.\n"
        f"Section picked by the classifier: {section}\n\n{thread}"
    )
    deps = SupportDependencies(
        thread=thread,
        expected_language=expected_language,
        customer_email=_sender_email(thread),
    )
    answer = support_agent.run_sync(prompt, deps=deps).output
    if answer.action == "reply" and not language_matches(answer.reply, expected_language):
        logger.warning(
            "Support reply language mismatch (expected_language=%s); human review required",
            expected_language,
        )
        return AgentReply(
            action="escalate",
            reply="",
            reasoning="Support reply language could not be verified.",
            enough_information=False,
            promises_an_action=False,
        )
    return answer
