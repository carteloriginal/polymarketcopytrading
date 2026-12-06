import time
import unittest
from datetime import datetime, timedelta, timezone

from cartel.copy import candidate
from cartel.activity_watch import report_activity_error


class CandidateRatioTests(unittest.TestCase):
    def setUp(self):
        end = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.market = {
            'conditionId': 'condition-1',
            'clobTokenIds': ['token-yes', 'token-no'],
            'outcomes': ['Yes', 'No'],
            'question': 'Will the team win?',
            'slug': 'team-win',
            'endDate': end,
            'active': True,
            'closed': False,
            'acceptingOrders': True,
            'feesEnabled': False,
            '_tags': [{'slug': 'sports'}],
        }
        self.positions = [{
            'asset': 'token-yes', 'source': 'Ehpair', 'size': 100,
            'avgPrice': 0.3, 'conditionId': 'condition-1',
            '_event_key': 'basket:match|market:match-game-1',
        }]
        self.book = {'asks': [{'price': 0.40, 'size': 100}],
                     'bids': [{'price': 0.39, 'size': 100}]}
        self.config = {
            'max_spread': 0.05,
            'buy_spread_filter': False,
            'assigned_trader': {'name': 'Ehpair', 'multiplier': 0.1},
            'market_categories': [{'code': 'sports', 'enabled': True,
                                   'keywords': ['sports']}],
            'market_filters': {'sports': True},
        }

    def test_explicit_event_quantity_keeps_server_ratio(self):
        row, reason = candidate(self.market, self.positions, self.book,
                                dict(self.config, _entry_quantity=10), time.time())
        self.assertIsNone(reason)
        self.assertEqual(row['quantity'], 10)
        self.assertEqual(row['copy_ratio'], 0.1)

    def test_explicit_quantity_without_any_ratio_fails_closed(self):
        config = dict(self.config, _entry_quantity=10, assigned_trader={})
        row, reason = candidate(self.market, self.positions, self.book, config, time.time())
        self.assertIsNone(row)
        self.assertEqual(reason, 'trader_ratio_waiting')

    def test_no_ask_is_rejected_without_building_an_order(self):
        book = {'asks': [], 'bids': [{'price': 0.999, 'size': 50}]}
        row, reason = candidate(self.market, self.positions, book,
                                dict(self.config, _entry_quantity=10), time.time())
        self.assertIsNone(row)
        self.assertEqual(reason, 'empty_book')

    def test_market_without_end_date_and_offer_at_999999_is_eligible(self):
        market=dict(self.market)
        market.pop('endDate')
        book={'asks':[{'price':0.999999,'size':100}], 'bids':[]}
        row,reason=candidate(market,self.positions,book,self.config,time.time())
        self.assertIsNone(reason)
        self.assertAlmostEqual(row['source_target_quantity'],10)
        self.assertAlmostEqual(row['fills'][0]['price'],0.999999)

    def test_async_activity_failure_reaches_dashboard_error_list_and_log(self):
        class Bot:
            execution_errors = []
            logs = []

            def error_logger(self, message):
                self.logs.append(message)

        bot = Bot()
        message = 'ACTIVITY audit [apply audited entry snapshot] wallet: UnboundLocalError'
        report_activity_error(bot, message)
        self.assertEqual(bot.execution_errors, [message])
        self.assertEqual(bot.logs, [message])


if __name__ == '__main__':
    unittest.main()
