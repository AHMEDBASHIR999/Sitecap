import json
from unittest.mock import patch
from PIL import Image, ImageDraw
from django.test import TestCase, Client
from API.ebay_research import (
    parse_links_input,
    title_tokens,
    clean_search_keywords,
    parse_realistic_price,
    compute_real_visual_match_score,
    process_ali_for_record,
)


class EbayResearchTestCase(TestCase):
    def setUp(self):
        self.client = Client()

    def test_ebay_research_page_loads(self):
        """Test both /ebay-research/ and /ebayresearch/ URLs load successfully"""
        resp1 = self.client.get('/ebay-research/')
        self.assertEqual(resp1.status_code, 200)
        self.assertContains(resp1, "eBay vs AliExpress Visual Research")
        self.assertContains(resp1, "EBAY_CLIENT_ID")
        self.assertContains(resp1, "sort-multiselect")
        self.assertContains(resp1, "filter-multiselect")
        self.assertContains(resp1, "buildResearchWorkerBlobUrl")
        self.assertContains(resp1, "acquireBackgroundWorkLock")

        resp2 = self.client.get('/ebayresearch/')
        self.assertEqual(resp2.status_code, 200)
        self.assertContains(resp2, "EBAY_CLIENT_ID")

    def test_link_parsing_uk(self):
        """Test parsing of UK eBay links and sold counts"""
        text = """
        https://www.ebay.co.uk/itm/123456789012 18 sold
        https://www.ebay.co.uk/itm/987654321098
        """
        items_map, raw_count = parse_links_input(text, country="UK")
        self.assertEqual(raw_count, 2)
        self.assertIn("123456789012", items_map)
        self.assertEqual(items_map["123456789012"]["sold"], 18)
        self.assertEqual(items_map["123456789012"]["country"], "UK")

    def test_link_parsing_auto_detection(self):
        """Test auto-detection of country from link domain"""
        text = """
        https://www.ebay.co.uk/itm/111111111111 (sold 5)
        https://www.ebay.com.au/itm/222222222222
        https://www.ebay.com/itm/333333333333 (12 sold)
        """
        items_map, raw_count = parse_links_input(text, country="AUTO")
        self.assertEqual(raw_count, 3)
        self.assertEqual(items_map["111111111111"]["country"], "UK")
        self.assertEqual(items_map["222222222222"]["country"], "AUS")
        self.assertEqual(items_map["333333333333"]["country"], "USA")

    def test_empty_run_validation(self):
        """Test that running with empty links yields clear validation error"""
        resp = self.client.post(
            '/ebay-research/api/run/',
            data=json.dumps({"links": ""}),
            content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data["success"])
        self.assertIn("at least one eBay item link", data["message"])

    def test_test_connection_invalid_service(self):
        """Test validation on test connection endpoint"""
        resp = self.client.post(
            '/ebay-research/api/test/',
            data=json.dumps({"service": "invalid_svc"}),
            content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400)

    def test_export_endpoints(self):
        """Test HTML, CSV, and JSON export endpoints"""
        sample_results = [{
            "id": "123456789012",
            "country": "UK",
            "country_name": "United Kingdom",
            "ts": 1700000000,
            "age": "2.5d",
            "curr": "£",
            "currency_code": "GBP",
            "title": "Vintage Mechanical Watch",
            "price": 45.0,
            "sold": 10,
            "seller": "top_seller_uk",
            "loc": "GB",
            "link": "https://www.ebay.co.uk/itm/123456789012",
            "thumb": "https://i.ebayimg.com/thumb.jpg",
            "large": "https://i.ebayimg.com/large.jpg",
            "spread": 25.0,
            "top3": [{
                "title": "Retro Mechanical Wristwatch",
                "price": 20.0,
                "score": 85.5,
                "url": "https://www.aliexpress.com/item/999.html",
                "img": "https://ali.com/img.jpg",
                "trusted": 1,
                "vol": 120
            }]
        }]
        sample_summary = {
            "total_links": 1,
            "unique_items": 1,
            "loaded_items": 1,
            "matches_70_plus": 1,
            "avg_spread": 25.0,
            "hot_items": 1,
            "elapsed_seconds": 1.2
        }

        # Test HTML export
        resp_html = self.client.post(
            '/ebay-research/api/export/',
            data=json.dumps({"format": "html", "results": sample_results, "summary": sample_summary}),
            content_type="application/json"
        )
        self.assertEqual(resp_html.status_code, 200)
        self.assertEqual(resp_html['Content-Type'], 'text/html; charset=utf-8')
        html_body = resp_html.content.decode('utf-8')
        self.assertIn("Vintage Mechanical Watch", html_body)
        self.assertIn("ms-sort", html_body)
        self.assertIn("ms-flt", html_body)

        # Test CSV export
        resp_csv = self.client.post(
            '/ebay-research/api/export/',
            data=json.dumps({"format": "csv", "results": sample_results, "summary": sample_summary}),
            content_type="application/json"
        )
        self.assertEqual(resp_csv.status_code, 200)
        self.assertEqual(resp_csv['Content-Type'], 'text/csv; charset=utf-8')
        self.assertIn("Vintage Mechanical Watch", resp_csv.content.decode('utf-8'))

        # Test JSON export
        resp_json = self.client.post(
            '/ebay-research/api/export/',
            data=json.dumps({"format": "json", "results": sample_results, "summary": sample_summary}),
            content_type="application/json"
        )
        self.assertEqual(resp_json.status_code, 200)
        self.assertEqual(resp_json['Content-Type'], 'application/json; charset=utf-8')
        data = json.loads(resp_json.content.decode('utf-8'))
        self.assertEqual(len(data["results"]), 1)

    def test_visual_match_separation_no_flat_score(self):
        """Exact matching product should score significantly higher than a wrong generic lookalike"""
        # eBay calendar mat on wooden desk
        eb_cal = Image.new("RGB", (200, 200), (190, 150, 110))
        d1 = ImageDraw.Draw(eb_cal)
        d1.rectangle([25, 30, 175, 170], fill=(15, 15, 15))
        for r in range(3):
            for c in range(4):
                d1.rectangle([35 + c * 34, 60 + r * 32, 62 + c * 34, 85 + r * 32], fill=(40 + c * 50, 120, 220 - r * 60))

        # Exact AliExpress calendar mat on white studio background
        al_exact = Image.new("RGB", (200, 200), (255, 255, 255))
        d2 = ImageDraw.Draw(al_exact)
        d2.rectangle([20, 25, 180, 175], fill=(18, 18, 18))
        for r in range(3):
            for c in range(4):
                d2.rectangle([32 + c * 34, 58 + r * 32, 60 + c * 34, 84 + r * 32], fill=(45 + c * 48, 125, 215 - r * 58))

        # Wrong plain blue box
        al_wrong = Image.new("RGB", (200, 200), (255, 255, 255))
        d3 = ImageDraw.Draw(al_wrong)
        d3.rectangle([60, 60, 140, 150], fill=(30, 120, 220))

        eb_toks = title_tokens("2027 Calendar Desk Mat Mouse Pad Non-Slip Rubber Base")
        exact_score = compute_real_visual_match_score(
            eb_cal, al_exact, eb_toks, title_tokens("2027 Calendar Mousepad Desk Mat Full Year"), rank_idx=2
        )
        wrong_score = compute_real_visual_match_score(
            eb_cal, al_wrong, eb_toks, title_tokens("Blue Storage Case Organizer Box"), rank_idx=0
        )
        self.assertGreater(exact_score, 78.0)
        self.assertLess(wrong_score, 60.0)
        self.assertGreater(exact_score - wrong_score, 22.0)

    def test_choice_first_supplier_ranking_and_collage_recovery(self):
        """
        Verify Choice + higher-sales exact matches beat 0-sold/random listings and collage
        recovery finds exact suppliers via multi-pass search.
        """
        eb_img = Image.new("RGB", (200, 200), (255, 255, 255))
        d = ImageDraw.Draw(eb_img)
        d.rectangle([30, 30, 170, 170], fill=(20, 20, 20))
        d.rectangle([45, 50, 155, 95], fill=(60, 180, 220))

        al_good = eb_img.copy()
        al_wrong = Image.new("RGB", (200, 200), (240, 240, 240))
        ImageDraw.Draw(al_wrong).ellipse([60, 60, 140, 140], fill=(200, 40, 40))

        rec = {
            "id": "128262979961",
            "country": "UK",
            "res": {"title": "2027 Calendar Desk Mat & Mouse Pad Non-Slip Base"},
            "raw1": b"fake-jpeg-raw1",
            "crop_raw": b"fake-jpeg-crop",
            "core_raw": b"fake-jpeg-core",
            "raw2": None,
            "orig_im1": eb_img,
            "clip_im1": eb_img,
            "core_im1": eb_img,
            "clip_im2": None,
            "emb": None,
        }

        img_by_url = {
            "https://ali.test/wrong.jpg": al_wrong,
            "https://ali.test/random.jpg": al_good,
            "https://ali.test/choice.jpg": al_good,
        }

        def fake_fetch(sess, url):
            base_u = url.replace("_220x220.jpg", "")
            im = img_by_url.get(base_u)
            return (b"img", im.copy()) if im is not None else (None, None)

        def fake_img_api(sess, img_bytes, country_code, ak, as_, at, count="25", error_tracker=None, sort=None, cap_flags=None):
            if sort == "LAST_VOLUME_DESC":
                return [{
                    "product_id": "2002",
                    "product_title": "2027 Calendar Mousepad Desk Mat Full Year",
                    "product_main_image_url": "https://ali.test/choice.jpg",
                    "target_sale_price": "2.13",
                    "lastest_volume": 8,
                    "evaluate_rate": "98.0%",
                    "is_choice": True,
                }]
            return [
                {
                    "product_id": "1001",
                    "product_title": "Red Ball Desk Ornament",
                    "product_main_image_url": "https://ali.test/wrong.jpg",
                    "target_sale_price": "5.29",
                    "lastest_volume": 0,
                },
                {
                    "product_id": "1002",
                    "product_title": "Mini Mouse Pad 2027 Calendar Edition",
                    "product_main_image_url": "https://ali.test/random.jpg",
                    "target_sale_price": "2.69",
                    "lastest_volume": 0,
                },
            ]

        def fake_text_api(sess, keywords, country_code, ak, as_, at, cap_flags=None, page_size=15):
            return [{
                "product_id": "2002",
                "product_title": "2027 Calendar Mousepad Desk Mat Full Year",
                "product_main_image_url": "https://ali.test/choice.jpg",
                "target_sale_price": "2.13",
                "lastest_volume": 8,
                "evaluate_rate": "98.0%",
                "is_choice": True,
            }]

        with patch("API.ebay_research.fetch_bytes_and_pil", side_effect=fake_fetch), \
             patch("API.ebay_research.call_aliexpress_ds_api", side_effect=fake_img_api), \
             patch("API.ebay_research.call_aliexpress_text_search", side_effect=fake_text_api):
            out = process_ali_for_record(rec, None, "ak", "as", "at", supplier_mode="choice_first")

        self.assertGreaterEqual(len(out["top3"]), 2)
        top1 = out["top3"][0]
        self.assertIn("2002", top1["url"])
        self.assertEqual(top1["choice"], 1)
        self.assertEqual(top1["price"], 2.13)
        self.assertEqual(top1["vol"], 8)
        self.assertGreater(top1["score"], 85.0)
        # Wrong plain red ornament should never outrank exact match
        self.assertNotIn("1001", top1["url"])
        self.assertEqual(clean_search_keywords("Prime Drum Washing Machine Cleaner Pro, 12-Pack Free UK"), "prime drum washing machine cleaner pro")
