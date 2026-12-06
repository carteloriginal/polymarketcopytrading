import datetime
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from cartel.copy import Copier, candidate
from cartel.license import LicenseError, LicenseSession, apply_instance_config
from cartel.trader_scale import configured_multiplier


def wallet(index):
    return '0x'+format(index, '040x')


def remote_config(count=1):
    traders=[dict(wallet=wallet(i+1),name=f'Trader {i+1}') for i in range(count)]
    return dict(instanceId=1,traders=traders,trader=traders[0] if traders else None,ratio=.1,
        marketFilters={'sports':True},
        marketCategories=[dict(code='sports',enabled=True,keywords=['sports'])],
        copyCombos=True,interfaceLanguage='en')


class MultiTraderConfigTests(unittest.TestCase):
    def test_license_config_accepts_one_two_and_ten_unique_wallets(self):
        for count in (1,2,10):
            with self.subTest(count=count):
                config=apply_instance_config({},remote_config(count))
                self.assertEqual(len(config['assigned_traders']),count)
                self.assertEqual(config['assigned_trader'],config['assigned_traders'][0])
                self.assertEqual({x['multiplier'] for x in config['assigned_traders']},{.1})
                self.assertEqual(config['ratio'],.1)

    def test_obsolete_price_and_duration_limits_are_ignored(self):
        remote=remote_config()
        remote['maxBuyPrice']=0.01
        remote['maxMarketDurationDays']='invalid legacy value'
        config=apply_instance_config({},remote)
        self.assertNotIn('max_price',config)
        self.assertNotIn('max_days',config)

    def test_duplicate_wallets_are_rejected(self):
        config=remote_config(2)
        config['traders'][1]['wallet']=config['traders'][0]['wallet']
        with self.assertRaisesRegex(LicenseError,'invalid trader assignment'):
            apply_instance_config({},config)

    def test_invalid_source_counts_are_rejected(self):
        for count in (0,11):
            with self.subTest(count=count),self.assertRaises(LicenseError):
                apply_instance_config({},remote_config(count))

    def test_assigned_traders_alias_is_supported(self):
        config=remote_config(2)
        config['assignedTraders']=config.pop('traders')
        normalized=apply_instance_config({},config)
        self.assertEqual(len(normalized['assigned_traders']),2)

    def test_legacy_single_trader_config_still_works(self):
        config=remote_config(1)
        config.pop('traders')
        normalized=apply_instance_config({},config)
        self.assertEqual(normalized['assigned_traders'][0]['wallet'],wallet(1))

    def test_license_heartbeat_accepts_a_source_list_update(self):
        session=LicenseSession(1,key='a'*64)
        try:
            now=1_800_000_000.0
            result=dict(valid=True,leaseExpiresAt=datetime.fromtimestamp(
                now+600,timezone.utc).isoformat(),accessToken='x'*40)
            with patch('cartel.license.time.time',return_value=now):
                session._accept(result,initial=True,remote_config=remote_config(1))
            updated=dict(remote_config(2),updatedAt='changed')
            renewed=dict(result,leaseExpiresAt=datetime.fromtimestamp(
                now+630,timezone.utc).isoformat())
            with patch('cartel.license.time.time',return_value=now+30):
                session._accept(renewed,remote_config=updated)
            self.assertIsNone(session._fatal)
            self.assertEqual(len(session.config['traders']),2)
        finally:
            session._stop.set()

    def test_copy_permission_and_ratio_cover_every_assigned_trader(self):
        class Bot(Copier):pass
        bot=Copier.__new__(Bot)
        normalized=apply_instance_config({},remote_config(2))
        bot.c={'assigned_traders':normalized['assigned_traders'],
               'assigned_trader':normalized['assigned_trader'],'ratio':.1}
        bot.assigned_traders=normalized['assigned_traders']
        bot.traders=[(item['name'],item['wallet']) for item in normalized['assigned_traders']]
        for item in normalized['assigned_traders']:
            self.assertTrue(Copier.source_entry_allowed(bot,item['name']))
            self.assertEqual(configured_multiplier(bot,item['name']),.1)
        self.assertFalse(Copier.source_entry_allowed(bot,'Unassigned'))

    def test_candidate_sizes_matching_source_positions_at_shared_ratio(self):
        end=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()
        market=dict(conditionId='condition',clobTokenIds=['yes','no'],outcomes=['Yes','No'],
            question='Will team win?',slug='team-win',endDate=end,active=True,closed=False,
            acceptingOrders=True,feesEnabled=False,_tags=[{'slug':'sports'}])
        positions=[
            dict(asset='yes',source='Trader 1',size=100,avgPrice=.3,conditionId='condition'),
            dict(asset='yes',source='Trader 2',size=50,avgPrice=.4,conditionId='condition'),
        ]
        config=dict(max_spread=.05,buy_spread_filter=True,
            assigned_trader={'name':'Trader 1','multiplier':.1},
            assigned_traders=[dict(name='Trader 1',wallet=wallet(1),multiplier=.1),
                              dict(name='Trader 2',wallet=wallet(2),multiplier=.1)],
            traders=[dict(name='Trader 1',wallet=wallet(1)),dict(name='Trader 2',wallet=wallet(2))],
            _source_wallets={'Trader 1':wallet(1),'Trader 2':wallet(2)},
            market_categories=[dict(code='sports',enabled=True,keywords=['sports'])],
            market_filters={'sports':True})
        book={'asks':[{'price':.4,'size':100}], 'bids':[{'price':.39,'size':100}]}
        row,reason=candidate(market,positions,book,config,datetime.now(timezone.utc).timestamp())
        self.assertIsNone(reason)
        self.assertAlmostEqual(row['source_target_quantity'],15)
        self.assertEqual(row['sources'],['Trader 1','Trader 2'])
        self.assertEqual(row['source_wallets'],{'Trader 1':wallet(1),'Trader 2':wallet(2)})
        self.assertEqual(row['source_sizes'],{'Trader 1':100,'Trader 2':50})

    def test_source_refresh_keeps_removed_sources_only_for_existing_positions(self):
        class Guard:
            config=remote_config(1)
            config['traders'][0].update(name='Trader 3',wallet=wallet(3))
            config['trader']=config['traders'][0]
        class Store:
            display_config={}
            state={}
            def opened(self):
                return [dict(event_source='Trader 1',sources=['Trader 1'],
                    source_wallets={'Trader 1':wallet(1)})]
        class Bot(Copier):pass
        bot=Copier.__new__(Bot);bot.c={'_license_guard':Guard(),'assigned_traders':[
            dict(name='Trader 1',wallet=wallet(1),multiplier=.1)],
            'assigned_trader':dict(name='Trader 1',wallet=wallet(1),multiplier=.1)}
        bot.store=Store();bot.traders=[('Trader 1',wallet(1))]
        bot.assigned_traders=list(bot.c['assigned_traders'])
        bot._assigned_source_signature=Copier._source_signature(bot.assigned_traders)
        bot._exclusive_copy_sources=list(bot.traders);bot._source_registry_checked_at=100
        bot._active_copy_source_wallets={};bot._source_registry_available=True
        bot.error_logger=lambda _:None
        self.assertTrue(Copier.refresh_assigned_traders(bot))
        self.assertEqual(bot.traders,[('Trader 3',wallet(3)),('Trader 1',wallet(1))])
        self.assertTrue(Copier.source_entry_allowed(bot,'Trader 3'))
        self.assertFalse(Copier.source_entry_allowed(bot,'Trader 1'))


if __name__=='__main__':
    unittest.main()
