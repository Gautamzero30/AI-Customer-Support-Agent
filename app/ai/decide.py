import logging
import re

from app.ai.agent import write_reply
from app.ai.classifier import classify
from app.ai.language import latest_customer_message
from app.ai.rules import CUSTOMER_STEPS, resolve_issue
from app.ai.schemas import Decision

logger = logging.getLogger(__name__)
_DETERMINISTIC_ESCALATIONS = (
    (
        "Refunds and chargebacks require human review.",
        re.compile(
            r"\b(?:refunds?|money back|chargebacks?|reembolso|devoluci[oó]n del dinero|"
            r"rückerstattung|geld zurück|chargeback)\b|"
            r"(?:रिफन्ड|पैसा फिर्ता|पैसे वापस)|(?:返金|チャージバック)|(?:환불|차지백)",
            re.IGNORECASE,
        ),
    ),
    (
        "Business-specific return and warranty policies require human review.",
        re.compile(
            r"\b(?:return\s+(?:this|that|it|the|an?|my)|return\s+(?:policy|period)|"
            r"returns?\s+(?:policy|period)|exchange|warranty|guarantee)\b|"
            r"(?:वापसी|रिटर्न|एक्सचेंज|वॉरंटी|वारंटी)|"
            r"(?:फिर्ता|साटफेर|वारेन्टी)|(?:返品|交換|保証)|"
            r"(?:반품|교환|보증)|\b(?:rückgabe|umtausch|garantie)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Business-specific shipping and delivery information requires human review.",
        re.compile(
            r"\b(?:shipping\s+(?:cost|fee|policy|time)|delivery\s+"
            r"(?:cost|fee|estimate|time|date|timeframe)|"
            r"how long.{0,30}(?:ship(?:ping|ped)?|deliver)|"
            r"when.{0,30}(?:arrive|deliver|ship(?:ping|ped)?)|"
            r"(?:ship|deliver)\s+to)\b|"
            r"(?:शिपिंग शुल्क|डिलीवरी शुल्क|डिलीवरी समय|कब पहुँचेगा)|"
            r"(?:ढुवानी शुल्क|डेलिभरी शुल्क|डेलिभरी समय|कहिले आइपुग्छ)|"
            r"(?:送料|配送時間|配達予定|いつ届く)|"
            r"(?:배송비|배송 기간|배송시간|언제 도착)|"
            r"\b(?:versandkosten|lieferzeit|liefertermin)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Payment verification requires human review.",
        re.compile(
            r"\b(?:verify|verified|confirm|received|verification)\b.{0,30}\bpayment\b|"
            r"\bpayment\b.{0,30}\b(?:verify|verified|confirm|received|verification)\b|"
            r"(?:भुक्तानी|भुगतान).{0,16}(?:पुष्टि|सत्यापन)|"
            r"(?:支払い|決済).{0,12}(?:確認|認証)|"
            r"(?:결제).{0,12}(?:확인|인증)|"
            r"(?:zahlung).{0,20}(?:bestätigt|überprüft)",
            re.IGNORECASE,
        ),
    ),
    (
        "Complaints require human review.",
        re.compile(
            r"\b(?:complaint|complain|angry|worst|terrible|disappointed|"
            r"bad review|poor review|abusive)\b|"
            r"(?:शिकायत|गुस्सा|नाराज़|नाराज)|(?:गुनासो|रिसाएको)|"
            r"(?:苦情|最悪|怒って)|(?:불만|최악|화가 났)|"
            r"\b(?:beschwerde|wütend|enttäuscht|schlimmste)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Injury or safety incidents require human review.",
        re.compile(
            r"\b(?:injur\w*|hurt|pain|bleeding|accident|unsafe|dangerous|hazard|"
            r"safety incident|fire|electric shock)\b|"
            r"(?:चोट|घाइते|दुर्घटना|असुरक्षित|खतरा)|"
            r"(?:चोट|घायल|दुर्घटना|असुरक्षित|खतरा)|"
            r"(?:怪我|負傷|事故|危険|安全上の問題)|"
            r"(?:부상|다쳤|사고|위험|안전 문제)|"
            r"\b(?:verletzung|verletzt|unfall|gefährlich|unsicher)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Legal threats require human review.",
        re.compile(
            r"\b(?:lawyer|attorney|lawsuit|sue you|legal action|court)\b|"
            r"(?:वकील|कानूनी कार्रवाई|मुकदमा)|(?:वकिल|कानुनी कारबाही|मुद्दा)|"
            r"(?:弁護士|訴訟|法的措置)|(?:변호사|소송|법적 조치)|"
            r"\b(?:anwalt|klage|gericht|rechtliche schritte)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Special discounts require human review.",
        re.compile(
            r"\b(?:discount|coupon|promo code|special price|lower price|price match)\b|"
            r"(?:विशेष छूट|कूपन|विशेष कीमत)|(?:विशेष छुट|कुपन)|"
            r"(?:特別割引|クーポン|値引き)|(?:특별 할인|쿠폰|가격 할인)|"
            r"\b(?:sonderrabatt|gutschein|sonderpreis|preisnachlass)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Custom orders require human review.",
        re.compile(
            r"\b(?:custom order|custom-made|made to order|bespoke|personalized order)\b|"
            r"(?:कस्टम ऑर्डर|अनुकूलित ऑर्डर|विशेष ऑर्डर)|"
            r"(?:विशेष अर्डर|अनुकूलित अर्डर)|"
            r"(?:特注|カスタム注文|オーダーメイド)|"
            r"(?:맞춤 주문|주문 제작)|"
            r"\b(?:sonderanfertigung|maßanfertigung|individuelle bestellung)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "A request to speak with a person requires human review.",
        re.compile(
            r"\b(?:speak to|talk to|call me|human|real person|manager|"
            r"connect(?: me)?\s+(?:with|to)\s+(?:a\s+)?"
            r"(?:person|human|someone|representative|agent))\b|"
            r"(?:किसी व्यक्ति से|मैनेजर से बात|मानव एजेंट)|"
            r"(?:मानिससँग कुरा|व्यक्तिसँग कुरा)|"
            r"(?:担当者と話|人と話|電話してください)|"
            r"(?:상담원과 통화|사람과 이야기|전화해 주세요)|"
            r"\b(?:mit einer person sprechen|mit einem menschen sprechen|rufen sie mich an)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Specific order status and tracking requests require human review.",
        re.compile(
            r"\b(?:where is my order|order status|track my order|tracking for order|"
            r"late order|has my order shipped|delivery status)\b|"
            r"(?:मेरो अर्डर कहाँ|अर्डरको स्थिति|अर्डर ट्र्याक)|"
            r"(?:मेरा ऑर्डर कहाँ|ऑर्डर की स्थिति|ऑर्डर ट्रैक)|"
            r"(?:注文の状況|注文は発送|配送状況|追跡番号)|"
            r"(?:주문 상태|주문 배송|배송 조회)|"
            r"\b(?:bestellstatus|wo ist meine bestellung|sendungsverfolgung)\b",
            re.IGNORECASE,
        ),
    ),
)


def _deterministic_escalation_reason(thread: str) -> str | None:
    customer_message = latest_customer_message(thread)
    for reason, pattern in _DETERMINISTIC_ESCALATIONS:
        if pattern.search(customer_message):
            return reason
    return None


def decide(thread: str, has_attachments: bool = False) -> Decision:
    """Run the AI steps for one email thread. The models propose, this function decides."""
    classification = classify(thread)
    logger.info(
        "Classification category=%s needs_human=%s detected_language=%s",
        classification.section,
        classification.needs_human,
        classification.language,
    )

    def escalate(reason: str, proposed_action: str | None = None) -> Decision:
        decision = Decision(
            action="escalate",
            section=classification.section,
            reply=classification.acknowledgement or None,
            reason=reason,
            proposed_action=proposed_action,
        )
        logger.info(
            "Decision action=%s category=%s needs_human=%s detected_language=%s",
            decision.action,
            classification.section,
            classification.needs_human,
            classification.language,
        )
        return decision


    if has_attachments:
        return escalate("The email has attachments")
    if reason := _deterministic_escalation_reason(thread):
        return escalate(reason)
    if classification.section == "other":
        return escalate("The customer asks about an unsupported topic.")
    if classification.section in {"returns-and-warranty", "shipping"}:
        return escalate("Business-specific return or shipping policy is not configured.")
    if classification.needs_human:
        return escalate(classification.reason)

    answer = write_reply(thread, classification.section, classification.language)
    if answer.action == "escalate":
        return escalate(answer.reasoning)
    if not answer.enough_information:
        return escalate("The knowledge base does not answer this")
    if answer.issue:
        step = resolve_issue(answer.issue)
        if step not in CUSTOMER_STEPS:
            return escalate(f"Next step: {step}", proposed_action=step)
    if answer.promises_an_action:
        return escalate("The reply promises an action")

    decision = Decision(
        action="reply",
        section=classification.section,
        reply=answer.reply,
        reason=answer.reasoning,
    )
    logger.info(
        "Decision action=%s category=%s needs_human=%s detected_language=%s",
        decision.action,
        classification.section,
        classification.needs_human,
        classification.language,
    )
    return decision