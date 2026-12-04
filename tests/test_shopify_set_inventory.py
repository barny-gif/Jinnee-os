"""set_inventory: dry run by default, changeFromQuantity guard + idempotency key (API 2026-04+), refuses bad input and multi-location items (made-up values)."""
import sys, pathlib, unittest
from unittest import mock
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "connectors")); sys.path.insert(0, str(ROOT / "connectors" / "shopify"))
import importlib.util
spec = importlib.util.spec_from_file_location("shop_ops_inv", ROOT / "connectors" / "shopify" / "ops.py")
ops = importlib.util.module_from_spec(spec); spec.loader.exec_module(ops)

def variant(levels):
    return {"productVariant": {"sku": "EX-1", "displayName": "Wooden puzzle", "inventoryItem": {"id": "gid://shopify/InventoryItem/9",
            "inventoryLevels": {"nodes": levels}}}}

ONE = [{"location": {"id": "gid://shopify/Location/1", "name": "Shop"}, "quantities": [{"name": "available", "quantity": 21}]}]

class SetInventoryTest(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        calls = []
        with mock.patch.object(ops, "_graphql", side_effect=lambda q, v, w: calls.append(w) or variant(ONE)):
            out = ops.set_inventory("1001", "14")
        self.assertTrue(out["dry_run"]); self.assertEqual(out["now"], 21); self.assertEqual(out["set_to"], 14)
        self.assertEqual(calls, ["set inventory: read"])

    def test_confirm_writes_with_compare_quantity(self):
        sent = {}
        def fake(q, v, w):
            if w == "set inventory": sent.update(v); return {"inventorySetQuantities": {"userErrors": []}}
            return variant(ONE)
        with mock.patch.object(ops, "_graphql", side_effect=fake):
            out = ops.set_inventory("1001", 14, confirm="yes")
        self.assertTrue(out["written"])
        q = sent["input"]["quantities"][0]
        self.assertEqual((q["quantity"], q["changeFromQuantity"]), (14, 21))
        self.assertNotIn("compareQuantity", q)
        self.assertEqual(sent["input"]["name"], "available")
        self.assertTrue(sent["key"])
        self.assertIn("@idempotent(key: $key)", ops.INV_SET)

    def test_same_value_is_not_written(self):
        with mock.patch.object(ops, "_graphql", return_value=variant(ONE)):
            out = ops.set_inventory("1001", 21, confirm="yes")
        self.assertTrue(out["already"]); self.assertFalse(out["written"])

    def test_refuses_bad_input_and_two_locations(self):
        with self.assertRaises(ops.ConnectorError): ops.set_inventory("abc", 3)
        with self.assertRaises(ops.ConnectorError): ops.set_inventory("1001", -1)
        with self.assertRaises(ops.ConnectorError): ops.set_inventory("1001", "x")
        with mock.patch.object(ops, "_graphql", return_value=variant(ONE + ONE)):
            with self.assertRaises(ops.ConnectorError): ops.set_inventory("1001", 3, confirm="yes")

if __name__ == "__main__":
    unittest.main()
