import os
import sys
import unittest
from datetime import datetime


BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from services.platform_sku_service import ensure_platform_sku_codes


class PlatformSkuServiceTests(unittest.TestCase):
    def test_generates_unique_ascii_alphanumeric_platform_skus(self):
        product = {
            'sourceName': '1688批发',
            'skus': [
                {'combo': {'颜色名称（Название цвета）': '黑色'}},
                {'combo': {'颜色名称（Название цвета）': '白色'}},
            ],
        }

        skus = ensure_platform_sku_codes(product, now=datetime(2026, 7, 12, 9, 30))

        self.assertEqual(2, len({sku['skuCode'] for sku in skus}))
        self.assertTrue(all(sku['skuCode'].isalnum() for sku in skus))
        self.assertEqual([sku['skuCode'] for sku in skus], [sku['offerId'] for sku in skus])

    def test_preserves_existing_unique_erp_platform_sku_and_repairs_duplicate(self):
        product = {
            'platform': 'ozon',
            'skus': [
                {'skuCode': 'ERP-SKU-1'},
                {'skuCode': 'ERP-SKU-1'},
            ],
        }

        skus = ensure_platform_sku_codes(product, now=datetime(2026, 7, 12, 9, 30))

        self.assertEqual('ERP-SKU-1', skus[0]['skuCode'])
        self.assertNotEqual('ERP-SKU-1', skus[1]['skuCode'])
        self.assertEqual(2, len({sku['skuCode'] for sku in skus}))

    def test_preserves_marketplace_sku_before_generating_platform_sku(self):
        product = {'platform': 'ozon', 'skus': [{'sku': '204152133'}]}

        skus = ensure_platform_sku_codes(product, now=datetime(2026, 7, 12, 9, 30))

        self.assertEqual('204152133', skus[0]['sourceSku'])
        self.assertTrue(skus[0]['skuCode'].isalnum())
        self.assertTrue(skus[0]['skuCode'].startswith('OZ204152133'))


    def test_generates_ascii_letter_digit_codes_and_preserves_numeric_source_body(self):
        product = {
            'id': 'product-1',
            'sourceName': '中文标题',
            'skus': [
                {'sourceSku': '竞品-204152133'},
                {'sourceSku': '竞品-204152133'},
                {'sourceSku': 'SKU-A'},
                {},
            ],
        }

        skus = ensure_platform_sku_codes(product, now=datetime(2026, 7, 12, 9, 30))

        codes = [sku['skuCode'] for sku in skus]
        self.assertEqual(4, len(set(codes)))
        self.assertTrue(codes[0].startswith('OZ204152133X'))
        self.assertTrue(all(code.isascii() and code.isalnum() for code in codes))
        self.assertTrue(all(code.startswith('OZ') for code in codes))
        self.assertEqual([code for code in codes], [sku['offerId'] for sku in skus])

    def test_preserves_existing_user_offer_id_barcode_and_source_sku(self):
        product = {
            'skus': [{
                'skuCode': 'Manual-Offer-01',
                'offerId': 'Manual-Offer-01',
                'sourceSku': 'SOURCE-200',
                'sku': 'OZON-SKU-999',
                'barcode': '490000000001',
            }],
        }

        ensure_platform_sku_codes(product)

        self.assertEqual('Manual-Offer-01', product['skus'][0]['skuCode'])
        self.assertEqual('Manual-Offer-01', product['skus'][0]['offerId'])
        self.assertEqual('OZON-SKU-999', product['skus'][0]['sku'])
        self.assertEqual('SOURCE-200', product['skus'][0]['sourceSku'])
        self.assertEqual('490000000001', product['skus'][0]['barcode'])


    def test_reserves_manual_codes_and_bounds_numeric_suffixes(self):
        product = {'skus': [{'sku': '7' * 48}, {'sku': '7' * 48}, {'skuCode': 'OZ' + '7' * 48},
                            {'sku': '8' * 60}, {'sku': '１２３'}]}
        rows = ensure_platform_sku_codes(product)
        codes = [row['offerId'] for row in rows]
        self.assertEqual(codes[2], 'OZ' + '7' * 48)
        self.assertEqual(len(set(codes)), 5)
        self.assertTrue(all(code.isascii() and len(code) <= 50 for code in codes))
        self.assertEqual(codes, [row['offerId'] for row in ensure_platform_sku_codes(product)])


if __name__ == '__main__':
    unittest.main()
