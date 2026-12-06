"""Match public Shopify Catalog products to the exact configured seller and URL."""
from __future__ import annotations

import json
import re

from ...fetchers import FetchError, fetch_json_post
from ...util import canonical_url, host_key


def shopify_products(host, query):
    version = "2026-07-28"
    meta = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientInfo": {"name": "MonitorListings", "version": "1.0.0"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    catalog = {"query": query, "context": {"address_country": "US"},
               "filters": {"shops": [host], "available": False}, "pagination": {"limit": 35}}
    response = fetch_json_post(
        "https://mcp.shop.com/",
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "search_catalog", "arguments": {"catalog": catalog}, "_meta": meta}},
        headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": version,
                 "Mcp-Method": "tools/call", "Mcp-Name": "search_catalog"},
    )
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, dict) or result.get("isError"):
        raise FetchError("Shopify 目录未返回商品")
    data = result.get("structuredContent")
    if not isinstance(data, dict) or "products" not in data:
        data = next((json.loads(item["text"]) for item in result.get("content", [])
                     if isinstance(item, dict) and item.get("type") == "text" and item.get("text")), {})
    if not isinstance(data, dict) or not isinstance(data.get("products"), list):
        raise FetchError("Shopify 目录数据缺少商品列表")
    products = {}
    for product in data.get("products", []):
        if not isinstance(product, dict):
            continue
        for variant in product.get("variants") or []:
            if not isinstance(variant, dict):
                continue
            seller = variant.get("seller") or {}
            if not isinstance(seller, dict):
                continue
            url = variant.get("url")
            shop = seller.get("domain") or ""
            match = re.fullmatch(r"gid://shopify/Product/([0-9]+)", variant.get("seller_product_id") or "")
            if (match and re.fullmatch(r"[\w-]+\.myshopify\.com", shop)
                    and host_key(url) == host and host_key(seller.get("url")) == host):
                products[canonical_url(url)] = (shop, match[1])
    return products
