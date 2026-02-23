import asyncio
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

from apify import Actor
from bs4 import BeautifulSoup
from curl_cffi.requests import Session

SITE_HOST = 'www.moderncoinmart.com'
SITE_HOSTS = {'moderncoinmart.com', 'www.moderncoinmart.com'}
BASE_URL = 'https://www.moderncoinmart.com'

# Searchanise API (ModernCoinMart uses Searchanise/Snize for search)
SEARCHANISE_API_KEY = '4v6q6m8v5b'
SEARCHANISE_URL = 'https://searchserverapi.com/getresults'

AVAILABILITY_STATES = ['In Stock', 'Out of Stock', 'Pre-Order', 'Sold Out', 'Coming Soon', 'Discontinued']
MAX_DESCRIPTION_LENGTH = 2000
SKIP_PATH_SEGMENTS = ['/about', '/contact', '/faq', '/help', '/blog', '/my-account', '/cart', '/checkout', '/shipping', '/privacy', '/terms']

products_scraped = 0
scraped_urls: set[str] = set()


def parse_price(price_str: str) -> float | None:
    if not price_str:
        return None
    match = re.search(r'\$?([\d,]+\.?\d*)', price_str)
    if match:
        try:
            return float(match.group(1).replace(',', ''))
        except ValueError:
            return None
    return None


def validate_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ''
        return parsed.scheme in ('http', 'https') and host in SITE_HOSTS
    except Exception:
        return False


def is_search_url(url: str) -> bool:
    return '/search' in url or '?s=' in url or '&s=' in url


def is_product_url(url: str) -> bool:
    if not validate_url(url):
        return False
    if is_search_url(url):
        return False
    parsed = urlparse(url)
    path = parsed.path.strip('/')
    if not path:
        return False
    if any(skip.strip('/') in path for skip in SKIP_PATH_SEGMENTS):
        return False
    # MCM products: /product/{slug}/
    if path.startswith('product/') and not path.startswith('product-category/'):
        return True
    return False


def is_category_url(url: str) -> bool:
    if is_search_url(url):
        return False
    if is_product_url(url):
        return False
    parsed = urlparse(url)
    path = parsed.path.lower().strip('/')
    if not path:
        return True
    if 'product-category' in path:
        return True
    categories = ('silver', 'gold', 'platinum', 'palladium')
    for cat in categories:
        if path.startswith(cat):
            return True
    return False


def search_searchanise(http: Session, query: str, proxies: dict, max_results: int = 48, start_index: int = 0) -> tuple[list[dict], int]:
    """Query the Searchanise API to get MCM search results."""
    params = {
        'api_key': SEARCHANISE_API_KEY,
        'q': query,
        'maxResults': str(max_results),
        'startIndex': str(start_index),
        'sortBy': 'relevance',
        'sortOrder': 'desc',
    }
    try:
        resp = http.get(SEARCHANISE_URL, params=params, proxies=proxies, timeout=30)
        if resp.status_code != 200:
            Actor.log.warning(f"Searchanise API returned {resp.status_code}")
            return [], 0
        data = resp.json()
    except Exception as e:
        Actor.log.error(f"Searchanise API request failed: {e}")
        return [], 0

    total = data.get('totalProducts', 0)
    raw_items = data.get('items', [])
    Actor.log.info(f"Searchanise API: {total} total results, got {len(raw_items)} (offset {start_index})")

    products = []
    for r in raw_items:
        if not isinstance(r, dict):
            continue

        url = r.get('link', '') or r.get('product_url', '')
        if url and not url.startswith('http'):
            url = f"{BASE_URL}{url}" if url.startswith('/') else f"{BASE_URL}/{url}"

        name = r.get('title', '') or r.get('name', '')

        price_val = None
        raw_price = r.get('price', '') or r.get('list_price', '')
        if raw_price:
            try:
                price_val = float(str(raw_price).replace(',', ''))
            except (ValueError, TypeError):
                pass
        price_text = f"${price_val:,.2f}" if price_val else None

        # Images from Searchanise
        image = r.get('image_link', '')
        if not image:
            wc_images = r.get('woocommerce_images', [])
            if wc_images and isinstance(wc_images, list):
                image = wc_images[0] if isinstance(wc_images[0], str) else ''

        sku = r.get('product_code', '') or r.get('product_id', '')

        description = r.get('description', '') or r.get('short_description', '')
        if description:
            description = BeautifulSoup(description, 'html.parser').get_text(strip=True)
            description = description[:MAX_DESCRIPTION_LENGTH]

        availability = 'In Stock'
        qty = r.get('quantity', '')
        if qty is not None:
            try:
                if int(qty) <= 0:
                    availability = 'Out of Stock'
            except (ValueError, TypeError):
                pass

        if url and name:
            products.append({
                'url': url,
                'name': name,
                'price': price_text,
                'priceNumeric': price_val,
                'image': image or None,
                'sku': str(sku) if sku else None,
                'description': description or None,
                'availability': availability,
            })

    return products, total


def extract_product_details(html: str) -> dict:
    soup = BeautifulSoup(html, 'html.parser')

    h1 = soup.select_one('h1.product_title, h1.entry-title, h1')
    name = h1.get_text(strip=True) if h1 else None

    price_text = None
    price_numeric = None

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or '')
            if isinstance(data, list):
                data = data[0]
            if data.get('@type') == 'Product':
                offers = data.get('offers', {})
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                p = offers.get('price')
                if p:
                    price_numeric = float(p)
                    price_text = f"${price_numeric:,.2f}"
        except (json.JSONDecodeError, ValueError, TypeError):
            pass

    if not price_text:
        price_el = soup.select_one('.woocommerce-Price-amount, [itemprop="price"], .summary .price')
        if price_el:
            content = price_el.get('content')
            if content:
                try:
                    price_numeric = float(content)
                    price_text = f"${price_numeric:,.2f}"
                except ValueError:
                    pass
            if not price_text:
                price_text = price_el.get_text(strip=True)
                if price_text and price_text.count('$') > 1:
                    prices = re.findall(r'\$[\d,]+\.?\d*', price_text)
                    price_text = prices[-1] if prices else price_text
                price_numeric = parse_price(price_text)

    og_image = soup.select_one('meta[property="og:image"]')
    image_url = og_image.get('content') if og_image else None
    if not image_url:
        img_el = soup.select_one('.woocommerce-product-gallery img, img.wp-post-image')
        image_url = img_el.get('src') if img_el else None

    sku = None
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or '')
            if isinstance(data, list):
                data = data[0]
            if data.get('@type') == 'Product':
                sku = data.get('sku')
                if sku:
                    break
        except (json.JSONDecodeError, ValueError):
            pass
    if not sku:
        sku_el = soup.select_one('[itemprop="sku"], .sku')
        if sku_el:
            sku = sku_el.get('content') or sku_el.get_text(strip=True)

    availability = "Unknown"
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or '')
            if isinstance(data, list):
                data = data[0]
            if data.get('@type') == 'Product':
                offers = data.get('offers', {})
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                avail = offers.get('availability', '')
                if 'InStock' in avail:
                    availability = "In Stock"
                elif 'OutOfStock' in avail:
                    availability = "Out of Stock"
                elif 'PreOrder' in avail:
                    availability = "Pre-Order"
        except (json.JSONDecodeError, ValueError):
            pass

    if availability == "Unknown":
        page_text = soup.get_text()
        for state in AVAILABILITY_STATES:
            if state in page_text:
                availability = state
                break

    desc_el = soup.select_one(
        '.woocommerce-product-details__short-description, '
        '[itemprop="description"], .product-short-description'
    )
    description = desc_el.get_text(strip=True)[:MAX_DESCRIPTION_LENGTH] if desc_el else None

    return {
        'name': name,
        'price': price_text if price_text and '$' in str(price_text) else None,
        'priceNumeric': price_numeric if price_numeric else parse_price(price_text) if price_text else None,
        'imageUrl': image_url,
        'sku': sku,
        'availability': availability,
        'description': description,
    }


def init_session(proxies: dict) -> Session:
    http = Session(impersonate="chrome110")
    home_resp = http.get(f"{BASE_URL}/", proxies=proxies, timeout=30)
    Actor.log.info(f"Homepage warm-up: status={home_resp.status_code}, cookies={len(http.cookies)}")
    if home_resp.status_code != 200:
        Actor.log.warning(f"Homepage returned {home_resp.status_code}, scraping may fail")
    http.headers.update({'Referer': f'{BASE_URL}/'})
    return http


async def scrape_search(http: Session, query: str, proxies: dict, max_items: int) -> None:
    """Scrape search results using the Searchanise API."""
    global products_scraped
    start_index = 0
    batch_size = min(48, max_items - products_scraped)

    while products_scraped < max_items:
        products, total = search_searchanise(http, query, proxies, max_results=batch_size, start_index=start_index)
        if not products:
            break

        for product in products:
            if products_scraped >= max_items:
                break

            prod_url = product['url'].rstrip('/')
            if prod_url in scraped_urls:
                continue
            scraped_urls.add(prod_url)

            try:
                prod_resp = http.get(prod_url, proxies=proxies, timeout=30)
                if prod_resp.status_code == 200:
                    details = extract_product_details(prod_resp.text)
                    await Actor.push_data({
                        'url': prod_url,
                        'name': details['name'] or product.get('name', ''),
                        'price': details['price'] or product.get('price'),
                        'priceNumeric': details['priceNumeric'] or product.get('priceNumeric'),
                        'imageUrl': details['imageUrl'] or product.get('image'),
                        'sku': details['sku'] or product.get('sku'),
                        'availability': details['availability'] if details['availability'] != 'Unknown' else product.get('availability', 'Unknown'),
                        'description': details['description'] or product.get('description'),
                        'scrapedAt': datetime.now(timezone.utc).isoformat(),
                    })
                else:
                    Actor.log.warning(f"Product page {prod_url} returned {prod_resp.status_code}, using API data")
                    await Actor.push_data({
                        'url': prod_url,
                        'name': product.get('name', ''),
                        'price': product.get('price'),
                        'priceNumeric': product.get('priceNumeric'),
                        'imageUrl': product.get('image'),
                        'sku': product.get('sku'),
                        'availability': product.get('availability', 'In Stock'),
                        'description': product.get('description'),
                        'scrapedAt': datetime.now(timezone.utc).isoformat(),
                    })
            except Exception as e:
                Actor.log.warning(f"Failed to fetch product {prod_url}: {e}, using API data")
                await Actor.push_data({
                    'url': prod_url,
                    'name': product.get('name', ''),
                    'price': product.get('price'),
                    'priceNumeric': product.get('priceNumeric'),
                    'imageUrl': product.get('image'),
                    'sku': product.get('sku'),
                    'availability': product.get('availability', 'In Stock'),
                    'description': product.get('description'),
                    'scrapedAt': datetime.now(timezone.utc).isoformat(),
                })

            products_scraped += 1
            Actor.log.info(f"Scraped {products_scraped}/{max_items} products")

        start_index += batch_size
        if start_index >= total:
            break
        batch_size = min(48, max_items - products_scraped)


async def scrape_product(http: Session, url: str, proxies: dict, max_items: int) -> None:
    global products_scraped
    if products_scraped >= max_items:
        return

    url = url.rstrip('/')
    if url in scraped_urls:
        return
    scraped_urls.add(url)

    Actor.log.info(f"Fetching product ({products_scraped + 1}/{max_items}): {url}")
    try:
        response = http.get(url, proxies=proxies, timeout=30)
    except Exception as e:
        Actor.log.error(f"Failed to fetch product {url}: {e}")
        return

    if response.status_code != 200:
        Actor.log.warning(f"Non-200 status ({response.status_code}) for product {url}")
        return

    details = extract_product_details(response.text)
    await Actor.push_data({
        'url': url,
        'name': details['name'],
        'price': details['price'],
        'priceNumeric': details['priceNumeric'],
        'imageUrl': details['imageUrl'],
        'sku': details['sku'],
        'availability': details['availability'],
        'description': details['description'],
        'scrapedAt': datetime.now(timezone.utc).isoformat(),
    })

    products_scraped += 1
    Actor.log.info(f"Scraped {products_scraped}/{max_items} products")


async def main():
    global products_scraped

    async with Actor:
        actor_input = await Actor.get_input() or {}
        start_urls_input = actor_input.get("start_urls", [])
        search_terms = actor_input.get("search_terms", [])
        max_items = actor_input.get("max_items", 10)

        search_queries = []
        start_urls = []
        for term in search_terms:
            term = term.strip()
            if term:
                search_queries.append(term)
                Actor.log.info(f"Added search term: '{term}' (will use Searchanise API)")

        for item in start_urls_input:
            if isinstance(item, dict) and "url" in item:
                url = item["url"]
            elif isinstance(item, str):
                url = item
            else:
                continue
            if validate_url(url):
                start_urls.append(url)
            else:
                Actor.log.warning(f"Skipping non-MCM URL: {url}")

        if not search_queries and not start_urls:
            default_term = "Silver coin"
            search_queries = [default_term]
            Actor.log.info(f"No input provided, defaulting to search: '{default_term}'")

        Actor.log.info(f"Starting MCM Scraper with {len(search_queries)} search queries, {len(start_urls)} start URLs, max_items={max_items}")

        Actor.log.info("Configuring RESIDENTIAL proxy with US country")
        proxy_configuration = await Actor.create_proxy_configuration(
            actor_proxy_input={
                'useApifyProxy': True,
                'apifyProxyGroups': ['RESIDENTIAL'],
                'apifyProxyCountry': 'US',
            },
        )

        proxy_url = await proxy_configuration.new_url()
        proxies = {"http": proxy_url, "https": proxy_url}

        http = init_session(proxies)

        for query in search_queries:
            if products_scraped >= max_items:
                break
            await scrape_search(http, query, proxies, max_items)

        for url in start_urls:
            if products_scraped >= max_items:
                break
            if is_search_url(url):
                parsed = urlparse(url)
                qs = parse_qs(parsed.query)
                query = qs.get('s', qs.get('q', ['']))[0]
                if query:
                    await scrape_search(http, query, proxies, max_items)
            elif is_product_url(url):
                await scrape_product(http, url, proxies, max_items)
            else:
                url_key = urlparse(url).path.strip('/').split('/')[-1].replace('-', ' ')
                await scrape_search(http, url_key, proxies, max_items)

        Actor.log.info(f'Scraping completed. Total products scraped: {products_scraped}')


if __name__ == "__main__":
    asyncio.run(main())
