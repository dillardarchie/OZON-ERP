from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

# 反爬/验证页标记：URL 只看 path（Camoufox 过盾后正常 PDP 仍可能保留
# ?__rr=1&abt_att=1 查询串，不能据 URL 中的 __rr 判为挑战页）。
_CHALLENGE_PATH_MARKERS = ("/antibot", "/challenge", "/captcha")
_CHALLENGE_TITLE_MARKERS = (
    "antibot", "challenge", "captcha", "доступ ограничен", "access restricted",
    "verify you are human",
)

_PAGE_PARSE_SCRIPT = r"""
(function(j1, j2) {
  const ws1 = (j1 && j1.widgetStates) || {};
  const ws2 = (j2 && j2.widgetStates) || {};
  const allWs = Object.assign({}, ws1, ws2);
  const keys = Object.keys(allWs);

  function tp(v) {
    if (!v) return null;
    if (typeof v === 'object') return v;
    try { return JSON.parse(v); } catch(e) { return null; }
  }

  const out = {
    images: [],
    videos: [],
    videoCovers: [],
    title: '',
    roofTitle: '',
    breadcrumbs: [],
    categoryPath: '',
    description: '',
    richAnnotation: '',
    richAnnotationJson: null,
    tags: [],
    characteristics: [],
    price: null
  };

  // 1. 高清相册图池 (webGallery)
  for (const k of keys) {
    if (k.split('-')[0] === 'webGallery') {
      const g = tp(allWs[k]);
      if (g && Array.isArray(g.images)) {
        for (const im of g.images) {
          const src = (im && (im.src || im.image || im.url)) || '';
          if (src) out.images.push(src);
        }
      }
    }
  }
  out.images = [...new Set(out.images)];

  // 2. 视频直链与视频封面 (卖家官方 webGallery 优先，买家评价 webListPhotos 为补充)
  const sellerVideos = [];
  const sellerCovers = [];
  const buyerVideos = [];
  const buyerCovers = [];

  for (const k of keys) {
    const base = k.split('-')[0];
    if (base === 'webGallery') {
      const g = tp(allWs[k]);
      if (g) {
        const gCover = (typeof g.videoCover === 'string' ? g.videoCover : (g.videoCover && (g.videoCover.url || g.videoCover.src || g.videoCover.coverUrl))) || '';
        if (Array.isArray(g.videos)) {
          for (const v of g.videos) {
            const vUrl = (v && (typeof v === 'string' ? v : (v.url || v.videoUrl || v.src))) || '';
            const cUrl = (v && typeof v === 'object' && (v.coverUrl || v.previewUrl)) || gCover || '';
            if (vUrl && typeof vUrl === 'string') {
              sellerVideos.push(vUrl.startsWith('//') ? 'https:' + vUrl : vUrl);
              if (cUrl && typeof cUrl === 'string') sellerCovers.push(cUrl.startsWith('//') ? 'https:' + cUrl : cUrl);
            }
          }
        }
        if (gCover && typeof gCover === 'string') {
          sellerCovers.push(gCover.startsWith('//') ? 'https:' + gCover : gCover);
        }
      }
    } else if (base === 'webListPhotos') {
      const lp = tp(allWs[k]);
      if (lp && Array.isArray(lp.mediaContent)) {
        for (const m of lp.mediaContent) {
          if (m && m.type === 'VIDEO' && m.videoUrl) {
            const vUrl = m.videoUrl.startsWith('//') ? 'https:' + m.videoUrl : m.videoUrl;
            const cUrl = m.previewUrl || m.coverUrl || '';
            buyerVideos.push(vUrl);
            if (cUrl) buyerCovers.push(cUrl.startsWith('//') ? 'https:' + cUrl : cUrl);
          }
        }
      }
    }
  }
  // 卖家视频排在最前面（第1条作为主封面视频），买家优质视频作为后续描述视频补充
  out.videos = [...new Set([...sellerVideos, ...buyerVideos])];
  out.videoCovers = [...new Set([...sellerCovers, ...buyerCovers])];

  // 3. 官方完整标题与屋顶标题 (webProductHeading / breadCrumbs)
  for (const k of keys) {
    if (k.split('-')[0] === 'webProductHeading') {
      const h = tp(allWs[k]);
      if (h && h.title) out.title = h.title;
      if (h && (h.superTitle || h.roofTitle)) out.roofTitle = h.superTitle || h.roofTitle;
    }
  }

  // 4. 面包屑导航与类目路径 (breadCrumbs)
  for (const k of keys) {
    if (k.toLowerCase().includes('crumb')) {
      const bc = tp(allWs[k]);
      if (bc && Array.isArray(bc.breadcrumbs)) {
        out.breadcrumbs = bc.breadcrumbs.map(x => (x && (x.text || x.name)) || '').filter(Boolean);
        if (out.breadcrumbs.length) {
          out.categoryPath = out.breadcrumbs.join(' > ');
        }
      }
    }
  }

  // 5. 描述全文与富媒体长图副内容 (webDescription)
  let extractedRichText = '';
  function extractTextFromRich(node) {
    if (!node) return;
    if (typeof node === 'string') {
      if (!node.startsWith('http') && node.length > 1) extractedRichText += node.trim() + '\n';
      return;
    }
    if (Array.isArray(node)) {
      for (const item of node) extractTextFromRich(item);
      return;
    }
    if (typeof node === 'object') {
      if (node.text) {
        if (typeof node.text === 'string') extractedRichText += node.text.trim() + '\n';
        else if (node.text.content) extractTextFromRich(node.text.content);
        else if (node.text.items) extractTextFromRich(node.text.items);
      }
      if (node.content && typeof node.content === 'string') {
        extractedRichText += node.content.trim() + '\n';
      }
      for (const k of Object.keys(node)) {
        if (k !== 'text' && k !== 'content') extractTextFromRich(node[k]);
      }
    }
  }

  for (const k of keys) {
    const base = k.split('-')[0].toLowerCase();
    if (base === 'webdescription' || base.includes('description') || base.includes('richtext')) {
      const d = tp(allWs[k]);
      if (d) {
        if (typeof d === 'string') {
          out.description = d;
        } else if (typeof d === 'object') {
          if (d.richAnnotation) {
            out.richAnnotation = typeof d.richAnnotation === 'string' ? d.richAnnotation : JSON.stringify(d.richAnnotation);
            out.description = out.richAnnotation;
          }
          if (d.richAnnotationJson) {
            out.richAnnotationJson = d.richAnnotationJson;
            out.richContent = JSON.stringify(d.richAnnotationJson);
            extractTextFromRich(d.richAnnotationJson);
            if (!out.description && extractedRichText.trim()) {
              out.description = extractedRichText.trim();
            }
          }
          if (!out.description && d.text) {
            out.description = d.text;
          }
        }
      }
    }
  }

  // 6. 标签池 (webHashtags 官方精准标签 + tagList 分类标签，双源合并去重)
  const productHashtags = [];
  const categoryTags = [];

  for (const k of keys) {
    const base = k.split('-')[0].toLowerCase();
    if (base.includes('hashtag')) {
      const h = tp(allWs[k]);
      if (h && Array.isArray(h.badges)) {
        for (const b of h.badges) {
          const txt = (b && (b.text || b.name)) || '';
          if (txt) {
            const cleanTag = txt.replace(/^#/, '').replace(/_/g, ' ').trim();
            if (cleanTag) productHashtags.push(cleanTag);
          }
        }
      }
    } else if (base === 'taglist' || base.includes('taglist')) {
      const t = tp(allWs[k]);
      if (t && Array.isArray(t.items)) {
        for (const it of t.items) {
          const name = (it && (it.name || it.text)) || '';
          if (name && typeof name === 'string') {
            categoryTags.push(name.trim());
          }
        }
      }
    }
  }

  // 优先采用商品专属 hashtags，再用分类 tags 补充，并去重保持最多 30 个（对齐 Ozon 属性 23171 上限）
  out.tags = [...new Set([...productHashtags, ...categoryTags])].slice(0, 30);

  // 7. 规格特征属性 (webShortCharacteristics / webCharacteristics)
  for (const k of keys) {
    const base = k.split('-')[0];
    if (base === 'webShortCharacteristics' || base === 'webCharacteristics') {
      const c = tp(allWs[k]);
      if (c && Array.isArray(c.characteristics)) {
        for (const grp of c.characteristics) {
          if (grp.short && Array.isArray(grp.short)) {
            for (const item of grp.short) {
              const keyName = item.name || item.key || '';
              const valText = (item.values && item.values[0] && item.values[0].text) || '';
              if (keyName && valText) out.characteristics.push({ title: keyName, value: valText });
            }
          } else if (grp.title && grp.values && Array.isArray(grp.values)) {
            const keyName = (grp.title && (grp.title.textRs ? grp.title.textRs[0]?.content : (grp.title.name || grp.title))) || grp.name || grp.key || '';
            const valText = (grp.values && grp.values[0] && grp.values[0].text) || '';
            if (keyName && valText) out.characteristics.push({ title: keyName, value: valText });
          }
        }
      }
    }
  }

  // 8. 现价
  for (const k of keys) {
    if (k.split('-')[0] === 'webPrice') {
      const p = tp(allWs[k]);
      if (p) out.price = p.cardPrice || p.price;
    }
  }

  // 9. 智能解析富媒体长图中的高清海报并补充纯文本描述
  if (out.richAnnotationJson) {
    function findRichImgs(node) {
      if (!node) return;
      if (typeof node === 'string') {
        if (node.startsWith('http') && (node.includes('.jpg') || node.includes('.png') || node.includes('.webp') || node.includes('/s3/'))) {
          out.images.push(node);
        }
        return;
      }
      if (Array.isArray(node)) {
        for (const it of node) findRichImgs(it);
        return;
      }
      if (typeof node === 'object') {
        for (const k of ['src', 'srcMobile', 'url', 'previewUrl']) {
          if (node[k] && typeof node[k] === 'string' && node[k].startsWith('http')) {
            out.images.push(node[k]);
          }
        }
        for (const v of Object.values(node)) findRichImgs(v);
      }
    }
    findRichImgs(out.richAnnotationJson);
    out.images = [...new Set(out.images)];
  }

  out.hasDetailContent = Boolean(
    out.description || out.richContent || out.tags.length || out.characteristics.length
  );

  if (!out.description && out.title) {
    let fallback = out.title;
    if (out.characteristics && out.characteristics.length) {
      const charSummary = out.characteristics.slice(0, 6).map(c => `${c.title}: ${c.value}`).join(', ');
      fallback += '\n\nХарактеристики товара: ' + charSummary + '.';
    }
    out.description = fallback;
  }

  return out;
})
"""

def _is_challenge_url(url: str) -> bool:
    """最终 URL 的 path 是否为验证/挑战地址（忽略查询串，避免 __rr 误判）。"""
    try:
        path_l = (urlsplit(str(url or "")).path or "").lower()
    except ValueError:
        path_l = ""
    return any(marker in path_l for marker in _CHALLENGE_PATH_MARKERS)


def _detect_antibot_challenge(url: str, title: str, widget_count: int, body_text_length: int) -> str | None:
    """识别 Ozon 反爬挑战/未注水页面。

    返回可读拦截原因；正常页面返回 None。判定条件：
      - 最终 URL 的 path 为验证地址（``/antibot``、``/challenge``、``/captcha``）；
        正常商品页保留 ``?__rr=1&abt_att=1`` 查询串不算挑战；
      - 页面 title 含 ``Antibot`` / ``challenge`` / ``captcha`` 等验证标记；
      - 等待结束后 ``state-*`` 商品数据节点数为 0 且页面正文为空。
    """
    if _is_challenge_url(url):
        return "Ozon 反爬挑战页拦截（页面重定向至验证地址）"
    title_text = str(title or "").strip()
    title_l = title_text.lower()
    if any(marker in title_l for marker in _CHALLENGE_TITLE_MARKERS):
        return f"Ozon 反爬挑战页拦截（页面标题: {title_text or 'unknown'}）"
    if int(widget_count or 0) <= 0 and int(body_text_length or 0) <= 0:
        return "Ozon 反爬挑战页拦截（页面无商品数据节点且内容为空）"
    return None

def parse_product_page_payload(payload: Any, sku: str = "") -> dict[str, Any]:
    """Normalize an already evaluated Ozon page payload into the enrichment shape."""
    if not isinstance(payload, dict):
        return {"sku": str(sku), "status": "failed", "images": [], "videos": [], "videoCovers": [], "title": "", "roofTitle": "", "categoryPath": "", "description": "", "tags": [], "characteristics": [], "error": "??????????"}
    item = dict(payload)
    item["sku"] = str(item.get("sku") or sku)
    for key in ("images", "videos", "videoCovers", "tags"):
        values = item.get(key) or []
        item[key] = list(dict.fromkeys(str(v).strip() for v in values if str(v).strip())) if isinstance(values, (list, tuple)) else []
    chars = []
    for value in item.get("characteristics") or []:
        if isinstance(value, dict) and str(value.get("title") or "").strip() and str(value.get("value") or "").strip():
            chars.append({"title": str(value["title"]).strip(), "value": str(value["value"]).strip()})
    item["characteristics"] = chars
    for key in ("title", "roofTitle", "categoryPath", "description", "richAnnotation", "richContent"):
        item[key] = str(item.get(key) or "").strip()
    item.setdefault("breadcrumbs", [])
    item.setdefault("richAnnotationJson", None)
    has_images = bool(item["images"])
    has_detail = bool(item["description"] or item["richContent"] or item["tags"] or item["characteristics"])
    item["hasDetailContent"] = has_detail
    if item.get("status") not in {"blocked", "failed", "error", "not_found", "no_browser"}:
        item["status"] = "success" if has_images and has_detail else "partial"
    return item
