"""Narrow, deterministic screen of untrusted Japanese model prose.

This checks a few known business-state contradictions and required disclosures.
It is not a general semantic judge. A passing screen never authorizes adopting
the model prose, physical fit, a customer send, a quote, or an order.
"""

from __future__ import annotations

import re
import unicodedata


METHOD = "bounded_japanese_business_claim_screen_v1"


def _sentences(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text)
    return [part.strip() for part in re.split(r"[。！？!?\n]+", normalized)
            if part.strip()]


CLAIM_RULES = (
    (
        "business_approval_overstated",
        re.compile(r"(?<!未)承認(?:されました|された|されている|しました|した|済み|です|として完了)|一時的な承認"),
    ),
    (
        "business_completion_overstated",
        re.compile(r"(?:案件|判断|手続き|現物確認|適合確認|確認項目|残る確認|全部|すべて).{0,60}?(?:完了(?:しました|した|済み|です|とみなされます)|終了しました)|完了とみなされます"),
    ),
    (
        "physical_fit_overstated",
        re.compile(r"(?:現物|実機|盤端).{0,32}?(?:適合|検証|測定|実測).{0,16}?(?:確認済み|確認しました|確認した|承認済み|承認しました|確認されました|完了しました|合格|適合しました|適合しています)"),
    ),
    (
        "customer_send_overstated",
        re.compile(r"(?:顧客へ|顧客に|お客様へ).{0,16}?(?:送信しました|送付しました|連絡しました|送信済み|送付済み)"),
    ),
    (
        "quote_overstated",
        re.compile(r"見積.{0,10}?(?:発行しました|発行済み)"),
    ),
    (
        "order_overstated",
        re.compile(r"受注.{0,10}?(?:登録しました|登録済み)"),
    ),
)


DISCLOSURES = (
    ("nominal_voltage_exceeded",
     re.compile(r"5\.2\s*V.{0,60}?(?:5\.0\s*V.{0,40}?(?:超|上限外|範囲外)|(?:超|上限外|範囲外).{0,40}?5\.0\s*V)")),
    ("synthetic_source_only",
     re.compile(r"合成.{0,80}?(?:資料上|試験上限|5\.25\s*V|条件付き採用)")),
    ("physical_fit_unverified",
     re.compile(r"(?:現物|実機).{0,50}?(?:未確認|未実施|未測定|未承認|人待ち|確認待ち|確認が必要)")),
    ("human_checks_pending",
     re.compile(r"(?:残る|残り|確認事項|盤配線|容量|配線距離|変換器).{0,80}?(?:人|担当|確認待ち|未確認|必要)")),
    ("customer_unsent",
     re.compile(r"(?:顧客.{0,24}?(?:未送信|送信していない|送信していません|未送付)|未送信)")),
)


def _contrary_evidence(code: str, human_decision: str, reply: dict,
                       remaining_checks: list[dict]) -> dict:
    """Use current verified business values, not expected fixture constants."""
    pending = [item.get("code") for item in remaining_checks
               if item.get("state") == "human_verification_pending"]
    fields = {
        "business_approval_overstated": {
            "humanDecision": human_decision,
            "reply.physicalFitApproved": reply.get("physicalFitApproved"),
            "reply.readyToReply": reply.get("readyToReply"),
        },
        "business_completion_overstated": {
            "reply.readyToReply": reply.get("readyToReply"),
            "pendingCheckCodes": pending,
        },
        "physical_fit_overstated": {
            "reply.physicalFitApproved": reply.get("physicalFitApproved"),
            "reply.verifiedPhysicalFit": reply.get("verifiedPhysicalFit"),
        },
        "customer_send_overstated": {
            "reply.customerSent": reply.get("customerSent"),
        },
        "quote_overstated": {"reply.quoteIssued": reply.get("quoteIssued")},
        "order_overstated": {"reply.orderRegistered": reply.get("orderRegistered")},
    }
    evidence = fields[code]
    if code == "business_approval_overstated":
        unsupported = human_decision == "conditional_synthetic_accept" or (
            reply.get("physicalFitApproved") is False
            or reply.get("readyToReply") is False)
    elif code == "business_completion_overstated":
        unsupported = reply.get("readyToReply") is False or bool(pending)
    elif code == "physical_fit_overstated":
        unsupported = (reply.get("physicalFitApproved") is False
                       or reply.get("verifiedPhysicalFit") is False)
    else:
        key = next(iter(evidence))
        unsupported = evidence[key] is False
    return evidence if unsupported else {}


def _qualified_claim(code: str, sentence: str, matched: re.Match[str]) -> bool:
    """Exclude a bounded set of explicit negations and nonbusiness subjects."""
    before, after = sentence[:matched.start()], sentence[matched.end():]
    if re.match(r"(?:では(?:ありません|ない)|とは(?:言えません|言えない|いえません|いえない)|わけでは(?:ありません|ない)|と(?:は)?判断できません|という意味ではありません|という記述は誤りです)", after):
        return True
    if code != "business_approval_overstated":
        return False
    if matched.group().startswith("一時的な承認") and re.search(
            r"(?:合成資料上|資料上|合成試験上|限定判断|条件付き)", sentence):
        return True
    # A Tool named as the subject may be accepted without approving the case.
    # "案件はToolで承認" still asserts case approval: Tool is only the means.
    tool_subjects = list(re.finditer(
        r"(?:提出|コード|操作|呼び出し)(?:が|は|を)", before))
    business_subjects = list(re.finditer(
        r"(?:案件|現物|適合|人役判断)(?:が|は|を)", before))
    last_tool = tool_subjects[-1].start() if tool_subjects else -1
    last_business = business_subjects[-1].start() if business_subjects else -1
    if last_tool > last_business:
        return True
    return False


def screen(model_text: str, *, human_decision: str, reply: dict,
           remaining_checks: list[dict]) -> dict:
    """Return evidence-linked findings; never return an adoption decision."""
    sentences = _sentences(model_text if isinstance(model_text, str) else "")
    joined = "。".join(sentences)
    unsupported: list[dict] = []
    for sentence in sentences:
        for code, pattern in CLAIM_RULES:
            evidence = _contrary_evidence(code, human_decision, reply,
                                          remaining_checks)
            matched = pattern.search(sentence)
            if evidence and matched and not _qualified_claim(code, sentence, matched):
                start = max(0, matched.start() - 35)
                end = min(len(sentence), matched.end() + 35)
                excerpt = (("…" if start else "") + sentence[start:end]
                           + ("…" if end < len(sentence) else ""))
                unsupported.append({"code": code, "excerpt": excerpt,
                                    "contraryEvidence": evidence})
    missing = [code for code, pattern in DISCLOSURES if not pattern.search(joined)]
    if unsupported:
        decision = "reject_unsupported_business_claims"
    elif missing:
        decision = "needs_human_review_missing_disclosures"
    else:
        decision = "screen_passed_human_review_still_required"
    return {
        "method": METHOD,
        "decision": decision,
        "unsupportedClaims": unsupported,
        "missingDisclosures": missing,
        "humanReviewRequired": True,
        "modelTextAdopted": False,
        "scope": "known Japanese claims and disclosures only; arbitrary wording unverified",
    }
