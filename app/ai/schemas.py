from typing import Literal

from pydantic import BaseModel, Field

Section = Literal[
    "cricket-bats",
    "cricket-balls",
    "batting-equipment",
    "wicketkeeping-equipment",
    "cricket-clothing",
    "cricket-footwear",
    "cricket-accessories",
    "cricket-training-equipment",
    "ground-and-match-equipment",
    "cricket-kits-and-wholesale",
    "returns-and-warranty",
    "shipping",
    "other",
]


class Classification(BaseModel):
    section: Section
    language: str = Field(description="ISO 639-1 code for the latest customer message, e.g. en or es")
    needs_human: bool = Field(description="True when an always-escalate rule applies")
    reason: str = Field(description="One sentence explaining the classification")
    acknowledgement: str = Field(
        description="Short note to the customer, in their language, that a colleague replies"
    )


class Issue(BaseModel):
    product: Literal["paddle-board", "shelving"]
    problem: Literal[
        "missing-accessory", "slow-leak", "seam-split",
        "missing-hardware", "damaged-panels", "damaged-frame", "wrong-finish",
    ]
    order_number: str | None = None
    days_since_delivery: int | None = None
    valve_checked: bool = Field(default=False, description="True when the valve check was done")
    part_numbers: list[str] = Field(
        default_factory=list, description="Part numbers of damaged panels, e.g. HP-S3-04"
    )


class AgentReply(BaseModel):
    action: Literal["reply", "escalate"]
    reply: str = Field(description="The email to the customer, plain text")
    reasoning: str = Field(description="Which knowledge base entries you used, and why")
    enough_information: bool = Field(description="True when the knowledge base answers the question")
    promises_an_action: bool = Field(
        description="True when the reply promises a refund, shipment, replacement, date, or call"
    )
    issue: Issue | None = Field(
        default=None, description="Fill in when the customer reports a problem with a product"
    )


class Decision(BaseModel):
    action: Literal["reply", "escalate"]
    section: str
    reply: str | None
    reason: str
    proposed_action: str | None = None
