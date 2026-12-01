STEALTH_JS = r"""
Object.defineProperty(navigator, 'webdriver', {
  get: () => undefined,
});

Object.defineProperty(navigator, 'languages', {
  get: () => ['de-DE', 'de', 'en-US', 'en'],
});

Object.defineProperty(navigator, 'plugins', {
  get: () => [1, 2, 3, 4, 5],
});

window.chrome = window.chrome || { runtime: {} };
"""

MAGENTO_CART_JS = r"""
() => {
  const raw = localStorage.getItem('mage-cache-storage');

  if (raw == null) {
    return { found: false };
  }

  try {
    const data = JSON.parse(raw);
    return { found: true, cart: data && data.cart ? data.cart : data };
  } catch (error) {
    return { found: false, error: String(error) };
  }
}
"""

DETECT_PAGE_JS = r"""
() => {
  const title = (document.title || "").toLowerCase();
  const text = (document.body?.innerText || "").slice(0, 20000).toLowerCase();
  const html = (document.documentElement?.innerHTML || "").slice(0, 50000).toLowerCase();

  const selectorHit = ["#challenge-form", "#challenge-running", "#cf-challenge-running"].some((selector) => document.querySelector(selector));
  const titleHit = title.includes("just a moment") || title.includes("attention required");
  const bodyHit = text.includes("checking your browser") || text.includes("enable javascript and cookies to continue");

  const magento = !!localStorage.getItem("mage-cache-storage") || !!window.Mage || !!window.checkoutConfig || html.includes("data-mage-init");
  const shopify = !!window.Shopify || html.includes("/cart.js") || html.includes("shopify");
  const woocommerce = html.includes("woocommerce") || html.includes("/wp-content/") || html.includes("/wp-json/");
  const shopware = !!window.shopware || html.includes("shopware");
  const jtl = html.includes("jtl");

  let platform = "Unknown";

  if (magento) platform = "Magento";
  else if (shopify) platform = "Shopify";
  else if (woocommerce) platform = "WooCommerce";
  else if (shopware) platform = "Shopware";
  else if (jtl) platform = "JTL";

  return {
    url: location.href,
    title: document.title,
    platform,
    cloudflare: titleHit || selectorHit || bodyHit,
    cloudflare_marker: titleHit ? "title" : selectorHit ? "dom" : bodyHit ? "body" : null,
    magento,
    shopify,
    woocommerce,
    shopware,
    jtl,
  };
}
"""
