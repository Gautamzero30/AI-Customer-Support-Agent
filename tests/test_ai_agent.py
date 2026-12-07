import json
import os
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

for name in (
    "GEMINI_API_KEY",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_REFRESH_TOKEN",
    "DATABASE_URL",
):
    os.environ[name] = "unit-test-placeholder"

from pydantic_ai import ModelRetry

from app import db
from app.ai.agent import (
    SupportDependencies,
    _validate_customer_reply,
    check_inventory,
    get_price_quote,
    get_section,
    list_sections,
    lookup_product,
    place_order,
    search_products,
)
from app.ai.schemas import AgentReply


def context(thread: str = "Customer (buyer@example.com):\nCan you help?"):
    return SimpleNamespace(
        deps=SupportDependencies(
            thread=thread,
            expected_language="en",
            customer_email="buyer@example.com",
        )
    )


def reply(text: str) -> AgentReply:
    return AgentReply(
        action="reply",
        reply=text,
        reasoning="A database lookup returned this information.",
        enough_information=True,
        promises_an_action=False,
    )


class CricketAgentToolTests(unittest.TestCase):
    def test_knowledge_sections_filter_removed_legacy_sections(self) -> None:
        categories = [
            "batting-equipment",
            "cricket-accessories",
            "cricket-balls",
            "cricket-bats",
            "cricket-clothing",
            "cricket-footwear",
            "cricket-kits-and-wholesale",
            "cricket-training-equipment",
            "ground-and-match-equipment",
            "wicketkeeping-equipment",
        ]
        with patch.object(
            db,
            "list_sections",
            return_value=[
                *categories,
                "paddle-boards",
                "brand-and-tone",
                "shelving",
            ],
        ):
            self.assertEqual(list_sections(), [*categories, "brand-and-tone"])

        with patch.object(
            db,
            "get_section",
            return_value=[{"title": "Bat care", "content": "Follow maker instructions."}],
        ):
            self.assertEqual(
                get_section("cricket-bats"),
                "## Bat care\nFollow maker instructions.",
            )
        with self.assertRaises(ModelRetry):
            get_section("paddle-boards")

    def test_product_search_does_not_expose_base_prices(self) -> None:
        with patch.object(
            db,
            "search_active_products",
            return_value=[
                {
                    "sku": "BAT-001",
                    "name": "Cricket Bat",
                    "category": "cricket-bats",
                    "brand": "Example",
                    "model": "Model A",
                    "retail_price_npr": Decimal("5000.00"),
                    "wholesale_price_npr": Decimal("4200.00"),
                }
            ],
        ):
            result = json.loads(search_products(context(), "cricket bat"))

        self.assertEqual(result["matches"][0]["sku"], "BAT-001")
        self.assertNotIn("retail_price_npr", result["matches"][0])
        self.assertNotIn("wholesale_price_npr", result["matches"][0])

    def test_sku_lookup_returns_actual_specs_without_internal_id_or_price(self) -> None:
        product = {
            "id": 7,
            "sku": "BAT-001",
            "name": "Cricket Bat",
            "brand": "Example",
            "model": "Model A",
            "retail_price_npr": Decimal("5000.00"),
        }
        with (
            patch.object(db, "get_product_by_sku", return_value=product),
            patch.object(
                db,
                "get_product_specifications",
                return_value={
                    "specifications": {"weight_g": 1180},
                    "size": "Short Handle",
                    "material": "Willow",
                },
            ),
        ):
            result = json.loads(lookup_product(context(), "BAT-001"))

        self.assertEqual(result["product"]["specifications"], {"weight_g": 1180})
        self.assertEqual(result["product"]["size"], "Short Handle")
        self.assertNotIn("id", result["product"])
        self.assertNotIn("retail_price_npr", result["product"])

    def test_unavailable_sku_is_explicit_and_never_uses_fallback_specs(self) -> None:
        with (
            patch.object(db, "get_product_by_sku", return_value=None),
            patch.object(db, "get_product_specifications") as get_specs,
        ):
            result = json.loads(lookup_product(context(), "UNKNOWN-01"))

        self.assertFalse(result["found"])
        get_specs.assert_not_called()

    def test_missing_product_specifications_remain_unknown(self) -> None:
        with (
            patch.object(
                db,
                "get_product_by_sku",
                return_value={"id": 7, "sku": "BAT-001", "name": "Cricket Bat"},
            ),
            patch.object(db, "get_product_specifications", return_value=None),
        ):
            result = json.loads(lookup_product(context(), "BAT-001"))

        self.assertIsNone(result["product"]["specifications"])
        self.assertIsNone(result["product"]["size"])
        self.assertIsNone(result["product"]["material"])

    def test_missing_inventory_stays_unknown_and_requires_review(self) -> None:
        ctx = context()
        with (
            patch.object(db, "get_product_by_sku", return_value={"id": 7, "sku": "BAT-001"}),
            patch.object(db, "get_inventory", return_value=None),
        ):
            result = json.loads(check_inventory(ctx, "BAT-001", quantity=2))

        self.assertEqual(result["inventory_status"], "unavailable")
        self.assertIsNone(ctx.deps.inventory_checks["bat-001"][0])
        self.assertTrue(ctx.deps.requires_human)

    def test_zero_inventory_is_distinct_from_unknown_inventory(self) -> None:
        ctx = context()
        with (
            patch.object(db, "get_product_by_sku", return_value={"id": 7, "sku": "BAT-001"}),
            patch.object(db, "get_inventory", return_value={"available_quantity": 0}),
        ):
            result = json.loads(check_inventory(ctx, "BAT-001", quantity=1))

        self.assertEqual(result["available_quantity"], 0)
        self.assertFalse(result["sufficient"])
        self.assertFalse(ctx.deps.requires_human)

    def test_inventory_claims_must_match_known_sufficient_stock(self) -> None:
        ctx = context()
        ctx.deps.inventory_checks["bat-001"] = (0, 1)
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("The bat is in stock."))
        _validate_customer_reply(ctx, reply("The bat is out of stock."))

        ctx.deps.inventory_checks["bat-001"] = (5, 1)
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("The bat is unavailable."))
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("Only 4 left."))
        _validate_customer_reply(ctx, reply("Only 5 left."))
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("4 units in stock."))
        _validate_customer_reply(ctx, reply("5 units in stock."))
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("6 units are available."))

    def test_retail_and_verified_wholesale_quotes_use_pricing_resolver(self) -> None:
        product = {
            "id": 7,
            "sku": "BAT-001",
            "retail_price_npr": Decimal("5000.00"),
            "wholesale_price_npr": Decimal("4200.00"),
        }
        with (
            patch.object(db, "get_product_by_sku", return_value=product),
            patch.object(
                db,
                "find_customer",
                side_effect=[
                    {"customer_type": "retail"},
                    {"customer_type": "wholesale"},
                ],
            ),
            patch.object(
                db,
                "get_applicable_pricing_rule",
                side_effect=[
                    {"unit_price_npr": Decimal("5000.00")},
                    {"unit_price_npr": Decimal("4000.00")},
                ],
            ) as pricing,
        ):
            retail = json.loads(get_price_quote(context(), "BAT-001", "retail", 1))
            wholesale = json.loads(get_price_quote(context(), "BAT-001", "wholesale", 10))

        self.assertEqual(retail["unit_price_npr"], "5000.00")
        self.assertEqual(wholesale["unit_price_npr"], "4000.00")
        self.assertEqual(pricing.call_args_list[0].args, (7, "retail", 1))
        self.assertEqual(pricing.call_args_list[1].args, (7, "wholesale", 10))

    def test_missing_or_human_approval_pricing_never_returns_a_quote(self) -> None:
        product = {"id": 7, "sku": "BAT-001", "retail_price_npr": Decimal("5000.00")}
        approval_rule = {
            "requires_human_approval": True,
            "unit_price_npr": Decimal("4000.00"),
        }
        for rule in (None, approval_rule):
            ctx = context()
            with (
                patch.object(db, "get_product_by_sku", return_value=product),
                patch.object(db, "find_customer", return_value={"customer_type": "retail"}),
                patch.object(db, "get_applicable_pricing_rule", return_value=rule),
            ):
                result = json.loads(get_price_quote(ctx, "BAT-001", "retail", 1))
            self.assertNotIn("unit_price_npr", result)
            self.assertTrue(ctx.deps.requires_human)

    def test_price_output_requires_matching_resolver_evidence(self) -> None:
        ctx = context()
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("The price is NPR 5000.00."))
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("The price is $5000.00."))
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("The price is NPR 5000.001."))
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("The price is 5000."))

        ctx.deps.allowed_prices.add("5000.00")
        _validate_customer_reply(ctx, reply("The price is NPR 5,000.00."))
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("You receive a 10% discount."))
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("The price includes a discount."))

    def test_order_status_claim_must_match_the_status_checked_in_database(self) -> None:
        ctx = context()
        ctx.deps.verified_order_statuses.add("pending")
        _validate_customer_reply(ctx, reply("The order is pending."))
        with self.assertRaises(ModelRetry):
            _validate_customer_reply(ctx, reply("The order has shipped."))

    def test_order_creation_requires_consent_for_exact_items_and_current_price(self) -> None:
        ctx = context()
        product = {
            "id": 7,
            "sku": "BAT-001",
            "retail_price_npr": Decimal("5000.00"),
        }
        with (
            patch.object(db, "find_customer", return_value={"id": 3, "customer_type": "retail"}),
            patch.object(db, "get_product_by_sku", return_value=product),
            patch.object(db, "get_inventory", return_value={"available_quantity": 5}),
            patch.object(
                db, "get_applicable_pricing_rule", return_value={"unit_price_npr": Decimal("5000.00")}
            ),
            patch.object(db, "create_order") as create_order,
        ):
            result = json.loads(
                place_order(ctx, [SimpleNamespace(sku="BAT-001", quantity=2)])
            )

        self.assertEqual(result["order_status"], "explicit_confirmation_required")
        create_order.assert_not_called()

    def test_order_creation_checks_customer_stock_price_and_actual_saved_status(self) -> None:
        ctx = context(
            "Customer (buyer@example.com):\n"
            "CONFIRM ORDER: BAT-001 x 2 — NPR 5000.00"
        )
        product = {
            "id": 7,
            "sku": "BAT-001",
            "retail_price_npr": Decimal("5000.00"),
        }
        with (
            patch.object(db, "find_customer", return_value={"id": 3, "customer_type": "retail"}),
            patch.object(db, "get_product_by_sku", return_value=product),
            patch.object(db, "get_inventory", return_value={"available_quantity": 5}),
            patch.object(
                db, "get_applicable_pricing_rule", return_value={"unit_price_npr": Decimal("5000.00")}
            ),
            patch.object(db, "create_order", return_value=91) as create_order,
            patch.object(db, "get_order", return_value={"status": "pending"}),
            patch.object(
                db,
                "get_order_items",
                return_value=[{"product_id": 7, "quantity": 2}],
            ),
        ):
            result = json.loads(
                place_order(ctx, [SimpleNamespace(sku="BAT-001", quantity=2)])
            )

        create_order.assert_called_once_with(3, [(7, 2)])
        self.assertEqual(result["order_status"], "pending")
        self.assertFalse(result["inventory_reserved"])
        self.assertFalse(result["payment_verified"])
        self.assertNotIn("id", result)

    def test_unknown_order_inventory_does_not_create_order(self) -> None:
        ctx = context(
            "Customer (buyer@example.com):\n"
            "CONFIRM ORDER: BAT-001 x 2 — NPR 5000.00"
        )
        product = {"id": 7, "sku": "BAT-001"}
        with (
            patch.object(db, "find_customer", return_value={"id": 3, "customer_type": "retail"}),
            patch.object(db, "get_product_by_sku", return_value=product),
            patch.object(db, "get_inventory", return_value=None),
            patch.object(db, "create_order") as create_order,
        ):
            result = json.loads(
                place_order(ctx, [SimpleNamespace(sku="BAT-001", quantity=2)])
            )

        self.assertEqual(result["order_status"], "requires_inventory_review")
        self.assertTrue(ctx.deps.requires_human)
        create_order.assert_not_called()

    def test_prior_unresolved_business_data_blocks_order_creation(self) -> None:
        ctx = context()
        ctx.deps.requires_human = True
        with patch.object(db, "create_order") as create_order:
            result = json.loads(
                place_order(ctx, [SimpleNamespace(sku="BAT-001", quantity=1)])
            )

        self.assertEqual(result["order_status"], "requires_human_review")
        create_order.assert_not_called()


if __name__ == "__main__":
    unittest.main()
