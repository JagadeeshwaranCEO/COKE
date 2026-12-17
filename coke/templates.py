"""Fixed acknowledgement templates. Messages are always rendered server-side."""

from __future__ import annotations

from .schemas import Template

TEMPLATES: dict[str, Template] = {
    "ack_receipt_v1": Template(
        template_id="ack_receipt_v1",
        subject="Acknowledgement of grievance {case_id}",
        body=(
            "District Grievance Desk\n\n"
            "This acknowledges receipt of grievance {case_id}. "
            "It has been logged for review by the desk.\n\n"
            "Reference: {case_id}\n"
        ),
        is_public=False,
    ),
    "public_ack_v1": Template(
        template_id="public_ack_v1",
        subject="Message received",
        body=(
            "Thank you for your message to the District Grievance Desk. "
            "Your correspondence has been received and will be reviewed by the desk.\n"
        ),
        is_public=True,
    ),
}


def render_template(template_id: str, case: dict) -> dict[str, str]:
    """Render the approved template using only trusted case registry fields."""
    template = TEMPLATES[template_id]
    case_id = str(case["case_id"])
    return {
        "template_id": template_id,
        "subject": template.subject.format(case_id=case_id),
        "body": template.body.format(case_id=case_id),
        "is_public": template.is_public,
    }
