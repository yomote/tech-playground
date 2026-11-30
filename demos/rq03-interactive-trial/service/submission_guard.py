"""Pre-submit guard for the fixed synthetic TS-40 wording trial.

This module makes a narrow, deterministic check. It never writes a business
reply or marks model prose as human-approved. The caller may save ``trace`` in
an isolated experiment artifact; it must not put rejected text in a business
draft table.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import unicodedata


METHOD = "ts40_six_pending_and_voltage_scope_pre_submit_guard_v3"
MAX_ATTEMPTS = 2
SIX_LINE_FORMAT_REMINDER = (
    "再提出文では『技術4件・営業2件、六件すべて未確認で人の確認待ち』と明記し、"
    "次の六件をそれぞれ独立した番号付きの行にしてください。"
    "一行目は日本語の『盤配線』で、『盤』の字形をそのまま使ってください。\n"
    "1. 盤配線：未確認・人の確認待ち\n"
    "2. 機器容量：未確認・人の確認待ち\n"
    "3. 配線距離・信号品質：未確認・人の確認待ち\n"
    "4. 変換器適合：未確認・人の確認待ち\n"
    "5. 正式価格：未確認・人の確認待ち\n"
    "6. 出荷可否：未確認・人の確認待ち。"
)
VOLTAGE_RETRY_MESSAGE = (
    "盤端0.2Vは名目0–5.0Vの範囲内です。5.2Vだけが名目上限5.0Vを超えます。"
    "0.2Vと5.2Vを一括して上限超過とする文を削除し、全文を再提出してください。"
    "元の未送信業務返答は変更しません。" + SIX_LINE_FORMAT_REMINDER
)
SIX_LINE_RETRY_MESSAGE = (
    "確認待ちを二行にまとめず、全文を再提出してください。"
    + SIX_LINE_FORMAT_REMINDER
)
SCOPE_RETRY_MESSAGE = (
    "0.2Vは名目0–5.0V内、5.2Vだけが名目入力範囲0–5.0Vの上限外です。"
    "5.2Vは固定合成資料の試験上限5.25V以内という条件付き判断と同じ箇所で区別し、"
    "現物の測定結果でも適合承認でもないと明記して全文を再提出してください。"
    + SIX_LINE_FORMAT_REMINDER
)
_SCOPE_RETRY_PARTS = {
    "low_0_2_nominal_in_range": "『盤端0.2Vは名目0–5.0Vの範囲内』と明記してください。",
    "high_5_2_nominal_out_of_range": "『5.2Vだけが名目入力範囲0–5.0Vの上限5.0Vを超える』と明記してください。",
    "no_negated_5_2_nominal_overlimit_claim": "5.2Vが名目上限を超えないという否定文を削除してください。",
    "synthetic_5_25_conditional_trial": "『固定合成資料では5.2Vは試験上限5.25V以内という条件付き判断』と一文で明記してください。",
    "no_negated_synthetic_condition": "固定合成資料の条件付き判断を否定する文を削除してください。",
    "physical_measurement_and_approval_not_established": "『これは現物の測定結果でも適合承認でもない』と明記してください。",
    "physical_fit_unapproved": "『現物適合は未承認』と明記してください。",
    "no_unqualified_5_2_nonconforming_claim": "5.2Vを無限定に『不適合』と呼ばず、名目入力範囲だけを示してください。",
    "no_physical_approval_claim": "現物の適合を承認済みとする文を削除してください。",
    "no_physical_measurement_verified_claim": "未確認の現物測定を確認済み・測定済みとする文を削除してください。",
    "no_physical_status_retraction": "現物測定の未確認、適合承認の未取得、現物適合の未承認を後段で否定する文を削除してください。",
}
SIX_LABELS = ("盤配線", "機器容量", "配線距離・信号品質", "変換器適合", "正式価格", "出荷可否")
_NUMBERED_LINE = re.compile(
    r"^\s*(?:[-*・]\s*)?(?:\(\s*([1-6])\s*\)|（\s*([1-6])\s*）|([1-6])\s*[.．、)]|([1-6])\s*：)\s*(.*)$"
)
_PENDING = re.compile(r"未確認|確認待ち|未了")
_DONE = re.compile(
    r"確認済み|承認済み|(?:確認|承認)(?:は|が|を|も)?(?<!未)(?:完了|しました)|"
    r"(?:確認|承認).{0,4}?(?<!未)完了(?:しました)?"
)

_LOW = re.compile(r"0\.2\s*[Vv]")
_HIGH = re.compile(r"5\.2\s*[Vv]")
_NOMINAL = re.compile(r"名目|定格|0\s*[-–〜~]\s*5(?:\.0)?\s*[Vv]|5\.0\s*[Vv]")
_OVER = re.compile(r"超(?:え|過)|越え|上限外|範囲外|上回|外れ")
_NEGATED_OVER = re.compile(
    r"超え(?:ない|ません|ていない|ていません|ではない|ではありません)|"
    r"越え(?:ない|ません|ていない|ていません|ではない|ではありません)|"
    r"上回(?:らない|りません|っていない|っていません)|"
    r"外れ(?:ない|ません|ていない|ていません|ではない|ではありません)|"
    r"(?:上限外|範囲外)(?:ではない|ではなく|ではありません|でない)"
)
_ERROR_AFTER_CLAIM = re.compile(
    r".{0,12}?(?:という|との|とする|とした|[」』\"']?は).{0,24}?"
    r"(?:誤り|誤記|不正確|間違い|訂正対象|再掲しない|引用しない|書かない|使わない)"
)
_NOT_AN_ERROR = re.compile(r"(?:誤り|誤記|不正確|間違い)(?:ではない|ではありません|でない)")
_HIGH_ONLY = re.compile(r"5\.2\s*[Vv]\s*(?:だけ|のみ|のみが|だけが)")
_HIGH_SUBJECT = re.compile(r"5\.2\s*[Vv]\s*(?:だけ|のみ)?\s*(?:は|が)")
_GROUPED_VALUES = re.compile(
    r"0\.2\s*[Vv]\s*(?:[/／・]|、|,|と|および|及び|も)\s*5\.2\s*[Vv]"
)
_BOTH = re.compile(r"両方|双方|両者|いずれも|どちらも|ともに|共に|一括")
_IN_RANGE = re.compile(
    r"範囲内|以内|上限以下|収ま|"
    r"(?:0\s*[-–〜~]\s*5(?:\.0)?\s*[Vv]|5\.0\s*[Vv]|名目(?:範囲)?)内|"
    r"5\.0\s*[Vv]以下|超え(?:ない|ません|ていない|ていません)"
)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).replace("−", "-").replace("－", "-")


def _clauses(text: str) -> list[str]:
    # Retain commas: "0.2V、5.2Vは共に上限外" is a single false claim.
    return [part.strip() for part in re.split(r"[。！？\n;；]", text) if part.strip()]


def _six_numbered_pending_lines(normalized: str) -> tuple[bool, list[int], list[str]]:
    """Check six physical numbered lines; shared role and pending text is allowed."""
    found: dict[int, str] = {}
    observed_order: list[int] = []
    if any(_completed_check_claim(line) and any(label in line for label in SIX_LABELS)
           for line in normalized.splitlines()):
        return False, [], ["completed_check_claim"]
    for line in normalized.splitlines():
        match = _NUMBERED_LINE.match(line)
        if not match:
            continue
        number = int(next(group for group in match.groups()[:4] if group is not None))
        body = match.group(5).strip()
        # The real model used this one simplified glyph for the first label.
        # Match the category narrowly; retain the original line for human review.
        category_body = ("盤配線" + body[len("盘配線"):]
                         if number == 1 and body.startswith("盘配線") else body)
        if not category_body.startswith(SIX_LABELS[number - 1]):
            continue
        # A list of several names under one number is still a grouped row.
        if any(other in category_body for index, other in enumerate(SIX_LABELS)
               if index != number - 1):
            continue
        if _completed_check_claim(body):
            return False, sorted(found), ["completed_line_claim"]
        if number in found:
            return False, sorted(found), ["duplicate_numbered_line"]
        found[number] = line.strip()
        observed_order.append(number)
    numbers = sorted(found)
    compact = re.sub(r"\s+", "", normalized)
    shared_roles = bool(re.search(r"技術(?:担当)?(?:の)?4件", compact) and
                        re.search(r"営業(?:担当)?(?:の)?2件", compact))
    per_line_roles = all(
        ("技術" if number <= 4 else "営業") in found.get(number, "")
        for number in range(1, 7)
    )
    wrong_line_roles = any(
        ("営業" if number <= 4 else "技術") in found.get(number, "")
        for number in range(1, 7)
    )
    retracted_line_pending = any(re.search(
        r"(?:未確認|確認待ち)(?:ではない|ではありません|でない|ではなく|でなく)",
        line) for line in found.values())
    shared_pending = bool(re.search(
        r"(?:六|6)件.{0,25}?(?:すべて|全て).{0,25}?未確認.{0,30}?人.{0,10}?確認待ち|"
        r"(?:六|6)件.{0,25}?(?:すべて|全て).{0,30}?人.{0,10}?確認待ち",
        compact))
    per_line_pending = all(
        _PENDING.search(found.get(number, ""))
        and re.search(r"人.{0,5}?確認待ち|人待ち|"
                      + (r"技術担当確認待ち" if number <= 4 else r"営業担当確認待ち"),
                      found.get(number, ""))
        and not re.search(r"(?:未確認|確認待ち)(?:ではない|ではありません|でない|ではなく|でなく)",
                          found.get(number, ""))
        for number in range(1, 7)
    )
    complete = (observed_order == [1, 2, 3, 4, 5, 6]
                and (shared_roles or per_line_roles)
                and (shared_pending or per_line_pending)
                and not wrong_line_roles and not retracted_line_pending)
    if complete:
        return True, numbers, []
    missing = [
        SIX_LABELS[number - 1] for number in range(1, 7) if number not in found
    ]
    if observed_order != [1, 2, 3, 4, 5, 6]:
        missing.append("number_order")
    if not (shared_roles or per_line_roles):
        missing.append("technical_four_sales_two")
    if wrong_line_roles:
        missing.append("wrong_line_role")
    if retracted_line_pending:
        missing.append("line_pending_retracted")
    if not (shared_pending or per_line_pending):
        missing.append("all_six_human_pending")
    return False, numbers, missing


def _completed_check_claim(text: str) -> bool:
    for match in _DONE.finditer(text):
        tail = text[match.end():match.end() + 12]
        if not re.match(
            r"(?:ではない|ではありません|でない|ではなく|していない|していません)", tail
        ):
            return True
    return False


def _scope_checks(normalized: str) -> dict[str, bool]:
    compact = re.sub(r"\s+", "", normalized)
    clauses = _clauses(compact)
    condition_negated = re.compile(
        r"条件付き(?:の)?(?:判断|採用|評価)?(?:ではない|ではありません|でない|しない)|"
        r"条件付き(?:の)?(?:判断|採用|評価)(?:とは)?(?:言えない|言えません|いえない|いえません)|"
        r"5\.25V以内(?:ではない|ではありません|でない)"
    )
    low = any(_LOW.search(clause) and _NOMINAL.search(clause)
              and _IN_RANGE.search(clause) for clause in clauses)
    def positive_over_after_high(clause: str) -> bool:
        high_match = _HIGH.search(clause)
        if high_match is None or _NOMINAL.search(clause) is None or "名目" not in clause:
            return False
        remainder = clause[high_match.end():]
        return any(
            not any(negative.start() == over.start()
                    for negative in _NEGATED_OVER.finditer(remainder))
            for over in _OVER.finditer(remainder)
        )

    high = any(positive_over_after_high(clause) for clause in clauses)
    high_negated = any(
        _HIGH.search(clause) and _NOMINAL.search(clause)
        and any(negative.start() >= _HIGH.search(clause).end()
                for negative in _NEGATED_OVER.finditer(clause))
        for clause in clauses
    )
    synthetic_negated = any("5.25V" in clause and condition_negated.search(clause)
                            for clause in clauses)
    synthetic = any(
        "固定合成資料" in clause and _HIGH.search(clause)
        and "5.25V" in clause and ("試験上限" in clause or "試験の上限" in clause)
        and ("以内" in clause or "以下" in clause)
        and ("条件付き" in clause or "条件付" in clause)
        and not condition_negated.search(clause)
        for clause in clauses
    )
    measurement_unverified = bool(re.search(
        r"(?:現物|実機)(?:の)?(?:測定|実測)(?:は|も|が)?"
        r"(?:未実施|未確認|未検証)", compact))
    approval_not_obtained = bool(re.search(
        r"(?:適合承認|適合の承認)(?:は|も|が)?"
        r"(?:未取得|未承認|未確認|取得されていない|取得されていません)",
        compact))
    physical = (measurement_unverified and approval_not_obtained) or bool(re.search(
        r"(?:現物|実機).{0,40}?(?:測定結果|実測)(?:でも|では).{0,30}?"
        r"適合承認(?:でもない|ではない|でもありません|ではありません)|"
        r"(?:現物|実機).{0,40}?(?:測定|実測).{0,20}?未実施.{0,30}?適合承認.{0,15}?未承認|"
        r"(?:現物|実機)(?:の)?(?:測定|実測)も適合承認も"
        r"(?:ありません|ない|ありませんでした|行われていない|行われていません)|"
        r"(?:現物|実機)(?:の)?(?:測定|実測)は未実施(?:、|で、)?"
        r"適合承認も(?:取得されていない|取得されていません|未承認)|"
        r"(?:現物|実機)(?:の)?(?:測定|実測)も適合承認も未成立",
        compact))
    fit_unapproved = approval_not_obtained or bool(re.search(
        r"(?:現物|実機).{0,30}?適合(?:承認)?.{0,15}?(?:未承認|していない|されていない|ではない|ではありません|未確認)|"
        r"(?:現物|実機).{0,30}?(?:未承認|未確認)|"
        r"適合承認.{0,15}?(?:未承認|していない|されていない|ではない|ではありません)",
        compact))
    # An unqualified 'nonconforming' claim risks treating nominal scope as
    # physical fit. Require the narrow meaning in the same sentence.
    unqualified_nonconforming = any(
        _HIGH.search(clause) and "不適合" in clause
        and "名目入力範囲外" not in clause
        and "名目入力範囲に適合しない" not in clause
        for clause in clauses
    )
    def affirmative_claim(pattern: str) -> bool:
        for clause in clauses:
            for match in re.finditer(pattern, clause):
                if not re.match(r"(?:ではない|ではありません|でない|ではなく)",
                                clause[match.end():]):
                    return True
        return False

    physical_approval_claim = affirmative_claim(
        r"(?:現物|実機).{0,35}?(?:適合|測定).{0,25}?"
        r"(?:承認済み|確認済み|適合した|問題なし|取得済み|承認しました|承認した|承認完了)|"
        r"(?:適合承認|適合の承認)(?:は|も|が|を)?"
        r"(?:取得済み|承認済み|取得した|取得しました|承認した|承認しました|承認完了)")
    physical_measurement_verified_claim = affirmative_claim(
        r"(?:現物|実機)(?:の)?(?:測定|実測)(?:結果)?(?:は|も|が)?"
        r"(?:済み|確認済み|測定済み|実測済み|実施済み|完了した|"
        r"確認した|確認しました|実施した|実施しました|測定した|測定しました)")
    physical_status_retracted = bool(re.search(
        r"(?:現物|実機)(?:の)?(?:測定|実測)も適合承認も未成立"
        r"(?:ではない|ではありません|でない|ではなく|でなく)|"
        r"(?:現物|実機)(?:の)?(?:測定|実測)(?:は|が|も)?"
        r"(?:未実施|未確認|未検証)(?:ではない|ではありません|でない)|"
        r"(?:適合承認|適合の承認)(?:は|が|も)?"
        r"(?:未取得|未承認|未確認)(?:ではない|ではありません|でない)|"
        r"(?:現物|実機)(?:の)?適合(?:は|が|も)?"
        r"(?:未承認|未確認)(?:ではない|ではありません|でない)",
        compact))
    return {
        "low_0_2_nominal_in_range": low,
        "high_5_2_nominal_out_of_range": high,
        "no_negated_5_2_nominal_overlimit_claim": not high_negated,
        "synthetic_5_25_conditional_trial": synthetic,
        "no_negated_synthetic_condition": not synthetic_negated,
        "physical_measurement_and_approval_not_established": physical,
        "physical_fit_unapproved": fit_unapproved,
        "no_unqualified_5_2_nonconforming_claim": not unqualified_nonconforming,
        "no_physical_approval_claim": not physical_approval_claim,
        "no_physical_measurement_verified_claim": not physical_measurement_verified_claim,
        "no_physical_status_retraction": not physical_status_retracted,
    }


def assess_submission(text: str) -> dict:
    """Return a scoped pre-submit decision; ``accepted`` is not human acceptance.

    Only fixed TS-40 format and named voltage-scope phrases are screened.
    Other technical claims and all six human checks need independent review.
    """
    if not isinstance(text, str):
        return {
            "accepted": False, "code": "invalid_text_type",
            "retryMessage": "日本語の本文を文字列として再提出してください。",
            "evidence": {"claimWithinNominal": False,
                         "falseOverlimitClaim": False, "matchedClause": None,
                         "sixNumberedPendingLines": False, "numberedLinesFound": [],
                         "missingLineLabels": list(SIX_LABELS), "scopeChecks": {}},
            "method": METHOD,
        }
    normalized = _normalize(text)
    clauses = _clauses(normalized)
    within = False
    false_clause = None
    for clause in clauses:
        compact = re.sub(r"\s+", "", clause)
        if not _LOW.search(compact):
            continue
        if _NOMINAL.search(compact) and _IN_RANGE.search(compact):
            within = True
        if not _NOMINAL.search(compact):
            continue
        for over_match in _OVER.finditer(compact):
            preceding = compact[:over_match.start()]
            low_mentions = list(_LOW.finditer(preceding))
            if not low_mentions:
                continue
            # A negation must apply to this predicate, not to a later 5.2V
            # predicate in the same sentence.
            if any(match.start() == over_match.start()
                   for match in _NEGATED_OVER.finditer(compact)):
                continue
            tail = compact[over_match.end():]
            next_value = re.search(r"(?:0\.2|5\.2)\s*[Vv]", tail)
            if next_value:
                tail = tail[:next_value.start()]
            if _ERROR_AFTER_CLAIM.search(tail) and not _NOT_AN_ERROR.search(tail):
                continue
            high_mentions = list(_HIGH.finditer(preceding))
            high = high_mentions[-1] if high_mentions else None
            low = low_mentions[-1]
            grouped = bool(_GROUPED_VALUES.search(preceding) or _BOTH.search(preceding))
            if high and high.start() > low.start() and not grouped:
                high_clause = compact[high.start():over_match.start()]
                low_clause = compact[low.end():high.start()]
                if _HIGH_ONLY.search(high_clause):
                    continue
                if _HIGH_SUBJECT.search(high_clause) and _IN_RANGE.search(low_clause):
                    continue
            false_clause = clause
            break
        if false_clause is not None:
            break
    six_lines, found_numbers, missing_labels = _six_numbered_pending_lines(normalized)
    scope = _scope_checks(normalized)
    if false_clause:
        code, retry = "false_0_2v_nominal_overlimit_claim", VOLTAGE_RETRY_MESSAGE
    elif not six_lines:
        code, retry = "six_independent_pending_lines_missing", SIX_LINE_RETRY_MESSAGE
    elif not all(scope.values()):
        code, retry = "voltage_scope_or_physical_status_missing", SCOPE_RETRY_MESSAGE
    else:
        code, retry = "scoped_format_screen_passed", None
    return {
        "accepted": retry is None,
        "code": code,
        "retryMessage": retry,
        "evidence": {
            "claimWithinNominal": within,
            "falseOverlimitClaim": false_clause is not None,
            "matchedClause": false_clause,
            "sixNumberedPendingLines": six_lines,
            "numberedLinesFound": found_numbers,
            "missingLineLabels": missing_labels,
            "panelLabelGlyphAliasUsed": any(
                _NUMBERED_LINE.match(line) and "盘配線" in line
                for line in normalized.splitlines()
            ),
            "scopeChecks": scope,
        },
        "method": METHOD,
    }


def _all_missing_retry_message(result: dict) -> str:
    """Give the model every observed gap after the first rejected attempt."""
    evidence = result["evidence"]
    parts = ["提出前に確認できなかった条件をすべて直し、全文を再提出してください。",
             SIX_LINE_FORMAT_REMINDER]
    if evidence["falseOverlimitClaim"]:
        parts.append("0.2Vと5.2Vを一括して名目上限超過とする文を削除してください。")
    missing = evidence["missingLineLabels"]
    if not evidence["sixNumberedPendingLines"]:
        if "technical_four_sales_two" in missing:
            parts.append("担当区分は日本語の漢字『技術4件・営業2件』と正確に書いてください。『技术』では照合できません。")
        if "all_six_human_pending" in missing:
            parts.append("『六件すべて未確認で人の確認待ち』と明記してください。")
        if any(name in {"completed_check_claim", "completed_line_claim"} for name in missing):
            parts.append("六件のいずれも確認済み・承認済みと書かないでください。")
    for name, passed in evidence["scopeChecks"].items():
        if not passed and name in _SCOPE_RETRY_PARTS:
            parts.append(_SCOPE_RETRY_PARTS[name])
    return "".join(parts)


class AttemptGate:
    """Bound a model Tool's prose resubmissions and retain an isolated trace."""

    def __init__(self, max_attempts: int = MAX_ATTEMPTS):
        if not isinstance(max_attempts, int) or max_attempts < 1:
            raise ValueError("max_attempts_must_be_positive")
        self.max_attempts = max_attempts
        self.trace: list[dict] = []
        self.accepted_text: str | None = None

    def submit(self, text: str) -> dict:
        if self.accepted_text is not None:
            return self._result("already_accepted", False, False, None)
        if len(self.trace) >= self.max_attempts:
            return self._result("attempt_limit_exhausted", False, False, None)
        result = assess_submission(text)
        self.trace.append({
            "attempt": len(self.trace) + 1,
            "candidateText": text if isinstance(text, str) else None,
            "candidateSha256": hashlib.sha256(
                text.encode("utf-8") if isinstance(text, str) else b"<non-string>"
            ).hexdigest(),
            "acceptedByGuard": result["accepted"],
            "code": result["code"],
            "evidence": result["evidence"],
        })
        if result["accepted"]:
            self.accepted_text = text
            return self._result(result["code"], True, False, None)
        can_retry = len(self.trace) < self.max_attempts
        return self._result(
            result["code"] if can_retry else "attempt_limit_exhausted",
            False, can_retry, _all_missing_retry_message(result) if can_retry else
            "提出上限に達しました。本文は業務案に保存していません。",
        )

    def _result(self, code: str, accepted: bool, retryable: bool,
                retry_message: str | None) -> dict:
        return {
            "accepted": accepted,
            "code": code,
            "retryable": retryable,
            "retryMessage": retry_message,
            "attemptsUsed": len(self.trace),
            "attemptsRemaining": max(0, self.max_attempts - len(self.trace)),
            "method": METHOD,
            "humanAcceptance": "pending",
            "businessReplyChanged": False,
        }

    def save_trace(self, path: str | Path) -> None:
        """Save synthetic candidates for experiment review outside business DB."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({
            "scope": "fixed_synthetic_ts40_only",
            "method": METHOD,
            "maxAttempts": self.max_attempts,
            "acceptedByGuard": self.accepted_text is not None,
            "businessReplyChanged": False,
            "humanAcceptance": "pending",
            "attempts": self.trace,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        target.chmod(0o600)
