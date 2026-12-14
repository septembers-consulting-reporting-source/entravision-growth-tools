"""Round 392 (decision 4 round A1): the business vertical of a client.

The list is Jefe's (approved Oct 17 2026), stored as ids. "" means not set.
A later round pools the long view season by vertical; this round only stores
and shows the field. Standard library only.
"""
import html as _html

IDS = ("ecommerce", "healthcare", "legal", "home_services", "automotive", "real_estate", "education",
       "finance", "hospitality_restaurants", "saas_software", "nonprofit", "local_services", "other")
LABEL = {
    "ecommerce": "Ecommerce", "healthcare": "Healthcare", "legal": "Legal", "home_services": "Home services",
    "automotive": "Automotive", "real_estate": "Real estate", "education": "Education", "finance": "Finance",
    "hospitality_restaurants": "Hospitality and restaurants", "saas_software": "SaaS and software",
    "nonprofit": "Nonprofit", "local_services": "Local services", "other": "Other",
}
NOT_SET = "Vertical not set"
CHOICES = [("", "Not set")] + [(i, LABEL[i]) for i in IDS]


def clean(value):
    """An id from the list, "" for not set, or None for anything else (keep what was saved)."""
    v = str(value if value is not None else "").strip()
    if v == "":
        return ""
    return v if v in LABEL else None


def stored(value) -> str:
    """The saved value as an id, or "" when it is missing or not on the list."""
    v = clean(value)
    return v or ""


def label(value) -> str:
    v = stored(value)
    return LABEL[v] if v else NOT_SET


def on_create(value) -> str:
    """Round 393: the vertical a new client starts with. Optional: blank, or
    anything off the list, starts it as not set (it is asked again later)."""
    return clean(value) or ""


def field_html(id_: str, label_text: str = "Business vertical (optional)") -> str:
    """Round 393: the optional select every new client form carries."""
    i = _html.escape(str(id_), quote=True)
    opts = "".join(f"<option value='{_html.escape(v, quote=True)}'>{_html.escape(t)}</option>" for v, t in CHOICES)
    return (f"<label class='vert-fld' for='{i}'><span>{_html.escape(label_text)}</span>"
            f"<select id='{i}' name='vertical'>{opts}</select></label>")
