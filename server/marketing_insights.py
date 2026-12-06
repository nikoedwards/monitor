"""Evidence and editorial selection for the marketing overview."""
from __future__ import annotations

from collections import Counter
import re
from urllib.parse import urlsplit


LABELS = {"media": "媒体", "creators": "达人", "community": "社群", "social": "官方社交", "ads": "广告"}
EMPTY = "本期证据不足，暂无可确认的营销洞察。"

# A conservative, reproducible comparison of the brand's own copy. Other
# languages and themes remain available to the model through original samples.
OWNED_THEMES = {
    "offer": ("价格优惠", re.compile(r"黑五|折扣|优惠|促销|セール|할인|\b(?:black friday|cyber monday|discount|coupon|promo code)\b|\d+\s*%\s*off\b", re.I),
              "品牌可能把促成近期购买放在了更靠前的位置", "观察活动结束后，后续帖子是否仍以折扣或优惠码引导购买"),
    "launch": ("新品发布", re.compile(r"新品|首发|预售|予約開始|사전예약|\b(?:pre[ -]?order|introducing|now launching|new product)\b", re.I),
               "品牌可能在把官方渠道的传播重点转向新品认知", "核对后续内容是否继续解释同一新品的用途，以及媒体或达人是否开始独立评测"),
    "workflow": ("使用教程", re.compile(r"教程|操作演示|使用指南|使い方|사용법|\b(?:how to|tutorial|walkthrough|step.by.step)\b", re.I),
                 "品牌可能在把传播重点转向教会用户如何使用产品", "核对后续教程是否持续覆盖不同使用场景，并观察社群里是否出现对应的使用反馈"),
}


def owned_copy_profiles(records: list[dict]) -> dict:
    """Count distinct nonempty copy on each official platform, within one period."""
    platforms = {}
    for record in records:
        platform = str(record.get("platform") or "").strip().casefold()
        copy = " ".join(f"{record.get('title') or ''} {record.get('body') or ''}".casefold().split())
        if platform and copy:
            platforms.setdefault(platform, {}).setdefault(copy, record)
    profiles = {}
    for platform, copies in platforms.items():
        if len(copies) < 5:
            continue
        themes = {}
        for key, (_, pattern, _, _) in OWNED_THEMES.items():
            matched = [record for copy, record in copies.items() if pattern.search(copy)]
            themes[key] = {"count": len(matched), "example": next(iter(content_examples(matched[:1])), {})}
        profiles[platform] = {"total": len(copies), "themes": themes}
    return profiles


def creator_content_case(row, sources: dict) -> dict | None:
    if not isinstance(row, dict) or not isinstance(row.get("id"), str):
        return None
    source = sources.get(row["id"])
    fields = ("format", "title", "observation", "value", "adaptation", "quote")
    if not source or not all(isinstance(row.get(k), str) and row[k].strip() for k in fields):
        return None
    case = {k: row[k].strip() for k in fields}
    quote = " ".join(case["quote"].split())
    if not any(quote in " ".join((source.get(k) or "").split()) for k in ("title", "body")):
        return None
    case["source"] = {k: source.get(k) for k in ("title", "author", "platform", "url")}
    return case


def creator_data_analysis(records: list[dict]) -> dict:
    platforms = Counter()
    tagged = classified = measured = total_views = 0
    peak = None
    for record in records:
        if record.get("platform"):
            platforms[record["platform"]] += 1
        metrics = record.get("metrics") or {}
        if isinstance(metrics.get("is_sponsored"), bool):
            classified += 1
            tagged += int(metrics["is_sponsored"])
        views = metrics.get("views")
        if isinstance(views, str) and views.strip().isascii() and views.strip().isdecimal():
            views = int(views.strip())
        if type(views) is not int or views < 0:
            continue
        measured += 1
        total_views += views
        if views and (peak is None or views > peak["views"]):
            peak = {"title": record.get("title") or "", "views": views, "url": record.get("url") or ""}
    leading_count = max(platforms.values(), default=0)
    return {
        "total": len(records),
        "leading_platforms": sorted(p for p, n in platforms.items() if n == leading_count),
        "leading_count": leading_count,
        "sponsor_classified": classified,
        "sponsor_tagged": tagged,
        "measured_views": measured,
        "total_views": total_views,
        "peak": peak,
    }


def content_examples(records: list[dict]) -> list[dict]:
    """Sample across the dated records, preferring distinct sources."""
    seen, examples, remainder = set(), [], []
    anchors = [0, len(records) // 2, len(records) - 1] if records else []
    for index in dict.fromkeys([*anchors, *range(len(records))]):
        record = records[index]
        title = " ".join(str(record.get("title") or record.get("body") or "").split())[:140]
        if not title:
            continue
        source = str(record.get("author") or record.get("platform") or "")[:80]
        body = " ".join(str(record.get("body") or "").split())[:200]
        excerpt = body[len(title):].strip() if body.startswith(title) else body
        sample = {"text": f"{str(record.get('occurred_at') or '')[:10]} {source}《{title}》", "excerpt": excerpt}
        url = record.get("url") or ""
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            try:
                if urlsplit(url).hostname:
                    sample["url"] = url
            except ValueError:
                pass
        if source in seen:
            if len(remainder) < 3:
                remainder.append(sample)
        else:
            seen.add(source)
            examples.append(sample)
        if len(examples) == 3:
            break
    return (examples + remainder)[:3]


def period_facts(channel: str, module: dict) -> str:
    n = module.get("total", 0)
    if module.get("status") != "ready":
        return ""
    if channel == "ads":
        changed = module.get("changed_ads")
        edits = f"，证实文案变化 {changed} 条" if changed is not None else ""
        return f"首次收录 {module['new_ads']} 条，记录停投 {module['stopped_ads']} 条{edits}。"
    if channel == "creators":
        return (f"收录 {n} 条，可识别的 {module['identified_accounts']} 个平台账号中，"
                f"{module['single_post_accounts']} 个仅出现一次。"
                f"{module['collab_posts']} 条命中品牌关联标记，{module['sponsored_posts']} 条命中赞助标记。")
    if channel == "community":
        return f"收录 {n} 条，其中主帖 {module['posts']} 条、回复 {module['replies']} 条。"
    if channel == "media":
        tiers = {item["tier"]: item["total"] for item in module["by_tier"]}
        return (f"收录 {n} 篇，一至四线媒体报道分别为 "
                + "、".join(str(tiers.get(f"tier_{i}", 0)) for i in range(1, 5)) + " 篇。")
    if not module["measured_posts"]:
        return f"收录 {n} 条内容，缺少互动数。"
    return f"收录 {n} 条内容，有互动数的 {module['measured_posts']} 条合计 {module['total_engagement']} 次互动，其中单条最高 {module['peak_engagement']} 次。"


def marketing_evidence(current: dict, previous: dict, window: dict, earlier: dict | None = None) -> dict:
    evidence = {}
    periods = (("current", "本期", current), ("previous", "上期", previous), ("earlier", "再上一期", earlier or {}))
    for period, label, modules in periods:
        for channel, module in modules.items():
            fact = period_facts(channel, module)
            if not fact:
                continue
            ref = f"{period}.{channel}"
            if module.get("total") == 1000:
                fact = "达到读取上限，仅计最近 1000 条。" + fact
            latest = (module.get("last_data_at") or "")[:10]
            end = window.get("end" if period == "current" else f"{period}_end", "")
            if channel != "ads" and latest and latest < end:
                fact += f"末条记录日期为 {latest}。"
            evidence[ref] = {"text": f"{label}{LABELS[channel]} · {fact}"}
            if channel == "social" and module.get("peak_example"):
                sample = module["peak_example"][0]
                evidence[f"{ref}.peak"] = {**sample, "text": f"{label}互动最高的官方内容 · {sample['text']}"}
            for i, example in enumerate(module.get("examples", []), start=1):
                evidence[f"{ref}.{i}"] = {**example, "text": f"{label}{LABELS[channel]} · {example['text']}"}
    return {"range": window, "evidence": evidence}


def owned_strategy(current: dict, previous: dict, earlier: dict, research: dict) -> list[dict]:
    """Surface the strongest like-for-like copy shift, including its denominator."""
    periods = [modules.get("social", {}) for modules in (current, previous, earlier)]
    profiles = [m.get("copy_profiles", {}) if m.get("total", 0) < 1000 else {} for m in periods]
    candidates = []
    for platform in sorted(profiles[0].keys() & profiles[1].keys()):
        for theme in OWNED_THEMES:
            now, last = (p[platform] for p in profiles[:2])
            hits = now["themes"][theme]["count"]
            gain = hits / now["total"] - last["themes"][theme]["count"] / last["total"]
            if hits >= 3 and gain >= 0.25:
                candidates.append((gain, hits, platform, theme))
    if not candidates:
        return []
    _, _, platform, theme = max(candidates)
    label, _, meaning, check = OWNED_THEMES[theme]
    refs, trajectory = [], []
    for period, name, group in zip(("earlier", "previous", "current"), ("再上一期", "上期", "本期"), reversed(profiles)):
        if platform not in group:
            continue
        profile = group[platform]
        count = profile["themes"][theme]["count"]
        start = research["range"].get("start" if period == "current" else f"{period}_start", "")
        end = research["range"].get("end" if period == "current" else f"{period}_end", "")
        sample = profile["themes"][theme]["example"]
        ref = f"{period}.social.{theme}"
        text = f"{name} {start} 至 {end} · 官方 {platform} 去重文案 {profile['total']} 条，{count} 条命中{label}关键词。"
        if sample:
            text += f" 例：{sample['text']}"
        research["evidence"][ref] = {**sample, "text": text}
        refs.append(ref)
        trajectory.append(f"{name} {count}/{profile['total']}")
    return [{"title": f"官方 {platform} 本期更常谈及{label}", "change": "同平台去重文案中，含相关关键词的条数占比为" + "，".join(trajectory) + "。",
             "hypothesis": meaning + "。", "alternative": "短期活动排期或采集到的账号组合变化，也可能造成这一差异。",
             "check": check + "。", "evidence_ids": refs}]


def rule_findings(current: dict, previous: dict) -> list[dict]:
    findings = []

    def add(title, refs, hypothesis, check):
        findings.append({"title": title, "evidence_ids": refs, "hypothesis": hypothesis, "check": check})

    community = current.get("community", {})
    prior = previous.get("community", {})
    if all(10 <= m.get("total", 0) < 1000 for m in (community, prior)):
        change = community["replies"] / community["total"] - prior["replies"] / prior["total"]
        if abs(change) >= 0.20:
            direction = "上升" if change > 0 else "下降"
            add(f"社群回复占比{direction}了 {abs(change)*100:.0f} 个百分点",
                ["current.community", "previous.community"], "",
                "按同一社群拆分主帖和回复，确认变化来自讨论节奏还是收录来源的变化。")

    social = current.get("social", {})
    if 4 <= social.get("measured_posts", 0) == social.get("total") < 1000 and social["total_engagement"] >= 20:
        share = social["peak_engagement"] / social["total_engagement"]
        if share >= 0.65:
            refs = ["current.social", "current.social.peak"] if social.get("peak_example") else ["current.social"]
            add(f"单条官方内容贡献了本期 {share:.0%} 的互动", refs,
                "", "单列这条内容，再比较其余帖子的互动，判断该题材是否值得复用。")

    creators = current.get("creators", {})
    accounts = creators.get("identified_accounts", 0)
    last = previous.get("creators", {})
    # With all authors identified, total minus account count is exactly the
    # number of additional posts beyond each account's first in that period.
    comparable = all(8 <= m.get("identified_posts", 0) == m.get("total") < 1000 for m in (creators, last))
    if comparable and creators["total"] <= last["total"] * 0.8 and abs(accounts - last["identified_accounts"]) <= 0.1 * last["identified_accounts"]:
        add("达人发帖减少，参与账号数仍接近上期", ["current.creators", "previous.creators"],
            "变化主要落在同一账号的后续发帖上，发布排期可能比合作规模更值得查。",
            "交叉核对两期账号名单与后续发帖日期，区分原有账号降频和新账号替换。")
    elif accounts >= 8 and creators["total"] < 1000 and creators["single_post_accounts"] / accounts >= 0.8:
        add("多数可识别的达人账号在本期只发过一条相关内容", ["current.creators"], "",
            "下期核对哪些账号围绕同一卖点再次发布，区分持续传播和一次性提及。")

    ads = current.get("ads", {})
    new, stopped = ads.get("new_ads", 0), ads.get("stopped_ads", 0)
    if stopped >= 5 and stopped >= 1.4 * new:
        add("记录到的停投素材多于首次收录的素材", ["current.ads"],
            "一批素材可能到了集中下线的节点，单凭素材条数还看不出预算方向。",
            "核对停投素材的上线日期和落地页，看它们是否属于同一轮活动。")

    media = current.get("media", {})
    n = media.get("total", 0)
    top = sum(row["total"] for row in media.get("by_tier", []) if row["tier"] == "tier_1")
    classified = sum(row["total"] for row in media.get("by_tier", []) if row["tier"] in {"tier_1", "tier_2", "tier_3", "tier_4"})
    if 10 <= n < 1000 and classified == n and top / n <= 0.1:
        add("本期报道很少进入一线媒体", ["current.media"], "",
            "对照报道标题与首发来源，区分同一消息被转载和多个媒体独立选题。")
    return findings[:3]


def grounded_findings(rows: list, evidence: dict) -> list[dict]:
    result, titles, used_refs = [], set(), set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        refs = row.get("evidence_ids")
        if not isinstance(refs, list) or not refs or any(not isinstance(r, str) or r not in evidence for r in refs):
            continue
        if not any(r.startswith("current.") for r in refs) or len(set(refs)) > 4:
            continue
        title, hypothesis, check = (row.get(k, "") for k in ("title", "hypothesis", "check"))
        if not all(isinstance(t, str) for t in (title, hypothesis, check)):
            continue
        title, hypothesis, check = title.strip(), hypothesis.strip(), check.strip()
        key = frozenset(refs)
        if not title or title in titles or key in used_refs or (hypothesis and not check):
            continue
        titles.add(title)
        used_refs.add(key)
        result.append({"title": title, "hypothesis": hypothesis, "check": check,
                       "evidence": [evidence[r] for r in dict.fromkeys(refs)]})
        if len(result) == 3:
            break
    return result


def grounded_strategies(rows: list, evidence: dict) -> list[dict]:
    result, seen_titles, seen_refs = [], set(), set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        fields = ("title", "change", "hypothesis", "alternative", "check")
        if not all(isinstance(row.get(k), str) and row[k].strip() for k in fields):
            continue
        refs = row.get("evidence_ids")
        if not isinstance(refs, list) or not 2 <= len(refs) <= 6 or any(not isinstance(r, str) or r not in evidence for r in refs):
            continue
        # Require a content example or a copy profile from both sides of the comparison.
        periods = {r.split(".")[0] for r in refs if len(r.split(".")) >= 3}
        if "current" not in periods or not periods.intersection({"previous", "earlier"}):
            continue
        card = {k: row[k].strip() for k in fields}
        if card["title"] in seen_titles or frozenset(refs) in seen_refs:
            continue
        seen_titles.add(card["title"])
        seen_refs.add(frozenset(refs))
        result.append({**card, "evidence": [evidence[r] for r in dict.fromkeys(refs)]})
        if len(result) == 2:
            break
    return result
