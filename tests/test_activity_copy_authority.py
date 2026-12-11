import unittest

from cartel.activity_watch import activity_copy_authority


class ActivityCopyAuthorityTests(unittest.TestCase):
    def test_buy_activity_never_authorizes_source_exit(self):
        has_buy, sell_tokens = activity_copy_authority({
            "tokens": {"token-a": {"side": "BUY", "at": 100}},
        })
        self.assertTrue(has_buy)
        self.assertEqual(sell_tokens, set())

    def test_sell_activity_authorizes_only_the_sold_token(self):
        has_buy, sell_tokens = activity_copy_authority({
            "tokens": {
                "token-a": {"side": "SELL", "at": 100},
                "token-b": {"side": "BUY", "at": 101},
            },
        })
        self.assertTrue(has_buy)
        self.assertEqual(sell_tokens, {"token-a"})

    def test_owner_snapshot_filters_buy_tokens_from_exit_authority(self):
        has_buy, sell_tokens = activity_copy_authority([
            {"tokens": {"token-a": {"side": "SELL"}}},
            {"tokens": {"token-b": {"side": "BUY"}}},
        ])
        self.assertTrue(has_buy)
        self.assertEqual(sell_tokens, {"token-a"})


if __name__ == "__main__":
    unittest.main()
