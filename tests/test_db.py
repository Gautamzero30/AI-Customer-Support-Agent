import os
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

os.environ["DATABASE_URL"] = "postgresql://unit-test:unit-test@localhost/unit-test"

from app import db


def cursor_with(*, one=None, many=None):
    cursor = MagicMock()
    cursor.fetchone.return_value = one
    cursor.fetchall.return_value = many or []
    return cursor


def connection_with(*cursors):
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.execute.side_effect = cursors
    return connection


class CricketDatabaseTests(unittest.TestCase):
    def test_start_event_returns_claim_for_new_message(self) -> None:
        connection = connection_with(
            cursor_with(one={"id": 8, "attempts": 1, "status": "processing"})
        )

        with patch("app.db.connect", return_value=connection):
            event = db.start_event("gmail-message-1")

        self.assertEqual(
            event,
            {"id": 8, "attempts": 1, "status": "processing", "claimed": True},
        )
        query, parameters = connection.execute.call_args.args
        self.assertIn("returning id, attempts, status", query)
        self.assertEqual(parameters, ("gmail-message-1",))

    def test_start_event_reports_existing_unclaimed_message_status(self) -> None:
        connection = connection_with(
            cursor_with(one=None),
            cursor_with(one={"id": 8, "attempts": 2, "status": "processing"}),
        )

        with patch("app.db.connect", return_value=connection):
            event = db.start_event("gmail-message-1")

        self.assertEqual(
            event,
            {"id": 8, "attempts": 2, "status": "processing", "claimed": False},
        )
        self.assertIn("where gmail_message_id = %s", connection.execute.call_args.args[0])

    def test_product_lookup_filters_inactive_products(self) -> None:
        product = {"id": 7, "sku": "BAT-7"}
        connection = connection_with(cursor_with(one=product))

        with patch("app.db.connect", return_value=connection):
            result = db.get_product_by_sku("BAT-7")

        self.assertEqual(result, product)
        query, parameters = connection.execute.call_args.args
        self.assertIn("from public.products", query)
        self.assertIn("and is_active", query)
        self.assertEqual(parameters, ("BAT-7",))

    def test_product_specifications_include_size_and_material(self) -> None:
        specifications = {
            "specifications": {"weight_g": 1180},
            "size": "Short Handle",
            "material": "Willow",
        }
        connection = connection_with(cursor_with(one=specifications))

        with patch("app.db.connect", return_value=connection):
            result = db.get_product_specifications(7)

        self.assertEqual(result, specifications)
        query, parameters = connection.execute.call_args.args
        self.assertIn("specifications, size, material", query)
        self.assertEqual(parameters, (7,))

    def test_product_search_checks_name_and_category_and_uses_limit(self) -> None:
        connection = connection_with(cursor_with(many=[{"sku": "BAT-1"}]))

        with patch("app.db.connect", return_value=connection):
            results = db.search_active_products("Cricket bats", limit=5)

        self.assertEqual(results, [{"sku": "BAT-1"}])
        query, parameters = connection.execute.call_args.args
        self.assertIn("name ilike", query)
        self.assertIn("category ilike", query)
        self.assertIn("where is_active", query)
        self.assertEqual(parameters, ("%Cricket bats%", "%cricket-bats%", 5))

    def test_inventory_returns_stock_reserved_and_available_quantities(self) -> None:
        inventory = {
            "stock_quantity": 12,
            "reserved_quantity": 3,
            "available_quantity": 9,
        }
        connection = connection_with(cursor_with(one=inventory))

        with patch("app.db.connect", return_value=connection):
            result = db.get_inventory(4)

        self.assertEqual(result, inventory)
        self.assertEqual(connection.execute.call_args.args[1], (4,))

    def test_pricing_uses_database_resolver_and_rejects_approval_rules(self) -> None:
        rule = {"requires_human_approval": True, "unit_price_npr": None}
        connection = connection_with(cursor_with(one=rule))

        with patch("app.db.connect", return_value=connection):
            result = db.get_applicable_pricing_rule(4, "wholesale", 10)

        self.assertIsNone(result)
        query, parameters = connection.execute.call_args.args
        self.assertIn("public.get_applicable_pricing_rule", query)
        self.assertEqual(parameters, (4, "wholesale", 10))

    def test_find_customer_rejects_ambiguous_contact_matches(self) -> None:
        connection = connection_with(
            cursor_with(many=[{"id": 1}, {"id": 2}])
        )

        with (
            patch("app.db.connect", return_value=connection),
            self.assertRaisesRegex(ValueError, "multiple customers"),
        ):
            db.find_customer(email="customer@example.com")

    def test_create_customer_preserves_customer_type_and_minimal_contact(self) -> None:
        connection = connection_with(cursor_with(one={"id": 12}))

        with patch("app.db.connect", return_value=connection):
            customer_id = db.create_customer(
                "wholesale",
                "shop",
                "  Bat House  ",
                organization_name="  Bat House Ltd. ",
                email=" shop@example.com ",
            )

        self.assertEqual(customer_id, 12)
        _, parameters = connection.execute.call_args.args
        self.assertEqual(
            parameters,
            ("wholesale", "shop", "Bat House", "Bat House Ltd.", "shop@example.com", None),
        )

    def test_create_order_prices_lines_from_database_in_one_transaction(self) -> None:
        connection = connection_with(
            cursor_with(one={"customer_type": "retail"}),
            cursor_with(one={"id": 31}),
            cursor_with(one={"unit_price_npr": Decimal("125.00")}),
            cursor_with(),
        )

        with patch("app.db.connect", return_value=connection):
            order_id = db.create_order(9, [(4, 2)])

        self.assertEqual(order_id, 31)
        connection.transaction.assert_called_once_with()
        calls = connection.execute.call_args_list
        self.assertIn("public.get_applicable_pricing_rule", calls[2].args[0])
        self.assertEqual(calls[2].args[1], ("retail", 4, "retail", 2))
        self.assertEqual(calls[3].args[1], (31, 4, 2, Decimal("125.00")))

    def test_create_order_rolls_back_when_no_automatic_price_exists(self) -> None:
        connection = connection_with(
            cursor_with(one={"customer_type": "wholesale"}),
            cursor_with(one={"id": 32}),
            cursor_with(one=None),
        )

        with (
            patch("app.db.connect", return_value=connection),
            self.assertRaisesRegex(ValueError, "No automatic price"),
        ):
            db.create_order(9, [(4, 2)])

        connection.transaction.return_value.__exit__.assert_called_once()
        self.assertEqual(connection.execute.call_count, 3)

    def test_order_input_rejects_duplicate_products_and_invalid_quantities(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicate product"):
            db.create_order(9, [(4, 1), (4, 2)])
        with self.assertRaisesRegex(ValueError, "must be positive"):
            db.create_order(9, [(4, 0)])

    def test_order_and_item_retrieval_use_order_id(self) -> None:
        order = {"id": 31, "total_amount_npr": Decimal("250.00")}
        items = [{"product_id": 4, "quantity": 2}]
        order_connection = connection_with(cursor_with(one=order))
        items_connection = connection_with(cursor_with(many=items))

        with patch("app.db.connect", return_value=order_connection):
            self.assertEqual(db.get_order(31), order)
        with patch("app.db.connect", return_value=items_connection):
            self.assertEqual(db.get_order_items(31), items)

        self.assertEqual(order_connection.execute.call_args.args[1], (31,))
        self.assertEqual(items_connection.execute.call_args.args[1], (31,))

    def test_customer_order_history_is_bounded_by_requested_limit(self) -> None:
        connection = connection_with(cursor_with(many=[{"id": 31}]))

        with patch("app.db.connect", return_value=connection):
            result = db.get_customer_order_history(9, limit=3)

        self.assertEqual(result, [{"id": 31}])
        query, parameters = connection.execute.call_args.args
        self.assertIn("order by created_at desc, id desc", query)
        self.assertEqual(parameters, (9, 3))


if __name__ == "__main__":
    unittest.main()
