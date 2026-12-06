import unittest

from cartel.activity_watch import combo_market_filter_reason
from cartel.i18n import LANGUAGES, localize


def combo_with_uncategorized_legs():
    metadata = {
        'question': 'Unusual event with no category tags',
        'title': 'Unusual event',
        'slug': 'unusual-event',
        'category': '',
        'subcategory': '',
        'tags': [],
    }
    return {'legs': [
        {'_market_metadata': dict(metadata)},
        {'_market_metadata': dict(metadata)},
    ]}


class ComboMarketFilterTests(unittest.TestCase):
    def setUp(self):
        self.categories = [
            {'code': 'sports', 'enabled': True, 'keywords': ['football', 'soccer']},
            {'code': 'other', 'enabled': True, 'keywords': []},
        ]

    def test_uncategorized_combo_uses_enabled_other_markets_bucket(self):
        config = {
            'mode': 'service',
            'market_categories': self.categories,
            'market_filters': {'sports': True, 'other': True},
        }
        self.assertIsNone(combo_market_filter_reason(
            combo_with_uncategorized_legs(), config, '0x' + '1' * 40))

    def test_uncategorized_combo_respects_disabled_other_markets_filter(self):
        config = {
            'mode': 'service',
            'market_categories': self.categories,
            'market_filters': {'sports': True, 'other': False},
        }
        self.assertEqual(combo_market_filter_reason(
            combo_with_uncategorized_legs(), config, '0x' + '1' * 40),
            'market_filter_disabled')

    def test_combo_filter_reasons_are_translated_in_every_supported_locale(self):
        phrases = {
            'market_category_unknown': 'тематику рынка не удалось надёжно определить; вход пропущен',
            'market_filter_disabled': 'тематика рынка отключена в настройках этого инстанса',
        }
        for source in phrases.values():
            for locale in LANGUAGES:
                with self.subTest(source=source, locale=locale):
                    translated = localize(source, locale)
                    if locale == 'ru':
                        self.assertEqual(translated, source)
                    else:
                        self.assertNotEqual(translated, source)
            self.assertTrue(localize(source, 'en'))


if __name__ == '__main__':
    unittest.main()
