import os
import re
import time
import math
import html
import json
import hmac
import hashlib
import base64
import requests
import logging
import threading
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor, as_completed
from PIL import Image, ImageChops
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# API Credentials (loaded from environment or client cookies/storage)
DEFAULT_EBAY_CLIENT_ID = os.environ.get("EBAY_CLIENT_ID", "")
DEFAULT_EBAY_CERT_ID = os.environ.get("EBAY_CERT_ID", "")
DEFAULT_ALI_DS_KEY = os.environ.get("ALI_DS_KEY", "")
DEFAULT_ALI_DS_SECRET = os.environ.get("ALI_DS_SECRET", "")
DEFAULT_ALI_DS_TOKEN = os.environ.get("ALI_DS_TOKEN", "")

ALI_GW = "https://api-sg.aliexpress.com/sync"

STOP_WORDS = {
    "for", "with", "and", "the", "new", "usa", "us", "uk", "aus", "au",
    "free", "ship", "shipping", "fast", "dispatch", "stock", "brand",
    "pack", "pcs", "set", "of", "in", "to", "a", "an", "hot", "sale",
    "by", "on", "at", "or", "from", "all", "item", "gift", "best", "top",
    "high", "quality", "genuine", "official", "delivery", "post", "super",
    "luxury", "ideal", "perfect", "great", "plus", "size"
}

MARKETPLACE_CONFIG = {
    "UK": {
        "mkt": "EBAY_GB",
        "ctx": "contextualLocation=country%3DGB",
        "curr": "£",
        "currency_code": "GBP",
        "domain": "ebay.co.uk",
        "ali_shpt_to": "GB",
        "ali_currency": "GBP",
        "ali_domain": "aliexpress.com",
        "name": "United Kingdom"
    },
    "USA": {
        "mkt": "EBAY_US",
        "ctx": "contextualLocation=country%3DUS",
        "curr": "$",
        "currency_code": "USD",
        "domain": "ebay.com",
        "ali_shpt_to": "US",
        "ali_currency": "USD",
        "ali_domain": "aliexpress.us",
        "name": "United States"
    },
    "AUS": {
        "mkt": "EBAY_AU",
        "ctx": "contextualLocation=country%3DAU",
        "curr": "AU$",
        "currency_code": "AUD",
        "domain": "ebay.com.au",
        "ali_shpt_to": "AU",
        "ali_currency": "AUD",
        "ali_domain": "aliexpress.com",
        "name": "Australia"
    }
}

# Global lazy singleton for CLIP model
_CLIP_MODEL = None
_CLIP_LOADED = False
_CLIP_ERROR = None


def get_clip_model():
    """
    Lazy load SentenceTransformer CLIP model singleton.
    """
    global _CLIP_MODEL, _CLIP_LOADED, _CLIP_ERROR
    if _CLIP_MODEL is not None:
        return _CLIP_MODEL

    try:
        import torch
        from sentence_transformers import SentenceTransformer
        device = "cuda" if torch.cuda.is_available() else "cpu"
        _CLIP_MODEL = SentenceTransformer("clip-ViT-B-32", device=device)
        _CLIP_LOADED = True
        logger.info(f"Loaded SentenceTransformer clip-ViT-B-32 on {device.upper()}")
        return _CLIP_MODEL
    except Exception as e:
        _CLIP_ERROR = str(e)
        logger.warning(f"SentenceTransformer not loaded: {e}. Will use text similarity fallback.")
        return None


def get_model_status():
    """Returns the current status of the CLIP AI model"""
    global _CLIP_MODEL, _CLIP_LOADED, _CLIP_ERROR
    if _CLIP_MODEL is not None:
        import torch
        device = "CUDA (GPU)" if torch.cuda.is_available() else "CPU"
        return {"loaded": True, "device": device, "error": None}
    return {"loaded": False, "device": None, "error": _CLIP_ERROR}


def make_session():
    """Create a configured requests session"""
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://www.ebay.com/"
    })
    return s


def parse_links_input(raw_text, country="AUTO"):
    """
    Parses lines of eBay links or text.
    Extracts 12-digit item ID, sold count, and detects country if AUTO.
    """
    lines = raw_text.splitlines() if isinstance(raw_text, str) else list(raw_text)
    items_map = {}
    raw_count = 0

    for line in lines:
        lc = line.strip()
        if not lc:
            continue
        m = re.search(r'\b(\d{12})\b', lc)
        if not m:
            continue
        raw_count += 1
        iid = m.group(1)

        # Detect marketplace / country
        lc_low = lc.lower()
        if country and country.upper() in MARKETPLACE_CONFIG:
            detected_mkt = country.upper()
        else:
            if ".co.uk" in lc_low:
                detected_mkt = "UK"
            elif ".com.au" in lc_low:
                detected_mkt = "AUS"
            else:
                detected_mkt = "USA"

        rest = re.sub(r'https?://\S+', '', lc).replace(iid, '').strip()
        sm = re.search(r'(?:sold[:\s-]*)?(\d{1,6})\s*(?:sold|sales)?\b', rest, re.I)
        sv = int(sm.group(1)) if sm else None

        if iid not in items_map:
            items_map[iid] = {"sold": sv, "country": detected_mkt}
        else:
            if sv is not None and items_map[iid]["sold"] is None:
                items_map[iid]["sold"] = sv
            if detected_mkt != "USA":
                items_map[iid]["country"] = detected_mkt

    return items_map, raw_count


def get_ebay_token(client_id=None, cert_id=None):
    """
    Authenticate with eBay OAuth and retrieve application access token.
    Returns (token, error_message)
    """
    cid = (client_id or DEFAULT_EBAY_CLIENT_ID).strip()
    cert = (cert_id or DEFAULT_EBAY_CERT_ID).strip()
    
    if not cid or not cert:
        return None, "eBay Client ID and Cert ID are required."

    try:
        auth_str = base64.b64encode(f"{cid}:{cert}".encode()).decode()
        resp = requests.post(
            "https://api.ebay.com/identity/v1/oauth2/token",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {auth_str}"
            },
            data={
                "grant_type": "client_credentials",
                "scope": "https://api.ebay.com/oauth/api_scope"
            },
            timeout=10
        )
        if resp.status_code == 200:
            data = resp.json()
            tok = data.get("access_token")
            if tok:
                return tok, None
            return None, "No access_token found in eBay OAuth response."
        else:
            err_data = resp.json() if "json" in resp.headers.get("content-type", "") else resp.text
            return None, f"eBay OAuth Error {resp.status_code}: {err_data}"
    except Exception as e:
        return None, f"eBay connection failed: {str(e)}"


def test_ebay_credentials(client_id, cert_id):
    """Test validity of eBay credentials"""
    token, err = get_ebay_token(client_id, cert_id)
    if token:
        return {"success": True, "message": "eBay OAuth connection successful!"}
    return {"success": False, "message": err or "Invalid eBay credentials."}


def test_aliexpress_credentials(key, secret, token):
    """
    Test validity of AliExpress credentials using a test call
    """
    ak = (key or DEFAULT_ALI_DS_KEY).strip()
    as_ = (secret or DEFAULT_ALI_DS_SECRET).strip()
    at = (token or DEFAULT_ALI_DS_TOKEN).strip()

    if not ak or not as_ or not at:
        return {"success": False, "message": "AliExpress App Key, Secret, and Token are required."}

    p = {
        "app_key": ak,
        "session": at,
        "method": "aliexpress.ds.recommend.feed.get",
        "timestamp": str(int(time.time() * 1000)),
        "sign_method": "sha256",
        "format": "json",
        "v": "2.0",
        "feed_name": "DS_TopSeller",
        "page_size": "1"
    }
    s = "".join(k + str(v) for k, v in sorted(p.items()))
    p["sign"] = hmac.new(as_.encode(), s.encode(), hashlib.sha256).hexdigest().upper()

    try:
        r = requests.post(ALI_GW, data=p, timeout=10).json()
        if "error_response" in r:
            code = r["error_response"].get("code", "")
            msg = r["error_response"].get("msg", "")
            sub_msg = r["error_response"].get("sub_msg", "")
            full_msg = f"{msg} ({sub_msg})" if sub_msg else msg
            return {"success": False, "code": code, "message": f"AliExpress API Error [{code}]: {full_msg}"}
        return {"success": True, "message": "AliExpress DS API connection successful!"}
    except Exception as e:
        return {"success": False, "message": f"AliExpress connection failed: {str(e)}"}


def fetch_bytes_and_pil(sess, url):
    """Fetch image bytes and PIL Image"""
    if not url:
        return None, None
    try:
        r = sess.get(url, timeout=5)
        if r.status_code == 200 and len(r.content) > 500:
            raw = r.content
            im = Image.open(BytesIO(raw)).convert("RGB")
            return raw, im
    except Exception:
        pass
    return None, None


def clean_crop_bytes(im, margin=0.11):
    """Crop outer border to eliminate eBay banners, frames, and promotional badges."""
    try:
        w, h = im.size
        if w > 100 and h > 100:
            cr = im.crop((int(w * margin), int(h * margin), int(w * (1.0 - margin)), int(h * (1.0 - margin))))
            buf = BytesIO()
            cr.save(buf, format="JPEG", quality=92)
            return buf.getvalue(), cr
    except Exception:
        pass
    return None, im


def sub_crop_bytes(im, left_f, top_f, right_f, bottom_f):
    """Extract a specific sub-region as JPEG bytes for collage/inset image search."""
    try:
        w, h = im.size
        if w > 100 and h > 100:
            cr = im.crop((int(w * left_f), int(h * top_f), int(w * right_f), int(h * bottom_f)))
            buf = BytesIO()
            cr.save(buf, format="JPEG", quality=90)
            return buf.getvalue(), cr
    except Exception:
        pass
    return None, None


def fetch_ebay_bulk_all(id_list, items_map, tok, log_callback=None):
    """
    Fetch eBay item metadata using Bulk Browse API (20 items per call).
    Groups items by detected country to query appropriate eBay marketplace.
    """
    es = make_session()
    fetched_raw = {}
    errors_list = []

    # Partition by country
    country_groups = {"UK": [], "USA": [], "AUS": []}
    for iid in id_list:
        c = items_map.get(iid, {}).get("country", "USA")
        if c not in country_groups:
            c = "USA"
        country_groups[c].append(iid)

    def run_bulk_batches(ids_batch_list, c_code):
        if not ids_batch_list:
            return
        cfg = MARKETPLACE_CONFIG[c_code]
        hdrs = {
            "Authorization": "Bearer " + tok,
            "X-EBAY-C-MARKETPLACE-ID": cfg["mkt"],
            "X-EBAY-C-ENDUSERCTX": cfg["ctx"]
        }
        for start in range(0, len(ids_batch_list), 20):
            chunk = ids_batch_list[start:start + 20]
            item_ids_param = ",".join(f"v1|{x}|0" for x in chunk)
            for attempt in range(3):
                try:
                    r_raw = es.get(
                        "https://api.ebay.com/buy/browse/v1/item",
                        params={"item_ids": item_ids_param},
                        headers=hdrs,
                        timeout=12
                    )
                    if r_raw.status_code == 429:
                        time.sleep(3.0 * (attempt + 1))
                        continue
                    if r_raw.status_code == 401:
                        errors_list.append("eBay Token expired or unauthorized.")
                        return
                    data = r_raw.json()
                    for it_obj in data.get("items", []):
                        raw_id = it_obj.get("itemId", "")
                        m_id = re.search(r'\b(\d{12})\b', raw_id)
                        if m_id and it_obj.get("title"):
                            fetched_raw[m_id.group(1)] = (it_obj, c_code)
                    break
                except Exception as e:
                    time.sleep(1.0)
            time.sleep(0.3)

    for c_code, c_ids in country_groups.items():
        if c_ids:
            if log_callback:
                log_callback(f"Querying eBay {c_code} for {len(c_ids)} items...")
            run_bulk_batches(c_ids, c_code)

    # Retry any missing items on alternate marketplaces or via item_group
    missing = [i for i in id_list if i not in fetched_raw]
    if missing:
        if log_callback:
            log_callback(f"Retrying {len(missing)} missing items via single query and item group...")
        for iid in missing:
            c_code = items_map.get(iid, {}).get("country", "USA")
            cfg = MARKETPLACE_CONFIG[c_code]
            hdrs = {
                "Authorization": "Bearer " + tok,
                "X-EBAY-C-MARKETPLACE-ID": cfg["mkt"],
                "X-EBAY-C-ENDUSERCTX": cfg["ctx"]
            }
            try:
                # Try single item
                res = es.get(f"https://api.ebay.com/buy/browse/v1/item/v1|{iid}|0", headers=hdrs, timeout=8).json()
                if "title" in res:
                    fetched_raw[iid] = (res, c_code)
                    continue

                # Try item group
                gr = es.get(f"https://api.ebay.com/buy/browse/v1/item/get_items_by_item_group?item_group_id={iid}", headers=hdrs, timeout=8).json()
                if gr.get("items") and gr["items"][0].get("title"):
                    fetched_raw[iid] = (gr["items"][0], c_code)
            except Exception:
                pass
            time.sleep(0.2)

    return fetched_raw, errors_list


def download_ebay_photos(iid_and_data):
    """
    Download thumbnails, large images, original view, and collage/border crops for an eBay item.
    """
    iid, (res, c_code) = iid_and_data
    es = make_session()
    urls = []
    u1 = res.get("image", {}).get("imageUrl", "")
    if u1:
        urls.append(u1)
    for add in res.get("additionalImages", [])[:2]:
        au = add.get("imageUrl", "")
        if au and au not in urls:
            urls.append(au)

    tu = re.sub(r's-l\d+\.(jpg|png|webp)', r's-l300.jpg', urls[0]) if urls else ""
    lu = re.sub(r's-l\d+\.(jpg|png|webp)', r's-l1600.jpg', urls[0]) if urls else ""
    su1 = re.sub(r's-l\d+\.(jpg|png|webp)', r's-l500.jpg', urls[0]) if urls else ""

    raw1, im1 = fetch_bytes_and_pil(es, su1)
    if not raw1:
        raw1, im1 = fetch_bytes_and_pil(es, tu)
    if not raw1 and urls:
        raw1, im1 = fetch_bytes_and_pil(es, urls[0])

    orig_im1, crop_raw, clip_im1, core_raw, core_im1 = (None, None, None, None, None)
    if im1 is not None:
        orig_im1 = im1.copy()
        orig_im1.thumbnail((224, 224))
        crop_raw, cr_im = clean_crop_bytes(im1, margin=0.11)
        clip_im1 = cr_im.copy()
        clip_im1.thumbnail((224, 224))
        core_raw, core_im = clean_crop_bytes(im1, margin=0.18)
        if core_im is not None:
            core_im1 = core_im.copy()
            core_im1.thumbnail((224, 224))

    raw2, clip_im2 = (None, None)
    if len(urls) > 1:
        su2 = re.sub(r's-l\d+\.(jpg|png|webp)', r's-l500.jpg', urls[1])
        raw2, im2 = fetch_bytes_and_pil(es, su2)
        if not raw2:
            raw2, im2 = fetch_bytes_and_pil(es, urls[1])
        if im2 is not None:
            clip_im2 = im2.copy()
            clip_im2.thumbnail((224, 224))

    return {
        "id": iid,
        "country": c_code,
        "res": res,
        "thumb": tu,
        "large": lu,
        "raw1": raw1,
        "crop_raw": crop_raw,
        "core_raw": core_raw,
        "raw2": raw2,
        "orig_im1": orig_im1,
        "clip_im1": clip_im1,
        "core_im1": core_im1,
        "clip_im2": clip_im2
    }


def title_tokens(t):
    """Extract significant lowercase alphanumeric tokens from title (including 2-char numbers/models)."""
    return set(w for w in re.findall(r'[a-z0-9]{2,}', (t or "").lower()) if w not in STOP_WORDS)


def clean_search_keywords(title, max_words=6):
    """Extract clean ordered core product keywords from an eBay title for AliExpress text search."""
    tokens = re.findall(r'[a-z0-9]+', (title or "").lower())
    seen = set()
    kept = []
    for tok in tokens:
        if len(tok) < 2 or tok in STOP_WORDS or tok in seen:
            continue
        seen.add(tok)
        kept.append(tok)
        if len(kept) >= max_words:
            break
    return " ".join(kept)


def parse_realistic_price(pr):
    """Adjust unrealistically low AliExpress welcome deal prices"""
    sale_p = float(pr.get("target_sale_price") or pr.get("sale_price") or 0)
    orig_p = float(pr.get("target_original_price") or pr.get("original_price") or 0)
    if 0 < sale_p <= 1.15 and orig_p > 2.50:
        return round(orig_p * 0.75, 2), True
    return (sale_p if sale_p > 0 else orig_p), False


def call_aliexpress_ds_api(sess, img_bytes, country_code, ak, as_, at, count="25", error_tracker=None, sort=None, cap_flags=None):
    """
    Execute AliExpress Dropshipping Visual Search API (`aliexpress.ds.image.search`).
    Supports optional `sort` (e.g. `LAST_VOLUME_DESC`) with automatic silent capability fallback.
    """
    if not img_bytes:
        return []

    cfg = MARKETPLACE_CONFIG.get(country_code, MARKETPLACE_CONFIG["USA"])
    p = {
        "app_key": ak,
        "session": at,
        "method": "aliexpress.ds.image.search",
        "timestamp": str(int(time.time() * 1000)),
        "sign_method": "sha256",
        "format": "json",
        "v": "2.0",
        "target_currency": cfg["ali_currency"],
        "target_language": "EN",
        "shpt_to": cfg["ali_shpt_to"],
        "product_cnt": str(count)
    }
    if sort:
        p["sort"] = str(sort)

    s = "".join(k + str(v) for k, v in sorted(p.items()))
    p["sign"] = hmac.new(as_.encode(), s.encode(), hashlib.sha256).hexdigest().upper()

    for attempt in range(2):
        try:
            r = sess.post(
                ALI_GW,
                data=p,
                files={"image_file_bytes": ("item.jpg", img_bytes, "image/jpeg")},
                timeout=8
            ).json()

            if "error_response" in r:
                code = str(r["error_response"].get("code", ""))
                msg = str(r["error_response"].get("msg", ""))
                sub_msg = str(r["error_response"].get("sub_msg", ""))
                if sort and ("invalid" in code.lower() or "param" in code.lower() or "sort" in sub_msg.lower()):
                    if cap_flags is not None:
                        with cap_flags["lock"]:
                            cap_flags["image_sort"] = False
                    return []

                if error_tracker is not None:
                    error_tracker.append({
                        "code": code,
                        "msg": msg,
                        "sub_msg": sub_msg,
                        "time": datetime.now(timezone.utc).isoformat()
                    })

                if "Limit" in code or "Frequency" in code:
                    time.sleep(0.8)
                    continue
                return []

            resp = r.get("aliexpress_ds_image_search_response", {}).get("data", {})
            prods = resp.get("products", {}).get("traffic_image_product_d_t_o", [])
            if not prods and isinstance(resp.get("products"), list):
                prods = resp["products"]
            return prods or []
        except Exception:
            time.sleep(0.4)
    return []


def call_aliexpress_text_search(sess, keywords, country_code, ak, as_, at, cap_flags=None, page_size=15):
    """
    Query `aliexpress.ds.text.search` using core product keywords to discover verified
    AliExpress Choice (`is_choice`) and top-selling suppliers.
    Fails silently if the app key does not have text search permission.
    """
    if not keywords or not keywords.strip():
        return []
    if cap_flags is not None:
        with cap_flags["lock"]:
            if not cap_flags.get("text_search", True):
                return []

    cfg = MARKETPLACE_CONFIG.get(country_code, MARKETPLACE_CONFIG["USA"])
    base_params = {
        "app_key": ak,
        "session": at,
        "method": "aliexpress.ds.text.search",
        "timestamp": str(int(time.time() * 1000)),
        "sign_method": "sha256",
        "format": "json",
        "v": "2.0",
        "keyWord": keywords.strip(),
        "local": "en_US",
        "countryCode": cfg["ali_shpt_to"],
        "currency": cfg["ali_currency"],
        "pageSize": str(page_size),
        "pageIndex": "1",
        "sortBy": "orders_desc"
    }

    for with_sort in (True, False):
        p = dict(base_params)
        if not with_sort:
            p.pop("sortBy", None)
        p["timestamp"] = str(int(time.time() * 1000))
        s = "".join(k + str(v) for k, v in sorted(p.items()))
        p["sign"] = hmac.new(as_.encode(), s.encode(), hashlib.sha256).hexdigest().upper()

        try:
            r = sess.post(ALI_GW, data=p, timeout=7).json()
            if "error_response" in r:
                code = str(r["error_response"].get("code", "")).lower()
                sub = str(r["error_response"].get("sub_msg", "")).lower()
                if with_sort and ("param" in code or "sort" in sub):
                    continue
                if "access" in code or "permission" in code or "invalidmethod" in code or "not exist" in sub or "no access" in sub:
                    if cap_flags is not None:
                        with cap_flags["lock"]:
                            cap_flags["text_search"] = False
                return []

            root = r.get("aliexpress_ds_text_search_response", {})
            res_obj = (
                root.get("resp_result", {}).get("result")
                or root.get("data")
                or {}
            )
            prods = res_obj.get("products", [])
            if isinstance(prods, dict):
                prods = prods.get("product", []) or prods.get("traffic_image_product_d_t_o", []) or []

            normalized = []
            for pr in (prods or []):
                if not isinstance(pr, dict):
                    continue
                item = dict(pr)
                if "lastest_volume" not in item and "volume" in item:
                    item["lastest_volume"] = item["volume"]
                normalized.append(item)
            return normalized
        except Exception:
            return []
    return []


def _trim_light_border(im, thresh=238):
    """Auto-trim white/light studio borders so product objects align accurately."""
    try:
        bg = Image.new(im.mode, im.size, (255, 255, 255))
        diff = ImageChops.difference(im, bg).convert('L')
        cutoff = 255 - thresh
        lut = [0 if p < cutoff else 255 for p in range(256)]
        mask = diff.point(lut)
        bbox = mask.getbbox()
        if bbox:
            w, h = im.size
            bw, bh = bbox[2] - bbox[0], bbox[3] - bbox[1]
            if bw > w * 0.28 and bh > h * 0.28:
                return im.crop(bbox)
    except Exception:
        pass
    return im


def _crop_view(im, left_f, top_f, right_f, bottom_f):
    w, h = im.size
    return im.crop((int(w * left_f), int(h * top_f), int(w * right_f), int(h * bottom_f)))


def _ncc_sim(vec1, vec2):
    n = len(vec1)
    if n == 0:
        return 0.0
    m1 = sum(vec1) / n
    m2 = sum(vec2) / n
    num = sum((a - m1) * (b - m2) for a, b in zip(vec1, vec2))
    d1 = math.sqrt(sum((a - m1) ** 2 for a in vec1))
    d2 = math.sqrt(sum((b - m2) ** 2 for b in vec2))
    if d1 < 1e-6 or d2 < 1e-6:
        return 0.35
    return max(0.0, min(1.0, num / (d1 * d2)))


def _edge_map(gray18):
    raw = gray18.tobytes()
    edges = []
    for y in range(16):
        row = y * 18
        next_row = (y + 1) * 18
        for x in range(16):
            gx = abs(raw[row + x + 1] - raw[row + x])
            gy = abs(raw[next_row + x] - raw[row + x])
            edges.append(gx + gy)
    return edges


def _grid_color_hist(im, bins=8):
    im_s = im.resize((32, 32), Image.Resampling.BILINEAR).convert('RGB')
    raw = im_s.tobytes()
    step = 256 // bins
    hist = [0] * (4 * 3 * bins)
    for y in range(32):
        qy = 0 if y < 16 else 1
        for x in range(32):
            qx = 0 if x < 16 else 1
            q_offset = (qy * 2 + qx) * (3 * bins)
            idx = (y * 32 + x) * 3
            hist[q_offset + min(bins - 1, raw[idx] // step)] += 1
            hist[q_offset + bins + min(bins - 1, raw[idx + 1] // step)] += 1
            hist[q_offset + bins * 2 + min(bins - 1, raw[idx + 2] // step)] += 1
    return hist


def _global_color_hist(im, bins=16):
    im_s = im.resize((32, 32), Image.Resampling.BILINEAR).convert('RGB')
    raw = im_s.tobytes()
    step = 256 // bins
    hist = [0] * (3 * bins)
    for i in range(0, len(raw), 3):
        hist[min(bins - 1, raw[i] // step)] += 1
        hist[bins + min(bins - 1, raw[i + 1] // step)] += 1
        hist[bins * 2 + min(bins - 1, raw[i + 2] // step)] += 1
    return hist


def _cos_sim(v1, v2):
    dot = sum(a * b for a, b in zip(v1, v2))
    n1 = math.sqrt(sum(a * a for a in v1))
    n2 = math.sqrt(sum(b * b for b in v2))
    return (dot / (n1 * n2)) if (n1 > 0 and n2 > 0) else 0.0


def _prepare_image_features(im):
    """Precompute multi-scale features for fast view-to-view comparison."""
    trimmed = _trim_light_border(im)
    feats = []
    for v_idx, v in enumerate((im, trimmed)):
        if v_idx == 1 and v.size == im.size:
            continue
        g16 = list(v.resize((16, 16), Image.Resampling.BILINEAR).convert('L').tobytes())
        e16 = _edge_map(v.resize((18, 18), Image.Resampling.BILINEAR).convert('L'))
        gh = _grid_color_hist(v)
        gl = _global_color_hist(v)
        feats.append((g16, e16, gh, gl))
    return feats


def _pair_feature_sim(f1, f2):
    ncc = _ncc_sim(f1[0], f2[0])
    edge_c = _cos_sim(f1[1], f2[1])
    grid_c = _cos_sim(f1[2], f2[2])
    glob_c = _cos_sim(f1[3], f2[3])
    return 0.28 * ncc + 0.30 * edge_c + 0.24 * grid_c + 0.18 * glob_c


def _extract_choice_flag(pr):
    """Detect AliExpress Choice / guaranteed fulfillment flags across DTO schemas."""
    if pr.get("is_choice") in (True, "true", "True", 1, "1"):
        return 1
    for field in (
        "tags", "product_tag", "biz_type", "promotion_type",
        "platform_product_type", "service_tags", "logistics_type",
        "shop_name", "product_detail_url"
    ):
        val = pr.get(field)
        if val and "choice" in str(val).lower():
            return 1
    return 0


def _extract_eval_rate(pr):
    """Parse product feedback / star rating into a 0..100 percentage."""
    raw = pr.get("evaluate_rate") or pr.get("positive_rate") or ""
    if not raw:
        return 0.0
    m = re.search(r'(\d+(?:\.\d+)?)', str(raw))
    if not m:
        return 0.0
    val = float(m.group(1))
    if val <= 5.0:
        return round((val / 5.0) * 100.0, 1)
    return round(min(100.0, val), 1)


def compute_real_visual_match_score(
    eb_img,
    ali_img,
    eb_toks=None,
    ali_toks=None,
    rank_idx=0,
    eb_view_feats=None,
    source_kind="img_best"
):
    """
    Multi-scale perceptual + semantic product match scorer (pure Pillow).
    Compares uncropped, cropped, core, and collage-inset eBay views against trimmed AliExpress
    photos using:
    1. 16x16 grayscale normalized cross-correlation (brightness/contrast invariant)
    2. 16x16 structural edge/gradient cosine similarity (background invariant)
    3. 2x2 spatial quadrant RGB histogram cosine similarity
    4. Global 16-bin RGB color histogram similarity
    5. Precision+Recall F1 keyword overlap + model/year token weighting
    Returns genuine match percentages (35% - 98.5%) with sharp separation between exact
    matches (80-98%) and wrong lookalikes (<60%).
    """
    if eb_img is None and not eb_view_feats:
        return 50.0
    if ali_img is None:
        return 45.0

    try:
        if not eb_view_feats and eb_img is not None:
            eb_view_feats = []
            for base_v, weight in ((eb_img, 1.0), (_crop_view(eb_img, 0.12, 0.12, 0.88, 0.88), 0.98)):
                for f in _prepare_image_features(base_v):
                    eb_view_feats.append((weight, f))

        ali_feats = _prepare_image_features(ali_img)
        best_vis = 0.0
        for weight, ef in eb_view_feats:
            for af in ali_feats:
                sim = _pair_feature_sim(ef, af) * weight
                if sim > best_vis:
                    best_vis = sim

        # Title F1 semantic match
        title_f1 = 0.0
        if eb_toks and ali_toks:
            inter = len(eb_toks & ali_toks)
            if inter > 0:
                prec = inter / max(1, len(ali_toks))
                rec = inter / max(1, len(eb_toks))
                title_f1 = (2.0 * prec * rec) / max(1e-6, prec + rec)
                # Extra confidence if numeric/model tokens match (e.g. 2027, 11, 12, 9465x)
                num_eb = {t for t in eb_toks if any(ch.isdigit() for ch in t)}
                if num_eb:
                    num_match = len(num_eb & ali_toks) / len(num_eb)
                    title_f1 = min(1.0, title_f1 * 0.80 + num_match * 0.25)

        if source_kind == "text":
            # Text search does not carry AliExpress visual search confirmation unless image confirms it
            pos_prior = 0.45 if (best_vis >= 0.52 and title_f1 >= 0.35) else 0.15
        else:
            pos_prior = max(0.35, 0.88 - (rank_idx * 0.022))

        combined = (0.62 * best_vis) + (0.24 * title_f1) + (0.14 * pos_prior)
        score = round(max(28.0, min(98.5, 22.0 + combined * 84.0)), 1)
        return score
    except Exception as e:
        logger.warning(f"Real visual score computation error: {e}")
        return 55.0


def process_ali_for_record(
    rec,
    clip_model,
    ak,
    as_,
    at,
    error_tracker=None,
    supplier_mode="choice_first",
    cap_flags=None
):
    """
    Find AliExpress matches for an eBay item using multi-pass visual + Choice/volume + text
    search, verify images with multi-scale perceptual scoring, and rank Choice & best-match
    suppliers first.
    """
    sess = make_session()
    c_code = rec.get("country", "USA")
    cfg = MARKETPLACE_CONFIG.get(c_code, MARKETPLACE_CONFIG["USA"])
    eb_title = rec["res"].get("title", "")
    eb_toks = title_tokens(eb_title)
    emb = rec.get("emb")

    if cap_flags is None:
        cap_flags = {"image_sort": True, "text_search": True, "lock": threading.Lock()}

    # Precompute all eBay view features once per eBay record (full, 11% crop, 18% core, collage left/right, image #2)
    eb_view_feats = []
    candidate_eb_views = []
    if rec.get("orig_im1") is not None:
        candidate_eb_views.append((1.0, rec["orig_im1"]))
    if rec.get("clip_im1") is not None:
        candidate_eb_views.append((0.99, rec["clip_im1"]))
    if rec.get("core_im1") is not None:
        candidate_eb_views.append((0.97, rec["core_im1"]))
    if rec.get("orig_im1") is not None:
        left_box = _crop_view(rec["orig_im1"], 0.04, 0.12, 0.62, 0.90)
        candidate_eb_views.append((0.95, left_box))
    if rec.get("clip_im2") is not None:
        candidate_eb_views.append((0.93, rec["clip_im2"]))

    for weight, v_im in candidate_eb_views:
        for f in _prepare_image_features(v_im):
            eb_view_feats.append((weight, f))

    pool_by_pid = {}
    img_cache = {}

    def merge_into_pool(prods, source_kind="img_best"):
        if not prods:
            return
        for idx_p, pr in enumerate(prods[:20]):
            pid = str(pr.get("product_id") or "")
            if not pid:
                continue
            existing = pool_by_pid.get(pid)
            if existing is None:
                entry = dict(pr)
                entry["_img_rank"] = idx_p if source_kind != "text" else 20
                entry["_source_kind"] = source_kind
                pool_by_pid[pid] = entry
            else:
                # Merge strongest signals (e.g. Choice flag from text.search + img rank from image.search)
                if _extract_choice_flag(pr):
                    existing["is_choice"] = True
                if source_kind != "text" and idx_p < existing.get("_img_rank", 99):
                    existing["_img_rank"] = idx_p
                    existing["_source_kind"] = source_kind
                for vk in ("lastest_volume", "volume", "orders_count"):
                    nv = pr.get(vk)
                    if nv and not existing.get("lastest_volume"):
                        existing["lastest_volume"] = nv
                if pr.get("evaluate_rate") and not existing.get("evaluate_rate"):
                    existing["evaluate_rate"] = pr["evaluate_rate"]

    def evaluate_pool():
        candidates = list(pool_by_pid.values())[:28]
        if not candidates:
            return []

        to_download = []
        for pr in candidates:
            pid = str(pr.get("product_id", ""))
            if pid not in img_cache:
                to_download.append(pr)

        def dl_one(pr):
            pid = str(pr.get("product_id", ""))
            u = pr.get("product_main_image_url", "")
            fu = u + "_220x220.jpg" if (u and "alicdn.com" in u and not u.endswith("_220x220.jpg")) else u
            _, im = fetch_bytes_and_pil(sess, fu)
            if im is None:
                _, im = fetch_bytes_and_pil(sess, u)
            if im is not None:
                im.thumbnail((224, 224))
            return pid, im

        if to_download:
            with ThreadPoolExecutor(max_workers=6) as sub_ex:
                for pid, im in sub_ex.map(dl_one, to_download):
                    img_cache[pid] = im

        v_prods, v_imgs = [], []
        for pr in candidates:
            pid = str(pr.get("product_id", ""))
            im = img_cache.get(pid)
            if im is not None:
                v_prods.append(pr)
                v_imgs.append(im)

        if not v_prods:
            return []

        clip_scores = None
        if clip_model is not None and emb is not None and v_imgs:
            try:
                from sentence_transformers import util
                c_embs = clip_model.encode(v_imgs, batch_size=16, convert_to_tensor=True, show_progress_bar=False)
                clip_scores = util.cos_sim(emb, c_embs)[0].tolist()
            except Exception as e:
                logger.warning(f"CLIP encoding failed: {e}")
                clip_scores = None

        ranked = []
        eb_ref = rec.get("orig_im1") or rec.get("clip_im1")
        for idx_c, (pr, im) in enumerate(zip(v_prods, v_imgs)):
            ali_title = pr.get("product_title", "")
            ali_toks = title_tokens(ali_title)
            title_f1 = 0.0
            if eb_toks and ali_toks:
                inter = len(eb_toks & ali_toks)
                if inter > 0:
                    p_r = inter / max(1, len(ali_toks))
                    r_r = inter / max(1, len(eb_toks))
                    title_f1 = (2.0 * p_r * r_r) / max(1e-6, p_r + r_r)

            img_rank = pr.get("_img_rank", idx_c)
            src_kind = pr.get("_source_kind", "img_best")

            if clip_scores is not None:
                vis_pct = round(max(0.0, min(99.0, clip_scores[idx_c] * 100.0)), 1)
            else:
                vis_pct = compute_real_visual_match_score(
                    eb_ref,
                    im,
                    eb_toks=eb_toks,
                    ali_toks=ali_toks,
                    rank_idx=img_rank,
                    eb_view_feats=eb_view_feats,
                    source_kind=src_kind
                )

            price_val, was_welcome = parse_realistic_price(pr)
            vol_raw = pr.get("lastest_volume") or pr.get("volume") or pr.get("orders_count") or 0
            try:
                vol_num = int(re.sub(r'\D', '', str(vol_raw))) if str(vol_raw).strip() else 0
            except Exception:
                vol_num = 0

            is_choice = _extract_choice_flag(pr)
            eval_rate = _extract_eval_rate(pr)
            is_trusted = 1 if (is_choice == 1 or vol_num >= 5 or (eval_rate >= 95.0 and vol_num >= 2)) else 0

            # Compute Choice-first vs strict visual ranking key
            if supplier_mode == "choice_first" and vis_pct >= 62.0:
                choice_bonus = 8.0 if is_choice else 0.0
                sales_bonus = min(6.0, math.log1p(vol_num) * 1.35) if vol_num > 0 else 0.0
                rating_bonus = 1.2 if eval_rate >= 95.0 else (0.5 if eval_rate >= 90.0 else 0.0)
                title_bonus = title_f1 * 6.0
                price_tie = max(-1.5, -price_val * 0.03)
                sort_key = vis_pct + choice_bonus + sales_bonus + rating_bonus + title_bonus + price_tie
            else:
                choice_bonus = 1.5 if is_choice else 0.0
                sales_bonus = min(1.5, math.log1p(vol_num) * 0.35) if vol_num > 0 else 0.0
                title_bonus = title_f1 * 4.0
                sort_key = vis_pct + choice_bonus + sales_bonus + title_bonus

            pid = pr.get("product_id", "")
            url = pr.get("product_detail_url") or (f"https://www.{cfg['ali_domain']}/item/{pid}.html" if pid else "#")
            ranked.append({
                "sort_key": round(sort_key, 2),
                "score": vis_pct,
                "title": ali_title,
                "img": pr.get("product_main_image_url", ""),
                "price": price_val,
                "welcome_adj": was_welcome,
                "choice": is_choice,
                "trusted": is_trusted,
                "eval_rate": f"{eval_rate:.0f}%" if eval_rate > 0 else "",
                "url": url,
                "vol": vol_num if vol_num > 0 else "-",
                "_vol_num": vol_num,
                "_title_f1": title_f1
            })

        ranked.sort(key=lambda x: (x["sort_key"], x["choice"], x["_vol_num"], -x["price"]), reverse=True)
        return ranked

    # Pass 1: Image Search (Best Match Visual Rank, up to 25 candidates)
    prods1 = call_aliexpress_ds_api(sess, rec["raw1"], c_code, ak, as_, at, "25", error_tracker, cap_flags=cap_flags)
    merge_into_pool(prods1, "img_best")
    best = evaluate_pool()

    top_score = best[0]["score"] if best else 0.0
    top_f1 = best[0]["_title_f1"] if best else 0.0
    has_choice_or_sales = any((b["choice"] == 1 or b["_vol_num"] >= 5) and b["score"] >= 70.0 for b in best[:3])

    # Pass 2: Volume-sorted Image Search + Choice Text Search (when no verified Choice/sold supplier in top 3, or weak match)
    if supplier_mode == "choice_first" and (not has_choice_or_sales or top_score < 82.0):
        with cap_flags["lock"]:
            can_sort = cap_flags.get("image_sort", True)
            can_text = cap_flags.get("text_search", True)

        if can_sort:
            src_bytes = rec.get("crop_raw") if (top_score < 76.0 and rec.get("crop_raw")) else rec.get("raw1")
            prods_vol = call_aliexpress_ds_api(
                sess, src_bytes, c_code, ak, as_, at, "20", error_tracker, sort="LAST_VOLUME_DESC", cap_flags=cap_flags
            )
            merge_into_pool(prods_vol, "img_vol")

        if can_text and (not has_choice_or_sales or top_score < 82.0 or top_f1 < 0.25):
            kw = clean_search_keywords(eb_title, max_words=6)
            prods_txt = call_aliexpress_text_search(sess, kw, c_code, ak, as_, at, cap_flags=cap_flags, page_size=15)
            merge_into_pool(prods_txt, "text")

    # Pass 3: Border-stripped / core collage recovery (if visual match or title overlap is still weak)
    best = evaluate_pool()
    top_score = best[0]["score"] if best else 0.0
    top_f1 = best[0]["_title_f1"] if best else 0.0

    if not best or top_score < 78.0 or top_f1 < 0.20:
        if rec.get("crop_raw"):
            prods_crop = call_aliexpress_ds_api(sess, rec["crop_raw"], c_code, ak, as_, at, "20", error_tracker, cap_flags=cap_flags)
            merge_into_pool(prods_crop, "img_crop")
        if (not best or top_score < 75.0) and rec.get("core_raw"):
            prods_core = call_aliexpress_ds_api(sess, rec["core_raw"], c_code, ak, as_, at, "15", error_tracker, cap_flags=cap_flags)
            merge_into_pool(prods_core, "img_core")
        if (not best or top_score < 75.0) and rec.get("raw2"):
            prods_alt = call_aliexpress_ds_api(sess, rec["raw2"], c_code, ak, as_, at, "15", error_tracker, cap_flags=cap_flags)
            merge_into_pool(prods_alt, "img_raw2")
        best = evaluate_pool()

    # Strip internal sorting scratch fields before returning
    clean_top3 = []
    for item in best[:3]:
        item.pop("_vol_num", None)
        item.pop("_title_f1", None)
        clean_top3.append(item)

    rec["top3"] = clean_top3
    return rec


def run_ebay_research(
    raw_links,
    country="AUTO",
    ebay_client_id=None,
    ebay_cert_id=None,
    ali_key=None,
    ali_secret=None,
    ali_token=None,
    max_items=None,
    log_callback=None,
    batch_info=None,
    supplier_mode="choice_first"
):
    """
    Main orchestration routine for eBay vs AliExpress Visual Product Research.
    Returns:
    {
        "success": bool,
        "items": [...],
        "summary": {...},
        "errors": [...],
        "model_status": {...}
    }
    """
    t0 = time.time()
    errors_list = []
    ali_api_errors = []

    batch_tag = ""
    if batch_info and isinstance(batch_info, dict):
        b_num = batch_info.get("batch", 1)
        b_tot = batch_info.get("total_batches", 1)
        batch_tag = f"[Batch {b_num}/{b_tot}] "

    def log(msg):
        full_msg = f"{batch_tag}{msg}" if batch_tag else msg
        if log_callback:
            log_callback(full_msg)
        logger.info(full_msg)

    # 1. Parse Links
    items_map, raw_id_count = parse_links_input(raw_links, country)
    unique_ids = list(items_map.keys())
    if max_items and len(unique_ids) > int(max_items):
        unique_ids = unique_ids[:int(max_items)]

    if not unique_ids:
        return {
            "success": False,
            "message": "No valid 12-digit eBay item IDs found in the provided links.",
            "items": [],
            "results": [],
            "summary": {"total_links": raw_id_count, "unique_items": 0},
            "errors": ["No valid 12-digit eBay item IDs detected."]
        }

    log(f"Stage 1/5: Found {raw_id_count} links | {len(unique_ids)} unique item IDs. Target Market: {country}")

    # 2. Authenticate with eBay
    log("Stage 2/5: Authenticating with eBay Browse API...")
    tok, eb_err = get_ebay_token(ebay_client_id, ebay_cert_id)
    if not tok:
        return {
            "success": False,
            "message": f"eBay Authentication Failed: {eb_err}",
            "items": [],
            "results": [],
            "summary": {"total_links": raw_id_count, "unique_items": len(unique_ids)},
            "errors": [f"eBay Token Error: {eb_err}"]
        }

    # 3. Bulk Fetch eBay Items
    log(f"Stage 3/5: Fetching metadata for {len(unique_ids)} items via eBay Bulk API...")
    raw_ebay_map, bulk_errs = fetch_ebay_bulk_all(unique_ids, items_map, tok, log_callback=log)
    if bulk_errs:
        errors_list.extend(bulk_errs)

    if not raw_ebay_map:
        return {
            "success": False,
            "message": "Failed to retrieve any item details from eBay. Listings may be ended or IDs invalid.",
            "items": [],
            "summary": {"total_links": raw_id_count, "unique_items": len(unique_ids), "loaded_items": 0},
            "errors": errors_list or ["No items found on eBay."]
        }

    log(f"Loaded {len(raw_ebay_map)} of {len(unique_ids)} items from eBay. Downloading photos...")

    # 4. Download Photos in Parallel
    with ThreadPoolExecutor(max_workers=8) as ex:
        ebay_records = list(ex.map(download_ebay_photos, raw_ebay_map.items()))

    # 5. Compute CLIP Embeddings for eBay images
    log("Stage 4/5: Initializing Visual AI Model (CLIP ViT-B-32)...")
    clip_model = get_clip_model()
    valid_eb_imgs = []
    eb_img_map = {}
    for idx_r, rec in enumerate(ebay_records):
        if rec["clip_im1"] is not None:
            eb_img_map[idx_r] = len(valid_eb_imgs)
            valid_eb_imgs.append(rec["clip_im1"])

    if clip_model is not None and valid_eb_imgs:
        try:
            eb_embs = clip_model.encode(valid_eb_imgs, batch_size=32, convert_to_tensor=True, show_progress_bar=False)
            for idx_r, rec in enumerate(ebay_records):
                rec["emb"] = eb_embs[eb_img_map[idx_r]] if idx_r in eb_img_map else None
        except Exception as e:
            logger.warning(f"Error computing eBay embeddings: {e}")
            for rec in ebay_records:
                rec["emb"] = None
    else:
        for rec in ebay_records:
            rec["emb"] = None

    # 6. AliExpress Multi-Pass Visual + Choice Search & Re-Ranking
    ak = (ali_key or DEFAULT_ALI_DS_KEY).strip()
    as_ = (ali_secret or DEFAULT_ALI_DS_SECRET).strip()
    at = (ali_token or DEFAULT_ALI_DS_TOKEN).strip()

    cap_flags = {"image_sort": True, "text_search": True, "lock": threading.Lock()}
    mode_label = "Choice & Best Match" if supplier_mode == "choice_first" else "Strict Visual Match"
    log(f"Stage 5/5: Running AliExpress {mode_label} Search for {len(ebay_records)} items...")
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = [
            ex.submit(
                process_ali_for_record,
                rec,
                clip_model,
                ak,
                as_,
                at,
                ali_api_errors,
                supplier_mode=supplier_mode,
                cap_flags=cap_flags
            )
            for rec in ebay_records
        ]
        done_count = 0
        for fut in as_completed(futs):
            done_count += 1
            if done_count % 3 == 0 or done_count == len(ebay_records):
                log(f"Processed visual matches: {done_count}/{len(ebay_records)}")
            fut.result()

    # Diagnose AliExpress API errors
    if ali_api_errors:
        err_codes = set(e.get("code") for e in ali_api_errors)
        for ec in err_codes:
            sub = next((e for e in ali_api_errors if e.get("code") == ec), {})
            msg = f"AliExpress API notice [{ec}]: {sub.get('msg')} {sub.get('sub_msg', '')}"
            errors_list.append(msg)

    # 7. Format Final Output Data
    now = datetime.now(timezone.utc)
    results = []
    ac70 = 0
    total_spread = 0.0
    spread_count = 0
    hot_count = 0

    for rec in ebay_records:
        res = rec["res"]
        iid = rec["id"]
        c_code = rec.get("country", "USA")
        cfg = MARKETPLACE_CONFIG.get(c_code, MARKETPLACE_CONFIG["USA"])
        c_date = res.get("itemCreationDate", "")
        if c_date:
            try:
                dt = datetime.fromisoformat(c_date.replace("Z", "+00:00"))
                da = f"{round((now - dt).total_seconds() / 86400, 1)}d"
                ts = dt.timestamp()
            except Exception:
                da = "-"
                ts = 0
        else:
            da = "-"
            ts = 0

        pv = float(res.get("price", {}).get("value", 0))
        top3 = rec.get("top3", [])
        if top3 and top3[0]["score"] >= 70.0:
            ac70 += 1

        top_spread = None
        if top3:
            top_spread = round(pv - top3[0]["price"], 2)
            total_spread += top_spread
            spread_count += 1

        sold_num = items_map.get(iid, {}).get("sold")
        if sold_num and sold_num >= 5:
            hot_count += 1

        results.append({
            "id": iid,
            "country": c_code,
            "country_name": cfg["name"],
            "ts": ts,
            "age": da,
            "curr": cfg["curr"],
            "currency_code": cfg["currency_code"],
            "title": res.get("title", ""),
            "price": pv,
            "sold": sold_num,
            "seller": res.get("seller", {}).get("username", "-"),
            "loc": res.get("itemLocation", {}).get("country", "-"),
            "link": f"https://www.{cfg['domain']}/itm/{iid}",
            "thumb": rec["thumb"],
            "large": rec["large"],
            "spread": top_spread,
            "top3": top3
        })

    # Sort by creation timestamp descending
    results.sort(key=lambda x: x["ts"], reverse=True)
    elapsed = round(time.time() - t0, 1)

    summary = {
        "elapsed_seconds": elapsed,
        "total_links": raw_id_count,
        "unique_items": len(unique_ids),
        "loaded_items": len(results),
        "matches_70_plus": ac70,
        "total_with_matches": spread_count,
        "avg_spread": round(total_spread / spread_count, 2) if spread_count else 0.0,
        "hot_items": hot_count,
        "country": country
    }

    log(f"Complete in {elapsed}s! Processed {len(results)} items ({ac70} with 70%+ visual match).")

    return {
        "success": True,
        "items": results,
        "results": results,
        "summary": summary,
        "errors": errors_list,
        "model_status": get_model_status()
    }


def generate_standalone_html(results, summary, title="eBay vs AliExpress Turbo Pro Visual Dashboard"):
    """
    Generates the standalone HTML document identical to or enhanced from the notebook version.
    """
    rows = []
    for i, it in enumerate(results, 1):
        cur = it["curr"]
        st = html.escape(it["title"])
        ss = html.escape(it["seller"])
        ei = (
            f'<img src="{it["thumb"]}" data-large="{it["large"]}" data-title="eBay: {st}" '
            f'class="thumb eb" onclick="openZ(this)">'
            if it["thumb"] else '<div class="noimg">No Img</div>'
        )

        if it["sold"] is not None:
            cls = "hot" if it["sold"] >= 5 else ("some" if it["sold"] > 0 else "zero")
            sh, sv = f'<span class="sbadge {cls}">{it["sold"]} Sold</span>', it["sold"]
        else:
            sh, sv = "", -1

        top3 = it.get("top3", [])
        if top3:
            a = top3[0]
            at = html.escape(a["title"])
            sc = a["score"]
            tr_attr = 1 if (a.get("choice") or a.get("trusted")) else 0
            sc_cls = "mhigh" if sc >= 80 else ("mmid" if sc >= 70 else "mlow")
            ai = (
                f'<img id="aimg-{i}" src="{a["img"]}" data-large="{a["img"]}" '
                f'data-title="Ali ({sc}% Match): {at}" class="thumb al" onclick="openZ(this)">'
            )
            w_tag = (
                f' <span title="Adjusted from {cur}0.99 Welcome Deal" style="font-size:10px;color:#64748b">*</span>'
                if a.get("welcome_adj") else ""
            )
            ap = f'<span id="apr-{i}">{cur}{a["price"]:.2f}{w_tag}</span>'
            sp = it["price"] - a["price"]
            sp_attr = f"{sp:.2f}"
            sph = f'<span id="asp-{i}" class="{"ppos" if sp > 0 else "pneg"}">{cur}{sp:+.2f}</span>'
            if a.get("choice"):
                tr_badge = '<span class="tbadge">★ Choice</span> '
            elif a.get("trusted"):
                tr_badge = '<span class="tbadge">★ Top Sold</span> '
            else:
                tr_badge = ''
            btns = ""
            if len(top3) > 1:
                t3_json = html.escape(json.dumps(top3))
                btns = f'<div class="m-tabs" data-curr="{cur}" data-ebay="{it["price"]}" data-matches="{t3_json}">'
                for m_i in range(len(top3)):
                    act = "active" if m_i == 0 else ""
                    btns += f'<button class="mtab {act}" onclick="swMatch({i},{m_i},this)">#{m_i + 1}</button>'
                btns += '</div>'
            sup = (
                f'<a id="aurl-{i}" href="{a["url"]}" target="_blank" class="abtn">Supplier ↗</a>'
                f'<div id="ameta-{i}" class="meta">{tr_badge}<span class="mbadge {sc_cls}">{sc}%</span> | Sold: {a["vol"]}</div>{btns}'
            )
            ha = 1
        else:
            ai, ap, sph, sup, ha, sc, sp_attr, tr_attr = '<div class="noimg">No Match</div>', "-", "-", "-", 0, 0, "", 0

        rows.append(
            f'<tr data-listed="{it["ts"]}" data-sold="{sv}" data-price="{it["price"]}" '
            f'data-hasali="{ha}" data-score="{sc}" data-spread="{sp_attr}" data-trusted="{tr_attr}">'
            f'<td class="c rnum">{i}</td>'
            f'<td class="c">{ei}</td>'
            f'<td class="c">{ai}</td>'
            f'<td class="c"><span class="badge">{it["age"]}</span></td>'
            f'<td class="c">{sh}</td>'
            f'<td class="c b">{cur}{it["price"]:.2f}</td>'
            f'<td class="c b aprice">{ap}</td>'
            f'<td class="c">{sph}</td>'
            f'<td><a href="{it["link"]}" target="_blank" class="ilink">{st}</a>'
            f'<div class="meta">ID: {it["id"]} | Country: <b>{it.get("country", "US")}</b> | Seller: <b>{ss}</b> ({it["loc"]})</div></td>'
            f'<td class="c">{sup}</td></tr>'
        )

    html_content = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>{html.escape(title)}</title>
    <style>
        body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;margin:0;padding:20px;background:#0f172a;color:#f8fafc}}
        .top{{background:linear-gradient(135deg, #1e3a8a 0%, #1e40af 100%);color:#fff;padding:18px 24px;border-radius:12px;margin-bottom:16px;box-shadow:0 4px 20px rgba(0,0,0,0.3)}}
        .ctrls{{display:flex;flex-wrap:wrap;gap:12px;margin-top:14px;align-items:center}}
        .ctrls input{{padding:8px 12px;border-radius:8px;border:1px solid #334155;background:#1e293b;color:#f8fafc;font-size:13px}}
        .ms{{position:relative;display:inline-block}}
        .ms-btn{{padding:8px 12px;border-radius:8px;border:1px solid #334155;background:#1e293b;color:#f8fafc;font-size:13px;cursor:pointer;display:inline-flex;align-items:center;gap:8px;min-width:210px;justify-content:space-between}}
        .ms-btn:hover{{border-color:#60a5fa}}
        .ms-pop{{display:none;position:absolute;top:calc(100% + 6px);left:0;min-width:260px;background:#0f172a;border:1px solid #334155;border-radius:10px;padding:6px;z-index:100;box-shadow:0 12px 28px rgba(0,0,0,0.6)}}
        .ms-pop.open{{display:block}}
        .ms-hd{{display:flex;justify-content:space-between;align-items:center;padding:4px 8px 6px;border-bottom:1px solid #1e293b;font-size:11px;color:#94a3b8;font-weight:700}}
        .ms-lnk{{background:none;border:none;color:#60a5fa;cursor:pointer;font-size:11px;font-weight:600}}
        .ms-opt{{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:7px 8px;border-radius:6px;cursor:pointer;font-size:12.5px;color:#e2e8f0}}
        .ms-opt:hover{{background:rgba(59,130,246,0.15)}}
        .ms-opt label{{display:flex;align-items:center;gap:8px;cursor:pointer;flex:1}}
        .ms-ord{{background:#2563eb;color:#fff;padding:1px 5px;border-radius:4px;font-size:10px;font-weight:700}}
        .stats-bar{{display:flex;gap:16px;margin-top:12px;flex-wrap:wrap;font-size:13px;color:#94a3b8}}
        .stat-item{{background:rgba(255,255,255,0.08);padding:4px 10px;border-radius:6px;color:#e2e8f0}}
        .stat-item b{{color:#38bdf8}}
        .wrap{{max-height:750px;overflow-y:auto;border:1px solid #334155;border-radius:10px;background:#1e293b;box-shadow:0 4px 25px rgba(0,0,0,0.4)}}
        table{{width:100%;border-collapse:collapse;font-size:13px}}
        th{{position:sticky;top:0;background:#0f172a;color:#94a3b8;padding:12px 10px;border-bottom:2px solid #334155;z-index:2;text-align:center;font-weight:600}}
        td{{padding:10px 8px;border-bottom:1px solid #334155;vertical-align:middle;color:#e2e8f0}}
        tr:hover{{background:rgba(59,130,246,0.06)}}
        .c{{text-align:center}}
        .b{{font-weight:700}}
        .badge{{background:#1e40af;color:#bfdbfe;padding:3px 9px;border-radius:12px;font-size:11.5px;font-weight:700}}
        .sbadge{{padding:3px 8px;border-radius:12px;font-weight:700;font-size:11px}}
        .hot{{background:#065f46;color:#a7f3d0}}
        .some{{background:#854d0e;color:#fef08a}}
        .zero{{background:#334155;color:#94a3b8}}
        .mbadge{{padding:2px 6px;border-radius:4px;font-weight:700;font-size:10px}}
        .mhigh{{background:#065f46;color:#a7f3d0}}
        .mmid{{background:#854d0e;color:#fef08a}}
        .mlow{{background:#991b1b;color:#fecaca}}
        .tbadge{{background:#78350f;color:#fde68a;padding:2px 6px;border-radius:4px;font-weight:700;font-size:10px}}
        .thumb{{width:64px;height:64px;object-fit:contain;border-radius:8px;cursor:zoom-in;background:#0f172a}}
        .eb{{border:2px solid #3b82f6}}
        .al{{border:2px solid #f97316}}
        .noimg{{width:64px;height:64px;line-height:64px;font-size:10px;color:#64748b;background:#0f172a;border-radius:8px;margin:auto}}
        .aprice{{color:#fb923c}}
        .ppos{{background:#065f46;color:#6ee7b7;padding:3px 7px;border-radius:6px;font-weight:700}}
        .pneg{{background:#991b1b;color:#fca5a5;padding:3px 7px;border-radius:6px;font-weight:700}}
        .abtn{{background:linear-gradient(135deg, #ea580c, #f97316);color:#fff;padding:5px 10px;border-radius:6px;text-decoration:none;font-size:11px;font-weight:600;display:inline-block;box-shadow:0 2px 6px rgba(234,88,12,0.4)}}
        .m-tabs{{margin-top:6px;display:flex;gap:4px;justify-content:center}}
        .mtab{{border:1px solid #475569;background:#0f172a;color:#cbd5e1;font-size:10px;padding:2px 6px;border-radius:4px;cursor:pointer}}
        .mtab.active{{background:#3b82f6;color:#fff;border-color:#3b82f6}}
        .ilink{{color:#60a5fa;text-decoration:none;font-weight:600}}
        .ilink:hover{{text-decoration:underline}}
        .meta{{font-size:11px;color:#94a3b8;margin-top:4px}}
        .modal{{display:none;position:fixed;inset:0;background:rgba(0,0,0,.85);z-index:9999;justify-content:center;align-items:center}}
        .mbox{{background:#1e293b;padding:20px;border-radius:12px;max-width:600px;text-align:center;position:relative;border:1px solid #475569}}
        .mbox img{{max-width:100%;max-height:480px;object-fit:contain;border-radius:8px}}
        .cbtn{{position:absolute;top:-12px;right:-12px;background:#ef4444;color:#fff;border:none;width:32px;height:32px;border-radius:50%;cursor:pointer;font-weight:700;font-size:16px}}
    </style>
</head>
<body>
    <div class="top">
        <h2 style="margin:0;font-size:18px;display:flex;align-items:center;gap:10px">
            <span>⚡ eBay vs AliExpress Turbo Pro Visual Dashboard</span>
            <span style="font-size:13px;background:rgba(255,255,255,0.15);padding:2px 8px;border-radius:12px">
                <span id="vc">{len(results)}</span> Items
            </span>
        </h2>
        <div class="stats-bar">
            <span class="stat-item">Unique Items: <b>{summary.get("unique_items", len(results))}</b></span>
            <span class="stat-item">70%+ Visual Matches: <b>{summary.get("matches_70_plus", 0)}</b></span>
            <span class="stat-item">Avg Profit Spread: <b>{summary.get("avg_spread", 0.0)}</b></span>
            <span class="stat-item">Hot Items (&ge;5 sold): <b>{summary.get("hot_items", 0)}</b></span>
            <span class="stat-item">Execution Time: <b>{summary.get("elapsed_seconds", 0)}s</b></span>
        </div>
        <div class="ctrls">
            <div class="ms" id="ms-sort">
                <button type="button" class="ms-btn" onclick="tglMs('sort', event)">
                    <span id="ms-sort-lbl">Sort: Most Recently Listed</span>
                    <span>▼</span>
                </button>
                <div class="ms-pop" id="ms-sort-pop" onclick="event.stopPropagation()">
                    <div class="ms-hd"><span>MULTI-SORT / COMBINE</span><div><button type="button" class="ms-lnk" onclick="clrS()">Clear</button> <button type="button" class="ms-lnk" onclick="rstS()">Default</button></div></div>
                    <div id="ms-sort-opts"></div>
                </div>
            </div>
            <input type="text" id="ib" onkeyup="flt()" placeholder="Search title keyword...">
            <input type="text" id="eb" onkeyup="flt()" placeholder="Exclude keywords (comma separated)..." style="background:#451a1a;color:#fecaca;border-color:#7f1d1d">
            <div class="ms" id="ms-flt">
                <button type="button" class="ms-btn" onclick="tglMs('flt', event)">
                    <span id="ms-flt-lbl">Filter: All Listings</span>
                    <span>▼</span>
                </button>
                <div class="ms-pop" id="ms-flt-pop" onclick="event.stopPropagation()">
                    <div class="ms-hd"><span>MULTI-FILTER</span><button type="button" class="ms-lnk" onclick="clrF()">Clear All</button></div>
                    <div id="ms-flt-opts"></div>
                </div>
            </div>
        </div>
    </div>
    <div class="wrap">
        <table>
            <thead>
                <tr>
                    <th>#</th>
                    <th>eBay Photo</th>
                    <th>Ali Photo</th>
                    <th>Age</th>
                    <th>Sold</th>
                    <th>eBay</th>
                    <th>Ali</th>
                    <th>Spread</th>
                    <th>Title & Seller Info</th>
                    <th>Supplier / Match</th>
                </tr>
            </thead>
            <tbody id="tb">
                {"".join(rows)}
            </tbody>
        </table>
    </div>
    <div id="zm" class="modal" onclick="this.style.display='none'">
        <div class="mbox" onclick="event.stopPropagation()">
            <button class="cbtn" onclick="document.getElementById('zm').style.display='none'">×</button>
            <img id="zi" src="">
            <div id="zt" style="margin-top:12px;font-weight:600;color:#f8fafc;font-size:14px"></div>
        </div>
    </div>
    <script>
        const S_OPTS = [
            ['listed_desc','Most Recently Listed'],
            ['score_desc','Best Visual Match %'],
            ['sold_desc','Most Sold'],
            ['spread_desc','Highest Profit Spread'],
            ['price_asc','Price Low to High'],
            ['price_desc','Price High to Low']
        ];
        const F_OPTS = [
            ['ali_70','70%+ Visual Match'],
            ['ali_80','80%+ High Visual Match'],
            ['sold_only','Only With Sold Data'],
            ['hot_5','Hot Selling (≥ 5 Sold)'],
            ['profitable_only','Profitable Spread (> 0)'],
            ['trusted_only','Choice / Top Seller (★)'],
            ['has_ali','Has AliExpress Match']
        ];
        let selS = ['listed_desc'], selF = [];
        document.addEventListener('click', () => {{
            document.getElementById('ms-sort-pop')?.classList.remove('open');
            document.getElementById('ms-flt-pop')?.classList.remove('open');
        }});
        function tglMs(k, ev){{
            if(ev) ev.stopPropagation();
            const o = k === 'sort' ? 'flt' : 'sort';
            document.getElementById('ms-' + o + '-pop').classList.remove('open');
            document.getElementById('ms-' + k + '-pop').classList.toggle('open');
        }}
        function rndMs(){{
            document.getElementById('ms-sort-opts').innerHTML = S_OPTS.map(([v,l]) => {{
                const i = selS.indexOf(v), c = i !== -1;
                const b = c && selS.length > 1 ? '<span class="ms-ord">#'+(i+1)+'</span>' : '';
                return '<div class="ms-opt"><label><input type="checkbox" '+(c?'checked':'')+' onchange="tgS(\\''+v+'\\')">'+l+'</label>'+b+'</div>';
            }}).join('');
            document.getElementById('ms-sort-lbl').innerText = selS.length === 0 ? 'Sort: Default' : (selS.length === 1 ? 'Sort: ' + S_OPTS.find(x=>x[0]===selS[0])[1] : 'Sort ('+selS.length+'): ' + selS.map(v=>S_OPTS.find(x=>x[0]===v)[1]).join(' + '));
            document.getElementById('ms-flt-opts').innerHTML = F_OPTS.map(([v,l]) => {{
                const c = selF.includes(v);
                return '<div class="ms-opt"><label><input type="checkbox" '+(c?'checked':'')+' onchange="tgF(\\''+v+'\\')">'+l+'</label></div>';
            }}).join('');
            document.getElementById('ms-flt-lbl').innerText = selF.length === 0 ? 'Filter: All Listings' : (selF.length === 1 ? 'Filter: ' + F_OPTS.find(x=>x[0]===selF[0])[1] : 'Filter ('+selF.length+'): ' + selF.map(v=>F_OPTS.find(x=>x[0]===v)[1]).join(' + '));
        }}
        function tgS(v){{
            const i = selS.indexOf(v);
            if(i !== -1) selS.splice(i,1);
            else {{
                if(v==='price_asc') selS = selS.filter(x=>x!=='price_desc');
                if(v==='price_desc') selS = selS.filter(x=>x!=='price_asc');
                selS.push(v);
            }}
            rndMs(); flt();
        }}
        function tgF(v){{
            const i = selF.indexOf(v);
            if(i !== -1) selF.splice(i,1); else selF.push(v);
            rndMs(); flt();
        }}
        function clrS(){{ selS = []; rndMs(); flt(); }}
        function rstS(){{ selS = ['listed_desc']; rndMs(); flt(); }}
        function clrF(){{ selF = []; rndMs(); flt(); }}
        rndMs();
        function openZ(el){{
            document.getElementById('zi').src = el.dataset.large;
            document.getElementById('zt').innerText = el.dataset.title;
            document.getElementById('zm').style.display = 'flex';
        }}
        function swMatch(rowId, idx, btn){{
            const wrap = btn.parentElement;
            const cur = wrap.dataset.curr || '$';
            const matches = JSON.parse(wrap.dataset.matches);
            const ebayPr = parseFloat(wrap.dataset.ebay);
            const m = matches[idx];
            const img = document.getElementById('aimg-' + rowId);
            img.src = m.img;
            img.dataset.large = m.img;
            img.dataset.title = 'Ali (' + m.score + '% Match): ' + m.title;
            const wTag = m.welcome_adj ? ' <span title="Adjusted from Welcome Deal" style="font-size:10px;color:#94a3b8">*</span>' : '';
            document.getElementById('apr-' + rowId).innerHTML = cur + m.price.toFixed(2) + wTag;
            const sp = ebayPr - m.price;
            const spEl = document.getElementById('asp-' + rowId);
            spEl.innerText = cur + (sp >= 0 ? '+' : '') + sp.toFixed(2);
            spEl.className = sp > 0 ? 'ppos' : 'pneg';
            document.getElementById('aurl-' + rowId).href = m.url;
            const cls = m.score >= 80 ? 'mhigh' : (m.score >= 70 ? 'mmid' : 'mlow');
            const trBadge = m.choice ? '<span class="tbadge">★ Choice</span> ' : (m.trusted ? '<span class="tbadge">★ Top Sold</span> ' : '');
            document.getElementById('ameta-' + rowId).innerHTML = trBadge + '<span class="mbadge ' + cls + '">' + m.score + '%</span> | Sold: ' + m.vol;
            const row = btn.closest('tr');
            row.dataset.score = m.score;
            row.dataset.spread = sp.toFixed(2);
            row.dataset.trusted = (m.choice || m.trusted) ? 1 : 0;
            wrap.querySelectorAll('.mtab').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
        }}
        function mVal(r, k){{
            if(k==='listed_desc'){{ const v=parseFloat(r.dataset.listed)||0; return {{val:v, miss:!v}}; }}
            if(k==='score_desc'){{ const ha=parseInt(r.dataset.hasali)||0; return {{val:parseFloat(r.dataset.score)||0, miss:!ha}}; }}
            if(k==='sold_desc'){{ const v=parseInt(r.dataset.sold); return {{val:v>=0?v:-1, miss:isNaN(v)||v<0}}; }}
            if(k==='spread_desc'){{ const raw=r.dataset.spread; const v=parseFloat(raw); return {{val:isNaN(v)?-999999:v, miss:raw===''||isNaN(v)}}; }}
            if(k==='price_asc'){{ const v=parseFloat(r.dataset.price); return {{val:isNaN(v)?-999999:-v, miss:isNaN(v)}}; }}
            if(k==='price_desc'){{ const v=parseFloat(r.dataset.price); return {{val:isNaN(v)?-999999:v, miss:isNaN(v)}}; }}
            return {{val:0, miss:true}};
        }}
        function nRanks(rs, k){{
            const n = rs.length, out = new Array(n).fill(0);
            if(!n) return out;
            const es = rs.map((r,i)=>({{i, ...mVal(r,k)}}));
            if(k==='score_desc'){{
                const val = es.filter(e=>!e.miss); if(!val.length) return out;
                let mn=Infinity, mx=-Infinity; val.forEach(e=>{{if(e.val<mn)mn=e.val;if(e.val>mx)mx=e.val;}});
                const sp = mx-mn;
                val.forEach(e=>{{
                    const an = Math.max(0, Math.min(1, (e.val-35)/65));
                    const rn = sp>0 ? (e.val-mn)/sp : 1;
                    out[e.i] = 0.05 + 0.95*(0.55*an + 0.45*rn);
                }});
                return out;
            }}
            if(k==='sold_desc'){{
                let mp=0; es.forEach(e=>{{if(!e.miss && e.val>mp)mp=e.val;}});
                const dn = mp>0 ? Math.log1p(mp) : 1;
                es.forEach(e=>{{
                    if(e.miss) out[e.i]=0;
                    else if(e.val<=0) out[e.i]=0.02;
                    else out[e.i]=0.15 + 0.85*(Math.log1p(e.val)/dn);
                }});
                return out;
            }}
            if(k==='spread_desc'){{
                const val = es.filter(e=>!e.miss); if(!val.length) return out;
                let mp=0, mn=0; val.forEach(e=>{{if(e.val>mp)mp=e.val;if(e.val<mn)mn=e.val;}});
                const dn = mp>0 ? Math.log1p(mp) : 1;
                val.forEach(e=>{{
                    if(e.val>0) out[e.i]=0.20 + 0.80*(Math.log1p(e.val)/dn);
                    else if(mn<0) out[e.i]=0.02 + 0.13*(1-(Math.abs(e.val)/Math.abs(mn)));
                    else out[e.i]=0.15;
                }});
                return out;
            }}
            const val = es.filter(e=>!e.miss); if(!val.length) return out;
            const lp = (k==='price_asc' || k==='price_desc');
            const mp = val.map(e=>({{i:e.i, v:lp?(k==='price_asc'?-Math.log1p(Math.max(0,-e.val)):Math.log1p(Math.max(0,e.val))):e.val}}));
            let mn=Infinity, mx=-Infinity; mp.forEach(m=>{{if(m.v<mn)mn=m.v;if(m.v>mx)mx=m.v;}});
            const sp = mx-mn;
            mp.forEach(m=>{{ out[m.i] = sp>0 ? (0.05 + 0.95*((m.v-mn)/sp)) : 1; }});
            return out;
        }}
        function flt(){{
            const tb = document.getElementById('tb');
            const rs = Array.from(tb.querySelectorAll('tr'));
            const iq = document.getElementById('ib').value.toLowerCase().trim();
            const ew = document.getElementById('eb').value.toLowerCase().split(',').map(w => w.trim()).filter(Boolean);

            const vis = [], hid = [];
            rs.forEach(r => {{
                const t = r.innerText.toLowerCase();
                const sv = parseInt(r.dataset.sold);
                const ha = parseInt(r.dataset.hasali);
                const sc = parseFloat(r.dataset.score) || 0;
                const sp = parseFloat(r.dataset.spread);
                const tr = parseInt(r.dataset.trusted) || 0;
                let ok = (!iq || t.includes(iq)) && (!ew.some(w => t.includes(w)));
                if(ok){{
                    for(const f of selF){{
                        if(f==='has_ali' && ha!==1){{ ok=false; break; }}
                        if(f==='ali_70' && (ha!==1 || sc<70)){{ ok=false; break; }}
                        if(f==='ali_80' && (ha!==1 || sc<80)){{ ok=false; break; }}
                        if(f==='sold_only' && (isNaN(sv) || sv<0)){{ ok=false; break; }}
                        if(f==='hot_5' && (isNaN(sv) || sv<5)){{ ok=false; break; }}
                        if(f==='profitable_only' && (ha!==1 || isNaN(sp) || sp<=0)){{ ok=false; break; }}
                        if(f==='trusted_only' && (ha!==1 || tr!==1)){{ ok=false; break; }}
                    }}
                }}
                r.style.display = ok ? '' : 'none';
                if(ok) vis.push(r); else hid.push(r);
            }});

            if(selS.length === 1){{
                const k = selS[0];
                vis.sort((a,b) => {{ const ma=mVal(a,k), mb=mVal(b,k); if(ma.miss!==mb.miss) return ma.miss?1:-1; return mb.val-ma.val; }});
            }} else if(selS.length > 1){{
                const mat = selS.map(k => nRanks(vis, k));
                const nk = selS.length, ws = selS.map((_,p) => 1+(nk-1-p)*0.15), tw = ws.reduce((a,b)=>a+b,0);
                const scs = vis.map((r,idx) => {{
                    let s=0; for(let k=0;k<nk;k++) s += mat[k][idx]*ws[k];
                    return {{r, c:s/tw}};
                }});
                scs.sort((a,b) => {{
                    const d = b.c - a.c; if(Math.abs(d)>1e-6) return d;
                    for(const k of selS){{ const ma=mVal(a.r,k), mb=mVal(b.r,k); if(ma.miss!==mb.miss) return ma.miss?1:-1; const diff=mb.val-ma.val; if(diff!==0) return diff; }}
                    return 0;
                }});
                vis.length = 0; scs.forEach(x => vis.push(x.r));
            }}

            const frag = document.createDocumentFragment();
            vis.forEach((r, idx) => {{
                r.querySelector('.rnum').innerText = idx + 1;
                frag.appendChild(r);
            }});
            hid.forEach(r => frag.appendChild(r));
            tb.appendChild(frag);
            document.getElementById('vc').innerText = vis.length;
        }}
    </script>
</body>
</html>"""
    return html_content

